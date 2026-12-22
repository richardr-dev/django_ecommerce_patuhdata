"""Product list & search (2026-12-12, user: "product list & search"): search by every word (name, brand, SKU, size
SKU, barcode, SKU alias), filters by category (with its sub-categories), stock (ada / habis / minus) and missing
data (harga pokok, foto, kategori), sort (terlaris, stok paling sedikit…), tiles, bulk changes and the CSV."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.catalog.models import (
    Category,
    InventoryLevel,
    Product,
    ProductVariant,
    SkuAlias,
    Warehouse,
)
from apps.orders.models import Order, OrderItem, StockDeficit
from apps.shops.models import AuditLog, Store, StoreStaff
from apps.tax.models import Invoice

D = Decimal
URL = "/books/setup/products/"


class ProductListTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pl-owner")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma-pl")
        self.client = Client()
        self.client.force_login(self.owner)
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        self.sepatu = Category.objects.create(store=self.store, name="Sepatu", slug="sepatu")
        self.sneakers = Category.objects.create(store=self.store, name="Sneakers", slug="sneakers", parent=self.sepatu)
        self.runner = Product.objects.create(store=self.store, name="Runner Hitam", slug="runner", sku="RUN",
            price=D(300_000), cost_price=D(150_000), brand="Ruuma", category=self.sneakers)
        ProductVariant.objects.create(product=self.runner, name="Hitam / 41", sku="RUN-41", stock=5, price=D(300_000),
            attributes={"Varian": "Hitam", "Ukuran": "41"})
        ProductVariant.objects.create(product=self.runner, name="Hitam / 42", sku="RUN-42", stock=0, price=D(320_000),
            attributes={"Varian": "Hitam", "Ukuran": "42"})
        self.kaos = Product.objects.create(store=self.store, name="Kaos Polos", slug="kaos", sku="KAOS",
            price=D(80_000), barcode="899100")                                 # no cost price, no category
        InventoryLevel.objects.create(warehouse=gudang, product=self.kaos, on_hand=0)
        self.topi = Product.objects.create(store=self.store, name="Topi", slug="topi", sku="TOPI", price=D(50_000),
            cost_price=D(20_000), category=self.sepatu, is_active=False)
        InventoryLevel.objects.create(warehouse=gudang, product=self.topi, on_hand=12)
        SkuAlias.objects.create(store=self.store, alias="SHP-KAOS-01", product=self.kaos)
        order = Order.objects.create(store=self.store, customer_name="B", phone="1", shipping_address="-",
            subtotal=D(80_000), total=D(80_000), status="completed", idempotency_key="pl-1")
        OrderItem.objects.create(order=order, product=self.kaos, name="Kaos", sku="KAOS", unit_price=D(80_000),
            quantity=7, line_total=D(560_000))

    def names(self, query=""):
        page = self.client.get(URL + query)
        self.assertEqual(page.status_code, 200)
        return [row["product"].name for row in page.context["products"]]

    def test_search_takes_every_word_and_aliases(self):
        self.assertEqual(self.names("?q=runner hitam"), ["Runner Hitam"])
        self.assertEqual(self.names("?q=runner putih"), [])
        self.assertEqual(self.names("?q=RUN-42"), ["Runner Hitam"])              # a size's SKU
        self.assertEqual(self.names("?q=899100"), ["Kaos Polos"])                # barcode
        self.assertEqual(self.names("?q=shp-kaos"), ["Kaos Polos"])              # marketplace alias
        self.assertEqual(self.names("?q=ruuma"), ["Runner Hitam"])               # brand

    def test_filters_and_sort(self):
        self.assertEqual(self.names(f"?kategori={self.sepatu.pk}&urut=nama"), ["Runner Hitam", "Topi"])  # with sub
        self.assertEqual(self.names("?kategori=-"), ["Kaos Polos"])
        self.assertEqual(self.names("?stok=habis"), ["Kaos Polos"])
        self.assertEqual(set(self.names("?stok=ada")), {"Runner Hitam", "Topi"})  # 5 units of size 41 count
        self.assertEqual(self.names("?data=tanpa_hpp"), ["Kaos Polos"])
        self.assertEqual(set(self.names("?data=tanpa_foto")), {"Runner Hitam", "Kaos Polos", "Topi"})
        self.assertEqual(self.names("?status=nonaktif"), ["Topi"])
        self.assertEqual(self.names("?urut=terlaris")[0], "Kaos Polos")
        self.assertEqual(self.names("?urut=harga_tinggi"), ["Runner Hitam", "Kaos Polos", "Topi"])
        self.assertEqual(self.names("?urut=stok_rendah")[0], "Kaos Polos")
        page = self.client.get(URL)
        self.assertEqual({k: page.context["counts"][k] for k in ("active", "habis", "tanpa_hpp", "inactive")},
            {"active": 2, "habis": 1, "tanpa_hpp": 1, "inactive": 1})
        self.assertContains(page, "terjual 7 / 30 hari")

    def test_bulk_changes_are_all_or_nothing(self):
        ids = [self.kaos.pk, self.topi.pk]
        self.client.post(URL, {"bulk": "kategori", "category": self.sneakers.pk, "ids": ids})
        self.assertEqual(set(Product.objects.filter(pk__in=ids).values_list("category", flat=True)), {self.sneakers.pk})
        self.client.post(URL, {"bulk": "aktifkan", "ids": ids})
        self.assertTrue(Product.objects.get(pk=self.topi.pk).is_active)
        self.client.post(URL, {"bulk": "nonaktifkan", "ids": [self.kaos.pk, 999999]})       # one unknown: nothing
        self.assertTrue(Product.objects.get(pk=self.kaos.pk).is_active)
        other = Store.objects.create(owner=User.objects.create_user("x"), name="X", slug="x-pl")
        theirs = Product.objects.create(store=other, name="Theirs", slug="t", sku="T", price=1)
        self.client.post(URL, {"bulk": "nonaktifkan", "ids": [theirs.pk]})
        self.assertTrue(Product.objects.get(pk=theirs.pk).is_active)            # another company's product
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="products.bulk_changed").exists())

    def test_a_viewer_cannot_change_in_bulk(self):
        viewer = User.objects.create_user("pl-viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        client = Client()
        client.force_login(viewer)
        page = client.get(URL)
        self.assertNotContains(page, 'id="pl-bulk"')
        response = client.post(URL, {"bulk": "nonaktifkan", "ids": [self.kaos.pk]})
        self.assertIn(response.status_code, (403, 404))
        self.assertTrue(Product.objects.get(pk=self.kaos.pk).is_active)

    def test_the_csv_has_one_row_per_sku_of_the_filtered_list(self):
        body = self.client.get(URL + f"?kategori={self.sepatu.pk}&format=csv").content.decode("utf-8-sig")
        lines = body.splitlines()
        self.assertTrue(lines[0].startswith("sku_induk;sku;nama;warna;ukuran;kategori;barcode;harga jual"))
        self.assertEqual(sorted(line.split(";")[1] for line in lines[1:]), ["RUN-41", "RUN-42", "TOPI"])
        self.assertIn("RUN;RUN-42;Runner Hitam;Hitam;42;Sepatu › Sneakers;;320000;150000;Aktif;0;", body)

    def test_the_csv_goes_back_in_unchanged_and_carries_price_edits(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        body = self.client.get(URL + "?format=csv").content.decode("utf-8-sig")
        reply = self.client.post("/books/products/import/", {"file": SimpleUploadedFile("p.csv", body.encode()),
            "key": "sku"}, follow=True)
        self.assertContains(reply, "Impor selesai")
        self.topi.refresh_from_db()
        self.assertFalse(self.topi.is_active)                                   # Nonaktif stays off
        self.assertEqual(InventoryLevel.objects.get(product=self.topi).on_hand, 12)   # stock never moves
        self.assertEqual(ProductVariant.objects.get(sku="RUN-42").price, D(320_000))
        self.assertEqual(self.runner.variants.count(), 2)
        edited = body.replace(";KAOS;Kaos Polos;", ";KAOS;Kaos Polos Premium;").replace(";320000;", ";345000;")
        self.client.post("/books/products/import/", {"file": SimpleUploadedFile("p.csv", edited.encode()),
            "key": "sku"})
        self.kaos.refresh_from_db()
        self.assertEqual(self.kaos.name, "Kaos Polos Premium")
        self.assertEqual(ProductVariant.objects.get(sku="RUN-42").price, D(345_000))

    def test_bulk_price_change_rounds_and_refuses_a_price_at_zero(self):
        ids = [self.runner.pk, self.kaos.pk]
        self.client.post(URL, {"bulk": "harga", "price_mode": "persen", "price_amount": "10", "price_round": "1000",
            "ids": ids})
        prices = dict(ProductVariant.objects.filter(product=self.runner).values_list("sku", "price"))
        self.assertEqual(prices, {"RUN-41": D(330_000), "RUN-42": D(352_000)})
        self.runner.refresh_from_db()
        self.kaos.refresh_from_db()
        self.assertEqual(self.runner.price, D(330_000))                         # lowest size price
        self.assertEqual(self.kaos.price, D(88_000))
        self.client.post(URL, {"bulk": "harga", "price_mode": "rupiah", "price_amount": "-2.500", "price_round": "100",
            "ids": [self.kaos.pk]})
        self.kaos.refresh_from_db()
        self.assertEqual(self.kaos.price, D(85_500))
        # Rp100.000 off takes Kaos below zero: nothing changes, Runner neither.
        self.client.post(URL, {"bulk": "harga", "price_mode": "rupiah", "price_amount": "-100.000", "ids": ids})
        self.kaos.refresh_from_db()
        self.assertEqual(self.kaos.price, D(85_500))
        self.assertEqual(ProductVariant.objects.get(sku="RUN-41").price, D(330_000))
        self.client.post(URL, {"bulk": "harga", "price_mode": "set", "price_amount": "Rp 99.000", "ids": [self.kaos.pk]})
        self.kaos.refresh_from_db()
        self.assertEqual(self.kaos.price, D(99_000))

    def test_the_product_page_shows_sales_and_stock(self):
        page = self.client.get(f"/books/setup/products/{self.kaos.pk}/")
        self.assertEqual(page.status_code, 200)
        activity = page.context["activity"]
        self.assertEqual((activity["units"], activity["orders"], activity["value"]), (7, 1, D(560_000)))
        self.assertEqual(activity["stock"], 0)
        self.assertContains(page, "Penjualan &amp; stok")
        runner = self.client.get(f"/books/setup/products/{self.runner.pk}/").context["activity"]
        self.assertEqual((runner["stock"], runner["stock_value"], runner["query"]), (5, D(750_000), "Runner Hitam"))

    def both(self, product):
        """(stock, units sold) of a product on the list and on its own page: always the same two figures."""
        row = next(r for r in self.client.get(URL + "?varian=semua").context["products"] if r["product"].pk == product.pk)
        page = self.client.get(f"{URL}{product.pk}/")
        activity = page.context["activity"]
        self.assertEqual((activity["free"], activity["units"]), (row["stock"], row["product"].sold))
        self.assertEqual(row["product"].stock_all, row["stock"])               # what the stock filter and the CSV read
        return activity, page

    def test_the_list_and_the_product_page_show_the_same_stock_and_sales(self):
        """2026-12-22: the page showed 37 where the list said 31 (stok minus left out) and 25 sold where the list
        said 38 (invoices on tempo left out)."""
        size = self.runner.variants.get(sku="RUN-42")
        self.assertEqual(self.both(self.runner)[0]["free"], 5)
        order = Order.objects.create(store=self.store, customer_name="Mitra", phone="1", shipping_address="-",
            subtotal=D(960_000), total=D(960_000), status="pending", idempotency_key="pl-2")   # on tempo, not paid yet
        line = OrderItem.objects.create(order=order, product=self.runner, variant=size, name="Runner", sku="RUN-42",
            unit_price=D(320_000), quantity=8, line_total=D(2_560_000))
        StockDeficit.objects.create(store=self.store, product=self.runner, variant=size, order_item=line, quantity=8,
            covered=1, provisional_cost=D(150_000))
        activity, page = self.both(self.runner)
        self.assertEqual((activity["free"], activity["short"], activity["units"]), (-2, 7, 8))   # 5 on the shelf - 7
        self.assertContains(page, "7 terjual melebihi stok")
        self.assertEqual(self.names("?stok=ada&status=aktif"), [])
        self.assertIn("Runner Hitam", self.names("?stok=minus"))
        # A product without sizes, with safety stock.
        InventoryLevel.objects.filter(product=self.topi).update(safety_stock=2)
        self.assertEqual(self.both(self.topi)[0]["free"], 10)
        # A voided invoice is not a sale, on either screen.
        Invoice.objects.create(store=self.store, order=order, number="INV-PL-2", issued_on=date(2026, 12, 22),
            seller_name="Ruuma", buyer_name="Mitra", subtotal=D(2_560_000), tax_base=D(2_560_000), total=D(2_560_000),
            status=Invoice.STATUS_VOID)
        self.assertEqual(self.both(self.runner)[0]["units"], 0)

    def test_barcode_labels_one_per_sku_or_as_many_as_the_stock(self):
        page = self.client.get(f"/books/products/label/?ids={self.runner.pk}&ids={self.kaos.pk}&ids={self.topi.pk}")
        self.assertEqual(page.status_code, 200)
        self.assertEqual([(lb.sku, lb.code, lb.copies) for lb in page.context["labels"]],
            [("KAOS", "899100", 1), ("RUN-41", "RUN-41", 1), ("RUN-42", "RUN-42", 1), ("TOPI", "TOPI", 1)])
        self.assertContains(page, '<svg class="barcode"', count=4)
        self.assertContains(page, "Rp320.000")
        by_stock = self.client.get(f"/books/products/label/?ids={self.runner.pk}&ids={self.kaos.pk}"
            f"&ids={self.topi.pk}&jumlah=stok&harga=0&ukuran=a4")
        self.assertEqual([(lb.sku, lb.copies) for lb in by_stock.context["labels"]], [("RUN-41", 5), ("TOPI", 12)])
        self.assertEqual((len(by_stock.context["copies"]), by_stock.context["skipped"]), (17, 2))
        self.assertNotContains(by_stock, "Rp300.000")
        theirs = Product.objects.create(store=Store.objects.create(owner=User.objects.create_user("x-pl"), name="X",
            slug="x-pl-lbl"), name="Lain", slug="lain", sku="LAIN", price=D(1))
        self.assertEqual(self.client.get(f"/books/products/label/?ids={theirs.pk}").context["labels"], [])
        self.assertContains(self.client.get(URL), "Cetak label barcode")

    def test_each_product_keeps_a_history_of_what_changed(self):
        self.client.post(URL, {"bulk": "harga", "price_mode": "persen", "price_amount": "10", "price_round": "1000",
            "ids": [self.kaos.pk]})
        self.client.post(URL, {"bulk": "nonaktifkan", "ids": [self.kaos.pk, self.runner.pk]})
        rows = list(AuditLog.objects.filter(object_type="Product", object_id=str(self.kaos.pk)).order_by("created_at"))
        self.assertEqual([r.details["changes"] for r in rows],
            ["Harga jual: 80.000 → 88.000", "Status: Aktif → Nonaktif"])
        runner = AuditLog.objects.get(object_type="Product", object_id=str(self.runner.pk))
        self.assertEqual(runner.details["changes"], "Status: Aktif → Nonaktif")
        page = self.client.get(f"/books/setup/products/{self.kaos.pk}/")
        self.assertContains(page, "Riwayat perubahan")
        self.assertContains(page, "Harga jual: 80.000 → 88.000")

    def test_empty_barcodes_get_an_ean13_of_their_own(self):
        from apps.catalog.barcode_numbers import check_digit, is_valid_ean13
        self.assertEqual(check_digit("400638133393"), "1")                      # 4006381333931
        ProductVariant.objects.filter(sku="RUN-41").update(barcode="2000000000046")   # one of ours already
        response = self.client.post(URL, {"bulk": "barcode", "ids": [self.runner.pk, self.kaos.pk, self.topi.pk]},
            follow=True)
        self.assertContains(response, "2 SKU mendapat barcode baru")
        self.kaos.refresh_from_db()
        self.assertEqual(self.kaos.barcode, "899100")                          # a barcode already set stays
        run42 = ProductVariant.objects.get(sku="RUN-42").barcode
        self.topi.refresh_from_db()
        self.assertEqual(sorted([run42, self.topi.barcode]), ["2000000000053", "2000000000060"])
        self.assertTrue(all(is_valid_ean13(code) for code in (run42, self.topi.barcode)))
        labels = self.client.get(f"/books/products/label/?ids={self.topi.pk}").context["labels"]
        self.assertEqual(labels[0].code, self.topi.barcode)
