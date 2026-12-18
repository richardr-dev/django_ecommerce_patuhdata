"""Saldo awal › Stok per gudang: the old system's stock per item and location on the cut-off date, sizes included,
set with movements before the books start, then valued by the Accurate trial balance with nothing left over."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from test_sheet_imports import xlsx

from apps.accounting import controls
from apps.accounting import opening_stock as service
from apps.accounting import trial_balance as tb
from apps.catalog.models import InventoryLevel, Product, ProductVariant, VariantStock, Warehouse
from apps.orders.models import InventoryMovement
from apps.shops.models import Store

D = Decimal


class OpeningStockTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("gudang")
        self.store = Store.objects.create(owner=self.owner, name="PT Sinar", slug="sinar")
        self.main = Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama", priority=1)
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", name="Kaos", slug="kaos", price=100000,
            cost_price=D(40000))
        self.shoe = Product.objects.create(store=self.store, sku="M2601", name="Sepatu", slug="sepatu", price=900000,
            cost_price=D(600000))
        self.size = ProductVariant.objects.create(product=self.shoe, name="Hitam / 41", sku="M2601-41", price=900000)

    def test_per_location_with_sizes_and_a_new_warehouse(self):
        rows = service.plan(self.store, service.rows_from_text(
            "KAOS; Gudang Utama; 50; 40000\nKAOS; Toko Makassar; 10;\nM2601-41; Toko Makassar; 3; 650000"))
        self.assertEqual([r.error for r in rows], ["", "", ""])
        changed, made = service.apply(self.store, rows, actor=self.owner)
        self.assertEqual((changed, [w.name for w in made]), (3, ["Toko Makassar"]))
        shop = made[0]
        self.assertEqual(InventoryLevel.objects.get(warehouse=self.main, product=self.kaos).on_hand, 50)
        self.assertEqual(InventoryLevel.objects.get(warehouse=shop, product=self.kaos).on_hand, 10)
        self.size.refresh_from_db()
        self.assertEqual((self.size.stock, self.size.cost_price), (3, D(650000)))
        self.assertEqual(VariantStock.objects.get(variant=self.size, warehouse=shop).on_hand, 3)
        self.assertEqual(InventoryMovement.objects.filter(source_type="setup").count(), 3)
        # 60 x 40.000 + 3 x 650.000 = 4.350.000: Accurate's Persediaan ties with nothing left over
        imported = tb.upload(self.store, xlsx([["No. Akun", "Nama Akun", "Saldo Akhir"],
            ["1-1400", "Persediaan Barang Dagang", 4350000], ["3-1000", "Modal Disetor", -4350000]]),
            date=datetime.date(2026, 12, 31))
        self.assertEqual(tb.check(imported)["warnings"], [])
        tb.post(imported)
        checks = {c.key: c.status for c in controls.run_checks(self.store, datetime.date(2027, 1, 5))}
        self.assertEqual((checks["inventory"], checks["stock_movements"]), ("ok", "ok"))

    def test_bad_rows_are_named_and_nothing_is_saved(self):
        rows = service.plan(self.store, service.rows_from_text(
            "M2601; Gudang Utama; 5\nNOPE-1; Gudang Utama; 1\nKAOS; Gudang Utama; dua\nKAOS;;4\nKAOS; MAIN; 6"))
        self.assertEqual([bool(r.error) for r in rows], [True, True, True, False, True])
        self.assertIn("punya varian", rows[0].error)
        self.assertIn("sudah ada di baris 4", rows[4].error)     # blank and MAIN are the same warehouse
        with self.assertRaises(service.OpeningStockError):
            service.apply(self.store, rows)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_the_page_checks_then_saves(self):
        client = Client()
        client.force_login(self.owner)
        url = reverse("merchant-opening-stock")
        page = client.post(url, {"action": "check", "rows": "KAOS; Gudang Utama; 7; 40000"})
        self.assertContains(page, "Simpan 1 baris")
        client.post(url, {"action": "save", "rows": "KAOS; Gudang Utama; 7; 40000"})
        self.assertEqual(InventoryLevel.objects.get(product=self.kaos).on_hand, 7)

    def test_saldo_awal_after_the_first_sale_says_what_was_sold(self):
        """A new company that sells before Saldo awal has HPP booked and Persediaan below zero: the page shows the
        stock held now, the cost already sold and the amount it books, which together make Persediaan the shelf."""
        from apps.accounting import inventory
        from apps.accounting.ledger import post_entry
        rows = service.plan(self.store, service.rows_from_text("KAOS; Gudang Utama; 48; 40000"))
        service.apply(self.store, rows, actor=self.owner)
        post_entry(self.store, date=datetime.date(2026, 12, 18), memo="HPP 2 kaos",
            amounts={"5100": D(80000), "1400": D(-80000)}, source=("test_sale", 1))
        figures = inventory.opening_stock(self.store)
        self.assertEqual((figures["held"], figures["booked"], figures["to_book"]),
            (D(1920000), D(-80000), D(2000000)))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-opening-balances")).content.decode()
        self.assertIn("stok sekarang Rp1.920.000, sudah terjual Rp80.000", page)
        self.assertIn("jadi dicatat Rp2.000.000", page)
