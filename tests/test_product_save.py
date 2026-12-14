"""Saving the product page the way clients type it (2026-12-10, user: "fix the product save, make sure it caters for
client needs"): starting stock leaves a movement, amounts typed as 55.000 are read, a variant still holding stock is
taken off as a recorded correction, and a product stocked before it had variants divides that stock over the new rows."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.accounting.ledger import post_entry
from apps.accounting.models import StockAdjustment
from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.orders.forms import typed_amount
from apps.orders.models import InventoryMovement
from apps.shops.models import Store

NEW = "/books/setup/products/new/"


def row(i, sku, colour, size, *, price="89000", cost="", stock="0", pk=None, product=None):
    data = {f"variants-{i}-sku": sku, f"variants-{i}-variant_name": colour, f"variants-{i}-size": size,
        f"variants-{i}-price": price, f"variants-{i}-cost_price": cost, f"variants-{i}-stock": stock,
        f"variants-{i}-is_active": "on", f"variants-{i}-attributes": "{}"}
    if pk:
        data[f"variants-{i}-id"] = pk
        data[f"variants-{i}-product"] = product
    return data


def rows(*items, initial=0):
    data = {"variants-TOTAL_FORMS": str(len(items)), "variants-INITIAL_FORMS": str(initial),
        "variants-MIN_NUM_FORMS": "0", "variants-MAX_NUM_FORMS": "1000"}
    for item in items:
        data.update(item)
    return data


class ProductSaveTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_amounts_are_read_as_people_type_them(self):
        for typed, read in (("55.000", "55000"), ("Rp 89.000", "89000"), ("1.250.000", "1250000"),
                ("89.000,50", "89000.50"), ("89000.00", "89000.00"), ("1,250,000", "1250000"), ("89000,5", "89000.5"),
                ("12", "12"), ("abc", "abc")):
            self.assertEqual(typed_amount(typed), read, typed)
        reply = self.client.post(NEW, {"name": "Topi", "sku": "T1", "price": "55.000", "cost_price": "Rp 20.000"})
        self.assertEqual(reply.status_code, 302)
        product = Product.objects.get(sku="T1")
        self.assertEqual((product.price, product.cost_price), (Decimal(55000), Decimal(20000)))

    def test_starting_stock_is_a_movement_not_a_bare_figure(self):
        self.client.post(NEW, {"name": "Topi", "sku": "T1", "price": "55000", "cost_price": "20000",
            "warehouse": self.warehouse.id, "initial_stock": "10"})
        level = InventoryLevel.objects.get(product__sku="T1")
        self.assertEqual(level.on_hand, 10)
        self.assertEqual(list(InventoryMovement.objects.filter(inventory_level=level).values_list(
            "quantity", "source_type")), [(10, "setup")])

    def test_after_the_books_start_starting_stock_is_a_penyesuaian(self):
        post_entry(self.store, date=date.today(), memo="Modal", amounts={"1100": 1000, "3100": -1000},
            source=("test", 1))
        reply = self.client.post(NEW, {"name": "Topi", "sku": "T1", "price": "55000", "warehouse": self.warehouse.id,
            "initial_stock": "10"})
        self.assertEqual(reply.status_code, 200)   # no cost price: refused, nothing saved
        self.assertContains(reply, "Stok awal")
        self.assertFalse(Product.objects.filter(sku="T1").exists())
        reply = self.client.post(NEW, {"name": "Topi", "sku": "T1", "price": "55000", "cost_price": "20.000",
            "warehouse": self.warehouse.id, "initial_stock": "10"})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(StockAdjustment.objects.filter(store=self.store).count(), 1)

    def test_a_deleted_variant_takes_its_stock_off_as_a_correction(self):
        product = Product.objects.create(store=self.store, sku="K1", slug="k1", name="Kaos", price=1000)
        self.client.post(f"/books/setup/products/{product.id}/", {"name": "Kaos", "sku": "K1", "price": "1000", "is_active": "on",
            **rows(row(0, "K1-S", "Hitam", "S", stock="4"))})
        variant = ProductVariant.objects.get(sku="K1-S")
        self.assertEqual(variant.stock, 4)
        reply = self.client.post(f"/books/setup/products/{product.id}/", {"name": "Kaos", "sku": "K1", "price": "1000", "is_active": "on",
            **rows({**row(0, "K1-S", "Hitam", "S", stock="4", pk=variant.id, product=product.id),
                "variants-0-DELETE": "on"}, initial=1)})
        self.assertEqual(reply.status_code, 302)
        variant.refresh_from_db()   # it has movements, so it is switched off rather than deleted
        self.assertEqual((variant.is_active, variant.stock), (False, 0))
        self.assertEqual(list(InventoryMovement.objects.filter(variant=variant).order_by("id").values_list(
            "quantity", "new_on_hand")), [(4, 4), (4, 0)])

    def test_stock_held_before_variants_is_divided_over_the_new_rows(self):
        product = Product.objects.create(store=self.store, sku="TOPI", slug="topi", name="Topi", price=45000,
            cost_price=25000)
        self.client.post(f"/books/setup/products/{product.id}/", {"name": "Topi", "sku": "TOPI", "price": "45000",
            "cost_price": "25000", "stock": "40", "is_active": "on"})
        self.assertEqual(InventoryLevel.objects.get(product=product).on_hand, 40)
        page = self.client.get(f"/books/setup/products/{product.id}/")
        self.assertContains(page, "Produk ini sudah punya stok 40.")
        base = {"name": "Topi", "is_active": "on"}
        reply = self.client.post(f"/books/setup/products/{product.id}/", {**base,
            **rows(row(0, "TOPI-M", "Hitam", "M", stock="10"), row(1, "TOPI-L", "Hitam", "L", stock="10"))})
        self.assertContains(reply, "jumlah stok semua varian harus 40 (sekarang 20)")
        reply = self.client.post(f"/books/setup/products/{product.id}/", {**base,
            **rows(row(0, "TOPI-M", "Hitam", "M", stock="25"), row(1, "TOPI-L", "Hitam", "L", stock="15"))})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(InventoryLevel.objects.get(product=product).on_hand, 0)
        sizes = {v.sku: (v.stock, v.cost_price) for v in product.variants.all()}
        self.assertEqual(sizes, {"TOPI-M": (25, Decimal(25000)), "TOPI-L": (15, Decimal(25000))})
        moved = InventoryMovement.objects.filter(source_type="variant_merge")
        self.assertEqual(sorted(moved.values_list("kind", "quantity")),
            [("transfer_in", 15), ("transfer_in", 25), ("transfer_out", 15), ("transfer_out", 25)])


class MoneyBoxTests(TestCase):
    """2026-12-11, user: "you make mistakes on creating the product": a variant row added with "+ Tambah varian" is
    cloned from the page's template after load, so it was a number box that the rupiah formatting never switched to
    text; typing 1250000 became "1.250.000", which a number box cannot hold, and the browser emptied it ("Isi harga
    jual varian"). Every money box on the product page is a text box from the server now, and merchant-ui.js switches
    any number box it formats."""

    def test_every_money_box_on_the_product_page_is_a_text_box(self):
        import re
        owner = User.objects.create_user("seller-box")
        Store.objects.create(owner=owner, name="Toko", slug="toko-box")
        client = Client()
        client.force_login(owner)
        html = client.get(NEW).content.decode()
        names = ("price", "cost_price", "compare_at_price", "variants-__prefix__-price", "variants-__prefix__-cost_price")
        for name in names:
            tag = re.search(rf'<input[^>]*name="{re.escape(name)}"[^>]*>', html)
            self.assertIsNotNone(tag, name)
            self.assertIn('type="text"', tag.group(0), name)
            self.assertIn("data-rupiah", tag.group(0), name)

    def test_the_shared_script_turns_a_number_box_into_text_before_formatting(self):
        from pathlib import Path

        from django.conf import settings
        script = (Path(settings.BASE_DIR) / "static/js/merchant-ui.js").read_text()
        handler = script[script.index('document.addEventListener("input"'):][:600]
        self.assertIn('event.target.type = "text"', handler)


class CostChangeTests(TestCase):
    """2026-12-11, user: "make sure the backend backbone is good as well": a harga pokok typed on the product page for
    an item still holding stock was saved silently, so Persediaan, the Kartu stok and every later HPP disagreed. Once
    the books run it is re-valued by a Penyesuaian stok "Koreksi salah catat" (out at the old cost, in at the new).

    Worked example: 12 units at Rp80.000 (Persediaan Rp960.000); harga pokok typed 90.000 → PS takes 12 out at 80.000
    and puts 12 in at 90.000: Persediaan +Rp120.000 against 6960, stock 12, Kartu stok value Rp1.080.000."""

    def setUp(self):
        from apps.accounting.ledger import post_entry as post
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.client = Client()
        self.client.force_login(self.owner)
        post(self.store, date=date.today(), memo="Modal", amounts={"1100": 1000, "3100": -1000}, source=("test", 1))
        self.client.post(NEW, {"name": "Tumbler", "sku": "TMB", "price": "125000", "cost_price": "80000",
            "warehouse": self.warehouse.id, "initial_stock": "12"})
        self.product = Product.objects.get(sku="TMB")
        self.url = f"/books/setup/products/{self.product.id}/"

    def balance(self, code):
        from apps.accounting.ledger import account_balances
        return {a.code: a.balance for a in account_balances(self.store)}.get(code, Decimal(0))

    def test_an_import_revalues_a_new_cost_like_the_page(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        upload = SimpleUploadedFile("p.csv", b"sku;harga pokok\nTMB;90000\n")
        reply = self.client.post("/books/products/import/", {"file": upload, "key": "sku"}, follow=True)
        self.assertContains(reply, "dinilai ulang lewat Penyesuaian stok")
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost_price, Decimal(90_000))
        self.assertTrue(self.product.is_active)
        self.assertEqual(self.balance("1400"), Decimal(1_080_000))
        self.assertEqual(self.balance("6960"), Decimal(-120_000))
        self.assertEqual(InventoryLevel.objects.get(product=self.product).on_hand, 12)

    def test_the_worked_example(self):
        from apps.accounting import controls
        from apps.accounting.inventory import reconciliation
        from apps.accounting.inventory_reports import value_by_item
        self.assertEqual(self.balance("1400"), Decimal(960_000))
        reply = self.client.post(self.url, {"name": "Tumbler", "sku": "TMB", "price": "125000", "cost_price": "90.000",
            "is_active": "on"}, follow=True)
        self.assertContains(reply, "dinilai ulang lewat Penyesuaian stok")
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost_price, Decimal(90_000))
        self.assertEqual(InventoryLevel.objects.get(product=self.product).on_hand, 12)
        self.assertEqual(self.balance("1400"), Decimal(1_080_000))
        self.assertEqual(self.balance("6960"), Decimal(-120_000))
        note = StockAdjustment.objects.filter(store=self.store, reason="correction").get()
        self.assertEqual(note.value, Decimal(120_000))
        self.assertEqual(reconciliation(self.store)["difference"], 0)
        row = next(r for r in value_by_item(self.store) if r["product"] == self.product)
        self.assertEqual((row["moved_value"], row["count_value"]), (Decimal(1_080_000), Decimal(1_080_000)))
        self.assertEqual(controls.inventory_by_item(self.store, date.today(), {}).status, controls.OK)

    def test_saving_unchanged_books_nothing(self):
        self.client.post(self.url, {"name": "Tumbler", "sku": "TMB", "price": "130000", "cost_price": "80.000",
            "is_active": "on"})
        self.assertFalse(StockAdjustment.objects.filter(store=self.store, reason="correction").exists())

    def test_reserved_units_refuse_the_change_and_nothing_is_saved(self):
        InventoryLevel.objects.filter(product=self.product).update(reserved=2)
        reply = self.client.post(self.url, {"name": "Tumbler", "sku": "TMB", "price": "125000", "cost_price": "90000",
            "is_active": "on"})
        self.assertContains(reply, "sedang direservasi")
        self.product.refresh_from_db()
        self.assertEqual(self.product.cost_price, Decimal(80_000))
        self.assertEqual(self.balance("1400"), Decimal(960_000))

    def test_a_size_with_stock_is_revalued_on_its_own(self):
        product = Product.objects.create(store=self.store, sku="K1", slug="k1", name="Kaos", price=1000)
        url = f"/books/setup/products/{product.id}/"
        self.client.post(url, {"name": "Kaos", "is_active": "on",
            **rows(row(0, "K1-S", "Hitam", "S", cost="40000", stock="5"), row(1, "K1-M", "Hitam", "M", cost="40000"))})
        small, medium = ProductVariant.objects.get(sku="K1-S"), ProductVariant.objects.get(sku="K1-M")
        before = self.balance("1400")
        reply = self.client.post(url, {"name": "Kaos", "is_active": "on", **rows(
            row(0, "K1-S", "Hitam", "S", cost="44.000", stock="5", pk=small.id, product=product.id),
            row(1, "K1-M", "Hitam", "M", cost="50000", stock="0", pk=medium.id, product=product.id), initial=2)})
        self.assertEqual(reply.status_code, 302)
        small.refresh_from_db(); medium.refresh_from_db()
        self.assertEqual((small.stock, small.cost_price, medium.cost_price), (5, Decimal(44_000), Decimal(50_000)))
        self.assertEqual(self.balance("1400") - before, Decimal(20_000))   # 5 × 4.000; M holds nothing
        self.assertEqual(StockAdjustment.objects.filter(store=self.store, reason="correction").count(), 1)

    def test_before_the_books_start_the_cost_is_simply_typed(self):
        from apps.accounting import stock_adjustments
        other = Store.objects.create(owner=User.objects.create_user("o2"), name="Baru", slug="baru")
        product = Product.objects.create(store=other, sku="X", slug="x", name="X", price=10, cost_price=5)
        self.assertEqual(stock_adjustments.revalue_cost(other, product=product, new_cost=Decimal(7)), [])

    def test_a_product_holding_stock_cannot_turn_digital(self):
        reply = self.client.post(self.url, {"name": "Tumbler", "sku": "TMB", "price": "125000", "cost_price": "80000",
            "is_active": "on", "is_digital": "on", "digital_url": "https://contoh.id/file"})
        self.assertContains(reply, "masih punya stok 12 unit")
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_digital)

    def test_a_size_holding_stock_cannot_be_switched_off_and_still_counts_if_it_was(self):
        from apps.accounting.inventory import stock_valuation
        product = Product.objects.create(store=self.store, sku="K1", slug="k1", name="Kaos", price=1000)
        url = f"/books/setup/products/{product.id}/"
        self.client.post(url, {"name": "Kaos", "is_active": "on",
            **rows(row(0, "K1-S", "Hitam", "S", cost="40000", stock="5"))})
        small = ProductVariant.objects.get(sku="K1-S")
        off = row(0, "K1-S", "Hitam", "S", cost="40000", stock="5", pk=small.id, product=product.id)
        del off["variants-0-is_active"]
        reply = self.client.post(url, {"name": "Kaos", "is_active": "on", **rows(off, initial=1)})
        self.assertContains(reply, "masih punya stok 5")
        small.refresh_from_db()
        self.assertTrue(small.is_active)
        ProductVariant.objects.filter(pk=small.pk).update(is_active=False)    # data from before this rule
        row_ = next(r for r in stock_valuation(self.store)["rows"] if r["variant"] == small)
        self.assertEqual((row_["shelf"], row_["shelf_value"]), (5, Decimal(200_000)))


class SameColourAndSizeTwiceTests(TestCase):
    """Devan's catalog had "Black 36 / 36" beside "Black / 36": two SKUs for one size, its units counted twice
    (2026-12-14). The product page now refuses the second row, whatever the colour's spelling."""

    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_the_same_colour_and_size_under_two_skus_is_refused(self):
        reply = self.client.post(NEW, {"name": "Sepatu", "price": "89000", **rows(
            row(0, "M1-BLK-36", "Black", "36"), row(1, "M1-B36", "Black 36", "36"))})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "Warna dan ukuran ini sudah ada di baris")
        self.assertFalse(Product.objects.filter(name="Sepatu").exists())

    def test_other_sizes_colours_and_a_switched_off_row_are_fine(self):
        second = row(3, "M1-B36", "Black 36", "36")
        second.pop("variants-3-is_active")              # switched off: kept for its history, not counted
        reply = self.client.post(NEW, {"name": "Sepatu", "price": "89000", **rows(
            row(0, "M1-BLK-36", "Black", "36"), row(1, "M1-BLK-37", "Black", "37"), row(2, "M1-WHT-36", "White", "36"),
            second)})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(ProductVariant.objects.filter(product__name="Sepatu", is_active=True).count(), 3)
