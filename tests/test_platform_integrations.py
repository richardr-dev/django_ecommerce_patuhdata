"""Platform › Integrasi: the platform partner types the Shopee and TikTok Shop partner app keys on the dashboard
(stored encrypted, never shown again, an empty box keeps the saved secret), the connector signs with them, and an
empty dashboard falls back to the server settings. Pengaturan › Integrasi shows each company's shops and whether
they can be connected."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.channels import partner_keys, shopee_api
from apps.channels.models import SalesChannel
from apps.shops.models import PlatformLog, PlatformSettings, Store

NO_SERVER_KEYS = {"SHOPEE_PARTNER_ID": "", "SHOPEE_PARTNER_KEY": "", "TIKTOK_APP_KEY": "", "TIKTOK_APP_SECRET": ""}


@override_settings(**NO_SERVER_KEYS)
class PlatformIntegrationTests(TestCase):
    def setUp(self):
        self.partner = User.objects.create_superuser("partner", password="pw-123456")
        self.client = Client()
        self.client.force_login(self.partner)
        self.url = reverse("platform-integrations")

    def save_shopee(self, **extra):
        data = {"section": "shopee", "shopee_partner_id": "2001234", "shopee_partner_key": "very-secret-key-9876"}
        data.update(extra)
        return self.client.post(self.url, data)

    def test_only_the_platform_partner_sees_it(self):
        seller = User.objects.create_user("seller")
        Store.objects.create(owner=seller, name="Toko", slug="toko")
        other = Client()
        other.force_login(seller)
        self.assertRedirects(other.get(self.url), reverse("merchant-dashboard"), fetch_redirect_response=False)
        other.post(self.url, {"section": "shopee", "shopee_partner_id": "1", "shopee_partner_key": "x"})
        self.assertEqual(PlatformSettings.get().shopee_partner_id, "")

    def test_shopee_keys_are_saved_encrypted_and_used_for_signing(self):
        self.assertFalse(shopee_api.configured())
        self.assertRedirects(self.save_shopee(), self.url, fetch_redirect_response=False)
        conf = PlatformSettings.get()
        self.assertNotIn("very-secret", conf.encrypted_shopee_partner_key)
        keys = partner_keys.shopee()
        self.assertEqual((keys.partner_id, keys.partner_key, keys.source, keys.live),
            ("2001234", "very-secret-key-9876", "dashboard", False))
        self.assertTrue(shopee_api.configured())
        url = urlparse(shopee_api.auth_url("https://commerce.test/cb/"))
        self.assertEqual(f"{url.scheme}://{url.netloc}", partner_keys.SHOPEE_SANDBOX)
        self.assertEqual(parse_qs(url.query)["partner_id"][0], "2001234")
        self.assertTrue(PlatformLog.objects.filter(action="integration.shopee").exists())
        self.assertNotIn("very-secret", str(PlatformLog.objects.get(action="integration.shopee").changes))

    def test_the_secret_is_never_shown_and_an_empty_box_keeps_it(self):
        self.save_shopee()
        page = self.client.get(self.url).content.decode()
        self.assertNotIn("very-secret-key-9876", page)
        self.assertIn("…9876", page)
        self.save_shopee(shopee_partner_key="", shopee_live="1")
        keys = partner_keys.shopee()
        self.assertEqual((keys.partner_key, keys.host), ("very-secret-key-9876", partner_keys.SHOPEE_LIVE))

    def test_bad_input_is_refused(self):
        response = self.save_shopee(shopee_partner_id="abc")
        self.assertContains(response, "Partner ID Shopee berupa angka")
        response = self.client.post(self.url, {"section": "shopee", "shopee_partner_id": "2001234"})
        self.assertContains(response, "Isi juga Partner key Shopee")
        self.assertFalse(partner_keys.shopee().ready)

    @override_settings(SHOPEE_PARTNER_ID="1000001", SHOPEE_PARTNER_KEY="server-key",
        SHOPEE_API_HOST="https://shopee.test")
    def test_server_settings_are_the_fallback(self):
        self.assertEqual(partner_keys.shopee().source, "server")
        self.save_shopee()
        self.assertEqual(partner_keys.shopee().partner_id, "2001234")
        self.client.post(self.url, {"section": "shopee", "clear": "1"})
        keys = partner_keys.shopee()
        self.assertEqual((keys.partner_id, keys.host, keys.source), ("1000001", "https://shopee.test", "server"))

    def test_checking_the_keys_with_shopee(self):
        self.save_shopee()
        calls = []

        def fake(url, **kwargs):
            calls.append(urlparse(url).path)
            return {"authed_shop_list": [{"shop_id": 1}, {"shop_id": 2}]}

        with patch("apps.channels.shopee_api.request_json", fake):
            response = self.client.post(self.url, {"section": "shopee_test"}, follow=True)
        self.assertEqual(calls, [shopee_api.SHOPS_BY_PARTNER_PATH])
        self.assertContains(response, "Kunci Shopee diterima")
        with patch("apps.channels.shopee_api.request_json", lambda url, **kw: {"error": "error_sign",
                "message": "Wrong sign"}):
            response = self.client.post(self.url, {"section": "shopee_test"}, follow=True)
        self.assertContains(response, "Shopee menolak kunci ini")

    def test_tiktok_keys(self):
        self.client.post(self.url, {"section": "tiktok", "tiktok_app_key": "6abc", "tiktok_app_secret": "tt-secret-1234",
            "tiktok_service_id": "7000"})
        keys = partner_keys.tiktok()
        self.assertEqual((keys.app_key, keys.app_secret, keys.service_id, keys.ready),
            ("6abc", "tt-secret-1234", "7000", True))
        self.client.post(self.url, {"section": "tiktok", "tiktok_app_key": "6abc", "tiktok_app_secret": "",
            "tiktok_service_id": "7000"})
        self.assertEqual(partner_keys.tiktok().app_secret, "tt-secret-1234")
        self.assertNotIn("tt-secret-1234", self.client.get(self.url).content.decode())


@override_settings(**NO_SERVER_KEYS)
class CompanyIntegrationPageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko")
        self.client = Client()
        self.client.force_login(self.owner)
        self.shopee = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")
        SalesChannel.objects.create(store=self.store, platform="tiktok_shop", name="Toko TikTok")
        SalesChannel.objects.create(store=self.store, platform="lazada", name="Toko Lazada")   # no connector yet

    def test_shops_and_their_connection(self):
        page = self.client.get(reverse("merchant-integrations"))
        self.assertContains(page, "Toko Shopee")
        self.assertContains(page, "Menunggu kunci partner platform")
        self.assertContains(page, "Impor file (API belum tersedia)")
        conf = PlatformSettings.get()
        conf.shopee_partner_id, conf.shopee_partner_key = "2001234", "very-secret-key-9876"
        conf.save()
        page = self.client.get(reverse("merchant-integrations"))
        self.assertContains(page, "Siap dihubungkan")
        self.assertContains(page, reverse("merchant-channel-detail", args=[self.shopee.id]) + "#api")
        self.shopee.connection = "api"
        self.shopee.save()
        self.assertContains(self.client.get(reverse("merchant-integrations")), "Terhubung lewat API")
        conf.tiktok_app_key, conf.tiktok_app_secret = "6abc", "tt-secret-1234"     # TikTok Shop has a connector too
        conf.save()
        rows = {row["channel"].platform: row["state"] for row in
            self.client.get(reverse("merchant-integrations")).context["marketplace_rows"]}
        self.assertEqual((rows["tiktok_shop"], rows["lazada"]), ("ready", "file"))
