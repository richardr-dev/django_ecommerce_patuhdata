"""Sinkron produk (2026-12-12, user: "and also sync products"): the catalog's SKUs on each marketplace shop, kept
current (new SKUs added, a renamed SKU followed), with the stock each should show and what was last sent; pushed
now for a connected shop, a stock file for one that imports files; a switched-off item goes out as 0."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels import product_sync, shopee_api
from apps.channels.models import ChannelListing, SalesChannel, UnmappedSku
from apps.channels.services import match_listings
from apps.shops.models import Store, StoreStaff
from tests.test_shopee_api import KEYS, FakeShopee

D = Decimal
URL = "/books/marketplace/sinkron-produk/"


@override_settings(**KEYS)
class ProductSyncTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("sync-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-sync")
        warehouse = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=D(15000),
            cost_price=D(9000))
        InventoryLevel.objects.create(warehouse=warehouse, product=self.kopi, on_hand=10)
        self.kaos = Product.objects.create(store=self.store, name="Kaos", slug="kaos", sku="KAOS", price=D(80000))
        self.kaos_m = ProductVariant.objects.create(product=self.kaos, name="Hitam / M", sku="KAOS-M", stock=4,
            price=D(80000))
        self.shopee = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")
        self.lazada = SalesChannel.objects.create(store=self.store, platform="lazada", name="Toko Lazada")
        match_listings(self.shopee)
        match_listings(self.lazada)
        self.client = Client()
        self.client.force_login(self.owner)

    def connect(self):
        self.shopee.credentials = {"access_token": "acc", "refresh_token": "ref",
            "expires_at": (timezone.now() + timedelta(hours=3)).isoformat()}
        self.shopee.external_shop_id, self.shopee.connection = "555", "api"
        self.shopee.save()

    def test_new_and_renamed_skus_are_followed(self):
        self.assertEqual(set(self.shopee.listings.values_list("sku", flat=True)), {"KOPI", "KAOS-M"})
        ProductVariant.objects.create(product=self.kaos, name="Hitam / L", sku="KAOS-L", stock=2, price=D(80000))
        self.assertEqual(product_sync.not_listed(self.shopee), 1)
        self.assertContains(self.client.get(f"{URL}?toko={self.shopee.pk}"), "1 SKU aktif di katalog belum ada")
        ProductVariant.objects.filter(pk=self.kaos_m.pk).update(sku="KAOS-HTM-M")
        listing = ChannelListing.objects.get(channel=self.shopee, variant=self.kaos_m)
        listing.external_item_id = "88"
        listing.save()
        self.assertEqual(product_sync.refresh(self.shopee), {"added": 1, "renamed": 1})
        listing.refresh_from_db()
        self.assertEqual((listing.sku, listing.external_item_id), ("KAOS-HTM-M", "88"))   # same item, ids kept
        self.assertEqual(set(self.shopee.listings.values_list("sku", flat=True)), {"KOPI", "KAOS-HTM-M", "KAOS-L"})
        self.assertEqual(product_sync.refresh(self.shopee), {"added": 0, "renamed": 0})

    def test_a_connected_shop_shows_what_waits_and_pushes_now(self):
        self.connect()
        fake = FakeShopee(items=[{"item_id": 77, "item_sku": "KOPI", "has_model": False}])
        with patch.object(shopee_api, "request_json", fake):
            shopee_api.match_items(self.shopee)
        statuses = {r["listing"].sku: r["status"] for r in product_sync.rows(self.shopee)}
        self.assertEqual(statuses, {"KOPI": "menunggu", "KAOS-M": "belum_cocok"})
        with patch.object(shopee_api, "request_json", fake):
            response = self.client.post(URL, {"toko": self.shopee.pk, "action": "push"})
        self.assertRedirects(response, f"{URL}?toko={self.shopee.pk}", fetch_redirect_response=False)
        kopi = ChannelListing.objects.get(channel=self.shopee, sku="KOPI")
        self.assertEqual(kopi.last_pushed_stock, 10)
        rows = {r["listing"].sku: r for r in product_sync.rows(self.shopee)}
        self.assertEqual((rows["KOPI"]["status"], rows["KAOS-M"]["status"]), ("sinkron", "gagal"))
        self.assertIn("belum ditemukan di Shopee", rows["KAOS-M"]["listing"].sync_error)
        page = self.client.get(f"{URL}?toko={self.shopee.pk}")
        self.assertContains(page, "Kirim stok sekarang")
        self.assertContains(page, "belum ditemukan di Shopee")

    def test_a_switched_off_item_is_sent_as_zero(self):
        self.connect()
        Product.objects.filter(pk=self.kopi.pk).update(is_active=False)
        row = next(r for r in product_sync.rows(self.shopee) if r["listing"].sku == "KOPI")
        self.assertEqual((row["status"], row["stock"]), ("nonaktif", 0))

    def test_a_file_shop_gets_a_stock_file(self):
        rows = {r["listing"].sku: r for r in product_sync.rows(self.lazada)}
        self.assertEqual({k: (r["status"], r["stock"]) for k, r in rows.items()},
            {"KOPI": ("file", 10), "KAOS-M": ("file", 4)})
        body = self.client.get(f"{URL}?toko={self.lazada.pk}&format=csv").content.decode("utf-8-sig")
        self.assertEqual(body.splitlines()[0], "SKU;Nama;Harga;Stok;Ditahan untuk flash sale toko lain;Status")
        self.assertIn("KAOS-M;Kaos · Hitam / M;80000;4;;Lewat file", body)
        page = self.client.get(f"{URL}?toko={self.lazada.pk}")
        self.assertNotContains(page, "Kirim stok sekarang")
        refused = self.client.post(URL, {"toko": self.lazada.pk, "action": "push"}, follow=True)
        self.assertContains(refused, "belum terhubung lewat API")

    def test_unknown_marketplace_skus_are_listed(self):
        UnmappedSku.objects.create(store=self.store, channel=self.shopee, sku="SHP-ZZ", name="Kopi Susu", times_seen=3)
        page = self.client.get(f"{URL}?toko={self.shopee.pk}")
        self.assertContains(page, "SHP-ZZ")
        self.assertContains(page, "Buka Pemetaan SKU")

    def test_a_viewer_reads_and_another_company_sees_only_its_own(self):
        viewer = User.objects.create_user("sync-viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        client = Client()
        client.force_login(viewer)
        self.assertContains(client.get(URL), "Sinkron produk")
        self.assertIn(client.post(URL, {"toko": self.shopee.pk, "action": "refresh"}).status_code, (403, 404))
        other = User.objects.create_user("sync-other")
        Store.objects.create(owner=other, name="Lain", slug="lain-sync")
        client.force_login(other)
        page = client.get(f"{URL}?toko={self.shopee.pk}")
        self.assertContains(page, "Belum ada toko marketplace")
