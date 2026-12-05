"""API integrasi (apps/api): read-only, one key per company, scoped to that company, locked with it."""
import datetime as dt
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounting.ledger import post_entry
from apps.api import keys
from apps.api.models import ApiKey
from apps.catalog.models import Product
from apps.shops.models import Customer
from apps.shops.provisioning import install

BASE = "/books/api/v1/"


class ApiTests(TestCase):
    def setUp(self):
        done = install(store_name="PT Api", slug="pt-api", owner_name="Pemilik", owner_phone="081200000071")
        self.store, self.owner = done["store"], done["owner"]
        other = install(store_name="PT Lain", slug="pt-lain", owner_name="Lain", owner_phone="081200000072")
        self.other = other["store"]
        Product.objects.create(store=self.store, name="Sepatu", slug="sepatu", sku="SP-1", price=150000)
        Product.objects.create(store=self.other, name="Rahasia", slug="rahasia", sku="RH-1", price=1)
        Customer.objects.create(store=self.store, name="Budi")
        self.key, self.raw = keys.create_key(self.store, "Power BI", self.owner)
        self.client = Client(HTTP_AUTHORIZATION=f"Bearer {self.raw}")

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
        made = page.post(url, {"action": "create", "name": "Website"})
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
