"""API integrasi (apps/api): read-only, one key per company, scoped to that company, locked with it; open only to
companies the platform partner switched on, and each key limited to its data groups, validity and addresses."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounting.ledger import post_entry
from apps.api import keys
from apps.api.models import ApiAccess, ApiKey
from apps.catalog.models import Product
from apps.shops.models import Customer
from apps.shops.provisioning import install

BASE = "/books/api/v1/"


class Base(TestCase):
    def setUp(self):
        done = install(store_name="PT Api", slug="pt-api", owner_name="Pemilik", owner_phone="081200000071")
        self.store, self.owner = done["store"], done["owner"]
        other = install(store_name="PT Lain", slug="pt-lain", owner_name="Lain", owner_phone="081200000072")
        self.other = other["store"]
        Product.objects.create(store=self.store, name="Sepatu", slug="sepatu", sku="SP-1", price=150000)
        Product.objects.create(store=self.other, name="Rahasia", slug="rahasia", sku="RH-1", price=1)
        Customer.objects.create(store=self.store, name="Budi")
        keys.set_access(self.store, True)
        self.key, self.raw = keys.create_key(self.store, "Power BI", self.owner)
        self.client = Client(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def client_for(self, raw, ip="127.0.0.1"):
        return Client(HTTP_AUTHORIZATION=f"Bearer {raw}", REMOTE_ADDR=ip, HTTP_X_FORWARDED_FOR=ip)


class ApiTests(Base):

    def test_without_or_with_a_wrong_key_is_refused(self):
        self.assertEqual(Client().get(BASE + "products/").status_code, 401)
        self.assertEqual(Client(HTTP_AUTHORIZATION="Bearer pdk_salah").get(BASE + "products/").status_code, 401)

    def test_reads_only_its_own_company(self):
        data = self.client.get(BASE + "products/").json()
        self.assertEqual([p["sku"] for p in data["results"]], ["SP-1"])
        self.assertEqual(self.client.get(BASE + "products/", {"sku": "RH-1"}).json()["count"], 0)
        self.assertEqual(self.client.get(BASE + "customers/").json()["results"][0]["name"], "Budi")
        root = self.client.get(BASE).json()
        self.assertEqual(root["company"]["code"], "pt-api")
        self.key.refresh_from_db()
        self.assertIsNotNone(self.key.last_used_at)

    def test_read_only(self):
        self.assertEqual(self.client.post(BASE + "products/", {"name": "x"}, content_type="application/json")
            .status_code, 405)
        self.assertEqual(self.client.delete(BASE + "products/1/").status_code, 405)

    def test_books_and_reports(self):
        post_entry(self.store, date=dt.date(2026, 11, 2), memo="jual", source=("t", "1"),
            amounts={"1100": 1_000_000, "4100": -1_000_000})
        entries = self.client.get(BASE + "journal-entries/", {"from": "2026-11-01"}).json()["results"]
        self.assertEqual(entries[0]["lines"][0]["account"], "1100")
        accounts = {a["code"]: a for a in self.client.get(BASE + "accounts/", {"to": "2026-11-30"}).json()}
        self.assertEqual(accounts["4100"]["balance"], "1000000.00")
        pl = self.client.get(BASE + "reports/profit-loss/", {"from": "2026-11-01", "to": "2026-11-30"}).json()
        self.assertEqual(Decimal(str(pl["totals"]["net"]["amount"])), Decimal(1_000_000))
        self.assertTrue(self.client.get(BASE + "reports/balance-sheet/", {"as_of": "2026-11-30"}).json()["balanced"])
        self.assertEqual(self.client.get(BASE + "invoices/", {"from": "bukan-tanggal"}).status_code, 400)

    def test_revoked_key_and_inactive_company(self):
        keys.revoke(self.key)
        self.assertEqual(self.client.get(BASE + "products/").status_code, 401)
        _, raw = keys.create_key(self.store, "ERP", self.owner)
        client = Client(HTTP_AUTHORIZATION=f"Bearer {raw}")
        self.store.is_active = False
        self.store.save(update_fields=["is_active"])
        self.assertEqual(client.get(BASE + "products/").status_code, 403)

    def test_keys_page_makes_and_revokes(self):
        page = Client()
        page.force_login(self.owner)
        url = reverse("merchant-api-keys")
        made = page.post(url, {"action": "create", "name": "Website", "scopes": ["katalog"], "days": "90"})
        self.assertContains(made, "pdk_")
        key = ApiKey.objects.get(store=self.store, name="Website")
        self.assertNotIn("pdk_", key.key_hash)
        page.post(url, {"action": "revoke", "key": key.pk})
        key.refresh_from_db()
        self.assertFalse(key.active)
        self.assertContains(page.get(url), "Dicabut")

    def test_swagger_and_schema(self):
        docs = Client().get(BASE + "docs/")
        self.assertEqual(docs.status_code, 200)
        self.assertContains(docs, "swagger-ui")
        schema = Client().get(BASE + "schema/", HTTP_ACCEPT="application/vnd.oai.openapi+json").json()
        self.assertIn("/books/api/v1/invoices/", schema["paths"])
        self.assertIn("kunciApi", schema["components"]["securitySchemes"])
        self.assertNotIn("/api/v1/products/", schema["paths"])          # the shop's own API stays out


class KeyControlTests(Base):
    """Who may use the API: the partner's switch per company, then each key's data groups, validity and IPs."""

    def test_the_partner_switch_gates_every_key(self):
        keys.set_access(self.store, False)
        refused = self.client.get(BASE + "products/")
        self.assertEqual(refused.status_code, 403)
        self.assertIn("belum diaktifkan", refused.json()["detail"])
        with self.assertRaises(keys.ApiKeyError):
            keys.create_key(self.store, "ERP", self.owner)
        keys.set_access(self.store, True)
        self.assertEqual(self.client.get(BASE + "products/").status_code, 200)
        self.assertFalse(ApiAccess.objects.filter(store=self.other, enabled=True).exists())   # off by default

    def test_a_key_reads_only_its_data_groups(self):
        _, raw = keys.create_key(self.store, "Gudang", self.owner, scopes=["katalog"])
        client = self.client_for(raw)
        self.assertEqual(client.get(BASE + "products/").status_code, 200)
        self.assertEqual(client.get(BASE + "stock/").status_code, 200)
        refused = client.get(BASE + "invoices/")
        self.assertEqual(refused.status_code, 403)
        self.assertIn("Penjualan", refused.json()["detail"])
        root = client.get(BASE).json()
        self.assertIn("products", root["endpoints"])
        self.assertNotIn("invoices", root["endpoints"])
        self.assertEqual(root["scopes"], ["katalog"])
        with self.assertRaises(keys.ApiKeyError):
            keys.create_key(self.store, "Kosong", self.owner, scopes=[])

    def test_an_expired_key_is_refused_with_its_reason(self):
        key, raw = keys.create_key(self.store, "Sementara", self.owner, days="30")
        self.assertEqual((key.expires_at - timezone.now()).days, 29)
        ApiKey.objects.filter(pk=key.pk).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
        refused = self.client_for(raw).get(BASE + "products/")
        self.assertEqual(refused.status_code, 401)
        self.assertIn("kedaluwarsa", refused.json()["detail"])
        key.refresh_from_db()
        self.assertEqual(keys.state(key)[0], "expired")

    def test_a_key_limited_to_addresses(self):
        _, raw = keys.create_key(self.store, "Server", self.owner, allowed_ips="10.0.0.0/8, 203.0.113.10")
        self.assertEqual(self.client_for(raw, "10.4.5.6").get(BASE + "products/").status_code, 200)
        self.assertEqual(self.client_for(raw, "203.0.113.10").get(BASE + "products/").status_code, 200)
        self.assertEqual(self.client_for(raw, "198.51.100.7").get(BASE + "products/").status_code, 403)
        with self.assertRaises(keys.ApiKeyError):
            keys.create_key(self.store, "Salah", self.owner, allowed_ips="bukan-ip")

    def test_changing_a_key_keeps_its_secret(self):
        key, raw = keys.create_key(self.store, "ERP", self.owner, scopes=["katalog"], days="")
        self.assertIsNone(key.expires_at)
        keys.update_key(key, self.owner, name="ERP pusat", scopes=["katalog", "penjualan"], allowed_ips="",
            days="90")
        key.refresh_from_db()
        self.assertEqual((key.name, key.scopes), ("ERP pusat", ["katalog", "penjualan"]))
        self.assertIsNotNone(key.expires_at)
        self.assertEqual(self.client_for(raw).get(BASE + "invoices/").status_code, 200)
        from apps.shops.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="api_key.updated").exists())

    def test_keys_page_sets_groups_and_edits(self):
        page = Client()
        page.force_login(self.owner)
        url = reverse("merchant-api-keys")
        page.post(url, {"action": "create", "name": "Power BI 2", "scopes": ["akuntansi"], "days": "",
            "allowed_ips": "203.0.113.0/24"})
        key = ApiKey.objects.get(store=self.store, name="Power BI 2")
        self.assertEqual((key.scopes, key.allowed_ips, key.expires_at), (["akuntansi"], "203.0.113.0/24", None))
        page.post(url, {"action": "update", "key": key.pk, "name": "Power BI 2", "scopes": ["penjualan"],
            "allowed_ips": ""})
        key.refresh_from_db()
        self.assertEqual((key.scopes, key.allowed_ips), (["penjualan"], ""))
        refused = page.post(url, {"action": "create", "name": "Tanpa data", "days": "90"})
        self.assertContains(refused, "Pilih paling sedikit satu")
        keys.set_access(self.store, False)
        closed = page.get(url)
        self.assertContains(closed, "Akses API belum diaktifkan")
        self.assertNotContains(closed, 'data-open="api-new"')

    def test_the_partner_switches_it_on_the_company_page(self):
        partner = User.objects.create_superuser("partner-api", password="x")
        page = Client()
        page.force_login(partner)
        url = reverse("platform-company", args=[self.other.pk])
        self.assertContains(page.get(url), "Aktifkan API")
        page.post(url, {"section": "api_on", "note": "Power BI"})
        self.assertTrue(keys.access_enabled(self.other))
        self.assertContains(page.get(url), "Matikan API")
        page.post(url, {"section": "api_off"})
        self.assertFalse(keys.access_enabled(self.other))


class LegalLinkTests(TestCase):
    def test_privacy_and_terms_are_linked(self):
        login = Client().get("/login/")
        self.assertContains(login, "https://patuhdata.id/privacy")
        self.assertContains(login, "https://patuhdata.id/terms")
        done = install(store_name="PT Link", slug="pt-link", owner_name="P", owner_phone="081200000079")
        page = Client()
        page.force_login(done["owner"])
        books = page.get("/books/")
        self.assertContains(books, "https://patuhdata.id/privacy")
        self.assertContains(books, "Syarat &amp; Ketentuan")
        schema = Client().get(BASE + "schema/", HTTP_ACCEPT="application/vnd.oai.openapi+json").json()
        self.assertEqual(schema["info"]["termsOfService"], "https://patuhdata.id/terms")
