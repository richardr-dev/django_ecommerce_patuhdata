"""Marketplace imports, December 2026 round: Shopee discounts per line and at list price, partial returns credited,
TikTok CSV and files without the description row, SKUs matched without minding case and through saved aliases,
"Periksa dulu" before importing, large files in the background, and products (with sizes) from the marketplaces'
own product files."""
import io
from decimal import Decimal
from unittest import mock

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.catalog import marketplace_products as mp
from apps.catalog.models import (
    InventoryLevel,
    Product,
    ProductVariant,
    SkuAlias,
    VariantGroup,
    Warehouse,
)
from apps.channels import order_jobs
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.mapping import map_sku
from apps.channels.models import ChannelOrder, OrderImportJob, SalesChannel
from apps.channels.parsers import parse_order_file
from apps.channels.parsers.shopee import parse_shopee_xlsx
from apps.channels.parsers.tokopedia import parse_tokopedia_xlsx
from apps.channels.services import import_orders
from apps.orders.models import Order
from apps.shops.models import Store
from apps.tax.models import CreditNote, Invoice

SHOPEE = ["No. Pesanan", "Status Pesanan", "Nama Produk", "Nomor Referensi SKU", "Nama Variasi", "Harga Awal",
    "Harga Setelah Diskon", "Jumlah", "Returned quantity", "Diskon Dari Penjual", "Diskon Dari Shopee",
    "Ongkos Kirim Dibayar oleh Pembeli", "Username (Pembeli)", "Nama Penerima", "Waktu Pesanan Dibuat"]


def _xlsx(headers, rows, name="file.xlsx"):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue())


def _shopee(order, sku, *, listed, after, qty=1, returned=0, seller=0, shopee=0, status="Selesai", name="Kopi"):
    return [order, status, name, sku, "", str(listed), str(after), str(qty), str(returned), str(seller), str(shopee),
        "0", "budi", "Budi", "2026-11-20 10:00"]


class Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("mpfix")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-mpfix")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI-01",
            price=100000, cost_price=Decimal(60000))
        self.level = InventoryLevel.objects.create(warehouse=self.warehouse, product=self.kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")

    def stock(self):
        self.level.refresh_from_db()
        return self.level.on_hand


class ShopeeDiscountTests(TestCase):
    def test_every_rows_seller_discount_counts(self):
        orders, _ = parse_shopee_xlsx(_xlsx(SHOPEE, [
            _shopee("A", "S1", listed=100000, after=100000, seller=10000),
            _shopee("A", "S2", listed=50000, after=50000, seller=5000)]))
        self.assertEqual(orders[0].discount, Decimal(15000))
        self.assertEqual(orders[0].total, Decimal(135000))

    def test_the_sale_is_the_list_price_less_the_sellers_discount(self):
        # Rp100.000 listed, Rp20.000 off (Rp15.000 paid by the seller, Rp5.000 by Shopee), 2 units.
        orders, _ = parse_shopee_xlsx(_xlsx(SHOPEE, [
            _shopee("A", "S1", listed=100000, after=80000, qty=2, seller=30000, shopee=10000)]))
        order = orders[0]
        self.assertEqual(order.lines[0].unit_price, Decimal(100000))
        self.assertEqual(order.discount, Decimal(30000))
        self.assertEqual(order.total, Decimal(170000))   # Shopee's Rp10.000 reaches the seller with the payout

    def test_a_gap_without_discount_columns_is_the_sellers(self):
        orders, _ = parse_shopee_xlsx(_xlsx(SHOPEE, [_shopee("A", "S1", listed=100000, after=90000, qty=2)]))
        self.assertEqual((orders[0].lines[0].unit_price, orders[0].discount), (Decimal(100000), Decimal(20000)))


class PartialReturnTests(Base):
    def _import(self, returned):
        orders, _ = parse_shopee_xlsx(_xlsx(SHOPEE, [
            _shopee("A1", "KOPI-01", listed=100000, after=100000, qty=3, returned=returned, seller=30000)]))
        return import_orders(self.channel, orders, finished_only=True)

    def test_units_that_came_back_are_credited_once_and_restocked(self):
        self._import(0)
        self.assertEqual(self.stock(), 47)
        self._import(1)
        note = CreditNote.objects.get()
        self.assertEqual(note.excess_action, CreditNote.EXCESS_PLATFORM)
        line = note.items.get()
        self.assertEqual(line.quantity, 1)
        self.assertEqual(line.unit_price, Decimal(90000))   # Rp100.000 less a third of the Rp30.000 discount
        self.assertEqual(self.stock(), 48)
        self._import(1)
        self.assertEqual(CreditNote.objects.count(), 1)
        self._import(2)
        self.assertEqual(sum(n.items.get().quantity for n in CreditNote.objects.all()), 2)
        self.assertEqual(self.stock(), 49)
        self.assertEqual(Order.objects.get().status, "completed")

    def test_a_new_order_with_a_return_is_credited_at_once(self):
        summary = self._import(1)
        self.assertEqual(summary["partial_returns"], 1)
        self.assertEqual(CreditNote.objects.count(), 1)
        self.assertEqual(self.stock(), 48)

    def test_every_unit_back_is_a_returned_order(self):
        orders, _ = parse_shopee_xlsx(_xlsx(SHOPEE, [
            _shopee("A1", "KOPI-01", listed=100000, after=100000, qty=2, returned=2)]))
        self.assertEqual(orders[0].state, "returned")


TIKTOK = ["Order ID", "Order Status", "Seller SKU", "Product Name", "Variation", "Quantity",
    "Sku Quantity of return", "SKU Unit Original Price", "SKU Seller Discount", "Created Time"]


class TikTokFileTests(Base):
    def test_csv_export_is_read(self):
        text = (",".join(TIKTOK) + "\n" + "586865196962908050,Selesai,KOPI-01,Kopi,,2,0,100000,0,20/11/2026 10:00\n")
        orders, _ = parse_order_file("tiktok_shop", SimpleUploadedFile("pesanan.csv", text.encode()))
        self.assertEqual([(o.external_id, o.lines[0].quantity) for o in orders], [("586865196962908050", 2)])

    def test_a_file_without_the_description_row_keeps_its_first_order(self):
        orders, _ = parse_tokopedia_xlsx(_xlsx(TIKTOK, [
            ["111", "Selesai", "KOPI-01", "Kopi", "", "1", "0", "100000", "0", ""],
            ["222", "Selesai", "KOPI-01", "Kopi", "", "1", "0", "100000", "0", ""]]))
        self.assertEqual([o.external_id for o in orders], ["111", "222"])

    def test_the_description_row_is_still_skipped(self):
        orders, _ = parse_tokopedia_xlsx(_xlsx(TIKTOK, [
            ["Platform unique order ID.", "Current order status.", "", "", "", "", "", "", "", ""],
            ["111", "Selesai", "KOPI-01", "Kopi", "", "1", "0", "100000", "0", ""]]))
        self.assertEqual([o.external_id for o in orders], ["111"])

    def test_an_order_id_typed_as_a_number_stays_a_whole_number(self):
        # Excel holds 15 significant digits; TikTok writes its 18-digit IDs as text, which is kept as is.
        orders, _ = parse_tokopedia_xlsx(_xlsx(TIKTOK, [
            [586865196962908.0, "Selesai", "KOPI-01", "Kopi", "", 1.0, 0, 100000.0, 0, ""]]))
        self.assertEqual((orders[0].external_id, orders[0].lines[0].quantity), ("586865196962908", 1))

    def test_partial_return_is_read(self):
        orders, _ = parse_tokopedia_xlsx(_xlsx(TIKTOK, [
            ["111", "Selesai", "KOPI-01", "Kopi", "", "3", "1", "100000", "0", ""]]))
        self.assertEqual((orders[0].state, orders[0].lines[0].returned), ("completed", 1))


def _order(external_id, sku, quantity=1):
    return MarketplaceOrder(external_id=external_id, buyer_name="Budi", phone="budi", address="Bandung",
        status_text="Selesai", lines=[OrderLine(sku=sku, quantity=quantity, unit_price=Decimal(100000))])


class SkuMatchTests(Base):
    def test_case_and_spaces_do_not_matter(self):
        summary = import_orders(self.channel, [_order("A", " kopi-01 ")], finished_only=True)
        self.assertEqual((summary["created"], summary["new_products"]), (1, 0))
        self.assertEqual(Product.objects.filter(store=self.store).count(), 1)
        self.assertEqual(self.stock(), 49)

    def test_a_saved_alias_is_found(self):
        SkuAlias.objects.create(store=self.store, alias="KP-1", product=self.kopi)
        summary = import_orders(self.channel, [_order("A", "kp-1")], finished_only=True)
        self.assertEqual((summary["created"], summary["new_products"]), (1, 0))

    def test_a_mapping_on_one_shop_is_known_everywhere(self):
        map_sku(self.channel, "SHP-KOPI", product=self.kopi)
        self.assertTrue(SkuAlias.objects.filter(store=self.store, alias="shp-kopi", product=self.kopi).exists())
        tiktok = SalesChannel.objects.create(store=self.store, platform="tokopedia", name="Toko TikTok")
        summary = import_orders(tiktok, [_order("T", "SHP-KOPI")], finished_only=True)
        self.assertEqual(summary["new_products"], 0)


class CheckTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def _post(self, rows, **extra):
        return self.client.post(reverse("merchant-import-statuses") + extra.pop("query", ""), {"platform": "shopee",
            "states": ["completed", "cancelled", "returned"], "file": _xlsx(SHOPEE, rows), **extra})

    def test_check_reports_without_writing(self):
        Product.objects.create(store=self.store, name="Teh", slug="teh", sku="TEH-01", price=50000)
        page = self._post([
            _shopee("A", "KOPI-01", listed=100000, after=100000, qty=60),
            _shopee("B", "teh01", listed=50000, after=50000, name="Teh"),
            _shopee("C", "KOPI-01", listed=100000, after=100000, status="Batal")])
        report = page.context["report"]
        self.assertEqual(report["counts"]["new"], 2)
        self.assertEqual(report["counts"]["cancelled"], 1)
        self.assertEqual([(u["code"], u["suggested"]) for u in report["unknown"]], [("teh01", "TEH-01")])
        self.assertEqual([(s["sku"], s["wanted"], s["available"]) for s in report["short"]], [("KOPI-01", 60, 50)])
        self.assertContains(page, "SKU belum dikenal")
        self.assertEqual(Order.objects.count(), 0)

    def test_saving_a_match_is_used_at_once(self):
        Product.objects.create(store=self.store, name="Teh", slug="teh", sku="TEH-01", price=50000)
        rows = [_shopee("B", "teh01", listed=50000, after=50000, name="Teh")]
        page = self._post(rows, query="?match=1", match_from=["teh01"], match_to=["TEH-01"])
        self.assertEqual(page.context["saved_matches"], 1)
        self.assertEqual(page.context["report"]["unknown"], [])
        self.assertEqual(Order.objects.count(), 0)


class BackgroundTests(Base):
    def test_a_large_file_is_imported_by_the_worker(self):
        self.client.force_login(self.owner)
        rows = [_shopee(f"O{n}", "KOPI-01", listed=100000, after=100000) for n in range(5)]
        with mock.patch.object(order_jobs, "DIRECT_LIMIT", 2), mock.patch.object(order_jobs, "CHUNK", 2):
            page = self.client.post(reverse("merchant-import"), {"platform": "shopee",
                "states": ["completed"], "file": _xlsx(SHOPEE, rows)})
            job = OrderImportJob.objects.get()
            self.assertRedirects(page, reverse("merchant-import-jobs") + f"?id={job.pk}", fetch_redirect_response=False)
            self.assertEqual(Order.objects.count(), 0)
            order_jobs.run_jobs(seconds=30)
        job.refresh_from_db()
        self.assertEqual((job.status, job.position, job.summary["created"]), ("done", 5, 5))
        self.assertEqual(ChannelOrder.objects.filter(batch=job.batch).count(), 5)
        self.assertEqual(job.batch.order_count, 5)
        self.assertEqual(self.stock(), 45)
        self.assertEqual(Invoice.objects.count(), 5)
        progress = self.client.get(reverse("merchant-import-jobs") + f"?id={job.pk}")
        self.assertContains(progress, "selesai")

    def test_a_job_continues_where_it_stopped(self):
        orders = [_order(f"O{n}", "KOPI-01") for n in range(4)]
        job = order_jobs.queue(self.channel, orders[:2], file_name="a.xlsx", actor=self.owner,
            options={"finished_only": True, "states": ["completed"]})
        import_orders(self.channel, orders[:1], finished_only=True)    # one already in
        order_jobs.run_job(job)
        job.refresh_from_db()
        self.assertEqual((job.summary["created"], job.summary["duplicates"]), (1, 1))


SHOPEE_PRODUCTS = [["et_title_product_id", "et_title_product_name", "et_title_variation_name", "", "", "", ""],
    ["Kode Produk", "Nama Produk", "Nama Variasi", "SKU Induk", "SKU", "Harga", "Stok"],
    ["", "Wajib", "", "", "", "Wajib", "Wajib"],
    ["9001", "Sepatu Lari", "Hitam,41", "M3601", "M3601-BLK-41", "450.000", "5"],
    ["9001", "Sepatu Lari", "Hitam,42", "M3601", "M3601-BLK-42", "450.000", "3"],
    ["9001", "Sepatu Lari", "Putih,41", "M3601", "", "475.000", "2"],
    ["9002", "Kaos Polos", "", "", "KAOS-01", "75000", "10"]]


def _sheet(rows, name="produk.xlsx"):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue())


class ProductImportTests(Base):
    def test_split_variation(self):
        self.assertEqual(mp.split_variation("Hitam,41"), ("Hitam", "41"))
        self.assertEqual(mp.split_variation("41"), ("Standar", "41"))
        self.assertEqual(mp.split_variation("XL"), ("Standar", "XL"))
        self.assertEqual(mp.split_variation("Motif Bunga"), ("Motif Bunga", "All Size"))
        self.assertEqual(mp.split_variation("Hitam", "42"), ("Hitam", "42"))

    def test_products_with_varian_and_sizes_are_made(self):
        products, skipped = mp.read(SHOPEE_PRODUCTS)
        self.assertEqual(skipped, 1)    # the "Wajib" row
        plans = mp.plan(self.store, products)
        self.assertEqual(mp.summary(plans), {"create": 2, "update": 0, "error": 0, "sizes": 3})
        counts = mp.apply(self.store, plans, actor=self.owner)
        self.assertEqual(counts, {"created": 2, "updated": 0, "sizes": 3})
        shoe = Product.objects.get(store=self.store, name="Sepatu Lari")
        self.assertEqual((shoe.sku, shoe.price), ("M3601", Decimal(450000)))
        self.assertEqual(set(VariantGroup.objects.filter(product=shoe).values_list("name", flat=True)),
            {"Hitam", "Putih"})
        black = ProductVariant.objects.get(sku="M3601-BLK-41")
        self.assertEqual((black.size, black.group.name, black.stock, black.price), ("41", "Hitam", 5, Decimal(450000)))
        white = ProductVariant.objects.get(product=shoe, group__name="Putih")
        self.assertEqual((white.stock, white.price), (2, Decimal(475000)))
        alias = SkuAlias.objects.get(store=self.store, variant=white)
        self.assertEqual(alias.alias, mp.placeholder("Sepatu Lari", "Putih,41").lower())
        kaos = Product.objects.get(store=self.store, sku="KAOS-01")
        self.assertEqual(InventoryLevel.objects.get(product=kaos).on_hand, 10)

    def test_orders_then_find_the_sizes(self):
        mp.apply(self.store, mp.plan(self.store, mp.read(SHOPEE_PRODUCTS)[0]))
        ProductVariant.objects.filter(product__store=self.store).update(cost_price=Decimal(200000))
        white_code = mp.placeholder("Sepatu Lari", "Putih,41")
        summary = import_orders(self.channel, [_order("A", "M3601-BLK-41"), _order("B", white_code)],
            finished_only=True)
        self.assertEqual((summary["created"], summary["new_products"], summary["no_stock"]), (2, 0, 0))
        self.assertEqual(ProductVariant.objects.get(sku="M3601-BLK-41").stock, 4)

    def test_a_second_file_updates_prices_and_adds_sizes_without_touching_stock(self):
        mp.apply(self.store, mp.plan(self.store, mp.read(SHOPEE_PRODUCTS)[0]))
        again = [SHOPEE_PRODUCTS[1],
            ["9001", "Sepatu Lari", "Hitam,41", "M3601", "M3601-BLK-41", "399000", "99"],
            ["9001", "Sepatu Lari", "Hitam,43", "M3601", "M3601-BLK-43", "450000", "4"]]
        plans = mp.plan(self.store, mp.read(again)[0])
        self.assertEqual(mp.summary(plans), {"create": 0, "update": 1, "error": 0, "sizes": 1})
        mp.apply(self.store, plans)
        black = ProductVariant.objects.get(sku="M3601-BLK-41")
        self.assertEqual((black.price, black.stock), (Decimal(399000), 5))
        self.assertEqual(ProductVariant.objects.get(sku="M3601-BLK-43").stock, 4)

    def test_a_sku_taken_by_another_product_is_refused(self):
        rows = [SHOPEE_PRODUCTS[1], ["9003", "Lain", "Merah,40", "", "KOPI-01", "1000", "1"]]
        plans = mp.plan(self.store, mp.read(rows)[0])
        self.assertEqual(plans[0].action, "create")
        rows = [SHOPEE_PRODUCTS[1], ["9003", "Lain", "", "", "KOPI-01", "1000", "1"]]
        plans = mp.plan(self.store, mp.read(rows)[0])
        self.assertEqual(plans[0].action, "update")   # a product with that SKU: its price is updated
        variant_rows = [SHOPEE_PRODUCTS[1], ["9004", "Sandal", "Merah,40", "", "M-1", "1000", "1"],
            ["9005", "Topi", "Biru,1", "", "M-1", "1000", "1"]]
        plans = mp.plan(self.store, mp.read(variant_rows)[0])
        self.assertTrue(any("dua produk" in e for p in plans for e in p.errors))
        with self.assertRaises(mp.ImportError_):
            mp.apply(self.store, plans)
        self.assertFalse(Product.objects.filter(store=self.store, name="Sandal").exists())

    def test_a_product_holding_stock_without_sizes_is_not_split(self):
        rows = [SHOPEE_PRODUCTS[1], ["9006", "Kopi", "Hitam,41", "KOPI-01", "", "1000", "1"]]
        plans = mp.plan(self.store, mp.read(rows)[0])
        self.assertIn("Gabung jadi varian", plans[0].errors[0])

    def test_page_preview_and_import(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-product-import-marketplace")
        self.assertContains(self.client.get(url), "Impor produk dari Shopee")
        preview = self.client.post(url, {"action": "preview", "file": _sheet(SHOPEE_PRODUCTS)})
        self.assertContains(preview, "Hasil pemeriksaan")
        self.assertContains(preview, "Hitam / 41")
        self.assertFalse(Product.objects.filter(name="Sepatu Lari").exists())
        done = self.client.post(url, {"action": "import", "file": _sheet(SHOPEE_PRODUCTS)})
        self.assertRedirects(done, reverse("merchant-entity-list", args=["products"]), fetch_redirect_response=False)
        self.assertTrue(Product.objects.filter(name="Sepatu Lari").exists())

    def test_csv_file(self):
        text = "Product ID,Product Name,Variation,Seller SKU,Price,Stock\n1,Topi,M,TOPI-M,50000,3\n"
        products, _ = mp.read([line.split(",") for line in text.strip().split("\n")])
        plans = mp.plan(self.store, products)
        mp.apply(self.store, plans)
        self.assertEqual(ProductVariant.objects.get(sku="TOPI-M").size, "M")


class SameItemTwiceTests(Base):
    """One order with the same product on two rows (2 + 3 units): the shelf moves by all five, both ways."""

    def test_the_shelf_moves_by_every_line_and_comes_back_whole(self):
        from apps.orders.inventory import return_order_inventory
        data = MarketplaceOrder(external_id="DOBEL", buyer_name="Budi", phone="budi", address="Bandung",
            status_text="Selesai", lines=[OrderLine(sku="KOPI-01", quantity=q, unit_price=Decimal(100000))
                for q in (2, 3)])
        import_orders(self.channel, [data], finished_only=True)
        self.assertEqual(self.stock(), 45)
        self.assertEqual(self.level.reserved, 0)
        order = ChannelOrder.objects.get(external_order_id="DOBEL").order
        return_order_inventory(order)
        self.assertEqual(self.stock(), 50)
        self.kopi.refresh_from_db()
        self.assertEqual(self.kopi.cost_price, Decimal(60000))

    def test_a_reservation_given_back_leaves_nothing_reserved(self):
        from apps.orders.inventory import release_order_inventory, reserve_from_levels
        from apps.orders.models import Order, OrderItem
        order = Order.objects.create(store=self.store, customer_name="Budi", phone="-", shipping_address="-",
            subtotal=500000, total=500000, idempotency_key="dobel")
        for quantity in (2, 3):
            item = OrderItem.objects.create(order=order, product=self.kopi, name="Kopi", sku="KOPI-01",
                unit_price=100000, quantity=quantity, line_total=100000 * quantity)
            self.level.refresh_from_db()
            reserve_from_levels(item, [self.level], quantity)
        release_order_inventory(order)
        self.assertEqual((self.stock(), self.level.reserved), (50, 0))
