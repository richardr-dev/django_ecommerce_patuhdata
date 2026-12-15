"""Variants are edited on their product's page, each with its own SKU, price and stock, instead
of on a separate list where the seller types the parent product's SKU."""
from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.orders.models import InventoryMovement
from apps.shops.models import Store

PRODUCT = {"name": "Kaos", "slug": "kaos", "sku": "KAOS", "price": "100000", "is_active": "on",
    "weight_grams": 200, "length_cm": 10, "width_cm": 10, "height_cm": 2, "preorder_days": 1}


def variant_rows(rows, initial=0):
    data = {"variants-TOTAL_FORMS": str(len(rows)), "variants-INITIAL_FORMS": str(initial),
        "variants-MIN_NUM_FORMS": "0", "variants-MAX_NUM_FORMS": "1000"}
    for index, row in enumerate(rows):
        data.update({f"variants-{index}-{key}": value for key, value in row.items()})
    return data


class ProductVariantTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.seller = Client()
        self.seller.force_login(self.owner)

    def test_a_new_product_is_created_with_its_variants(self):
        reply = self.seller.post("/books/setup/products/new/", {**PRODUCT, "initial_stock": 5,
            **variant_rows([
                {"name": "S", "sku": "KAOS-S", "price": "100000", "stock": 4, "is_active": "on",
                 "attributes": '{"Ukuran": "S"}'},
                {"name": "M", "sku": "KAOS-M", "price": "110000", "stock": 6, "is_active": "on"},
            ])})
        self.assertEqual(reply.status_code, 302)
        product = Product.objects.get(sku="KAOS")
        small, medium = product.variants.order_by("id")
        self.assertEqual((small.sku, small.stock, small.attributes), ("KAOS-S", 4, {"Varian": "S"}))
        self.assertEqual((medium.effective_price, medium.stock), (110000, 6))
        # Stock lives on the variants, so no warehouse stock is created for the product itself.
        self.assertFalse(InventoryLevel.objects.filter(product=product).exists())
        self.assertEqual(InventoryMovement.objects.filter(variant__product=product).count(), 2)

    def test_editing_variant_stock_on_the_product_page_is_logged(self):
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        variant = ProductVariant.objects.create(product=product, name="S", sku="KAOS-S", stock=3, reserved=1)
        page = self.seller.get(f"/books/setup/products/{product.id}/")
        self.assertContains(page, 'id="variants"')
        self.assertContains(page, "KAOS-S")
        reply = self.seller.post(f"/books/setup/products/{product.id}/", {**PRODUCT, **variant_rows(
            [{"id": variant.id, "name": "S", "sku": "KAOS-S", "price": "100000", "stock": 9, "is_active": "on"}],
            initial=1)})
        self.assertEqual(reply.status_code, 302)
        variant.refresh_from_db()
        self.assertEqual((variant.stock, variant.reserved), (9, 1))
        movement = InventoryMovement.objects.get(variant=variant)
        self.assertEqual((movement.previous_on_hand, movement.new_on_hand, movement.actor), (3, 9, self.owner))

    def test_variant_stock_cannot_drop_below_reserved_units(self):
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        variant = ProductVariant.objects.create(product=product, name="S", sku="KAOS-S", stock=5, reserved=4)
        reply = self.seller.post(f"/books/setup/products/{product.id}/", {**PRODUCT, **variant_rows(
            [{"id": variant.id, "name": "S", "sku": "KAOS-S", "price": "100000", "stock": 2, "is_active": "on"}],
            initial=1)})
        self.assertEqual(reply.status_code, 200)
        variant.refresh_from_db()
        self.assertEqual(variant.stock, 5)

    def test_variant_skus_must_be_unique_in_the_store(self):
        Product.objects.create(store=self.store, sku="TOPI", slug="topi", name="Topi", price=50000)
        reply = self.seller.post("/books/setup/products/new/", {**PRODUCT, **variant_rows([
            {"name": "S", "sku": "topi", "price": "100000", "stock": 1, "is_active": "on"},
            {"name": "M", "sku": "KAOS-M", "price": "100000", "stock": 1, "is_active": "on"},
            {"name": "L", "sku": "kaos-m", "price": "100000", "stock": 1, "is_active": "on"},
        ])})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "sudah dipakai produk atau varian lain")
        self.assertContains(reply, "Topi")
        self.assertContains(reply, "dipakai dua kali")
        self.assertFalse(Product.objects.filter(sku="KAOS").exists())

    def test_deleting_a_variant(self):
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        variant = ProductVariant.objects.create(product=product, name="S", sku="KAOS-S", stock=3)
        self.seller.post(f"/books/setup/products/{product.id}/", {**PRODUCT, **variant_rows(
            [{"id": variant.id, "name": "S", "sku": "KAOS-S", "stock": 3, "is_active": "on",
              "DELETE": "on"}], initial=1)})
        self.assertFalse(ProductVariant.objects.filter(id=variant.id).exists())

    def test_the_standalone_variant_pages_lead_to_the_product(self):
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        variant = ProductVariant.objects.create(product=product, name="S", sku="KAOS-S")
        self.assertRedirects(self.seller.get("/books/setup/variants/"), "/books/setup/products/")
        reply = self.seller.get(f"/books/setup/variants/{variant.id}/")
        self.assertEqual(reply["Location"], f"/books/setup/products/{product.id}/#variants")
        self.assertNotContains(self.seller.get("/books/"), "/books/setup/variants/")

    def test_the_product_list_counts_variants_and_finds_them_by_sku(self):
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        ProductVariant.objects.create(product=product, name="S", sku="KAOS-S")
        ProductVariant.objects.create(product=product, name="M", sku="KAOS-M")
        page = self.seller.get("/books/setup/products/?q=KAOS-M")
        self.assertContains(page, "Varian")
        self.assertContains(page, "Kaos")
        self.assertContains(page, "KAOS-S")
        self.assertContains(page, "KAOS-M")
        self.assertContains(page, "2 varian")
        self.assertContains(page, 'class="is-hit"')   # the size searched for is marked, its product opened
        self.assertNotContains(page, f'id="pl-v{product.id}" data-pl-for="{product.id}" hidden')

    def test_the_product_list_groups_sizes_by_warna_with_price_range_and_minus(self):
        """Easy to read (2026-12-10, user: "the product list ... toggle to see the variants, easy to read"): a product
        row says "2 warna · 3 varian" and its price range; opened, its sizes sit under their warna with SKU, price and
        stock, a size owed shows -2 in red. Closed by default without a search; the page does not query per row."""
        from apps.catalog.models import VariantGroup
        from apps.orders.models import StockDeficit
        product = Product.objects.create(store=self.store, sku="SPT", slug="spt", name="Sepatu Lari", price=300000)
        black = VariantGroup.objects.create(product=product, name="Hitam")
        white = VariantGroup.objects.create(product=product, name="Putih")
        b41 = ProductVariant.objects.create(product=product, group=black, name="Hitam / 41", sku="SPT-H-41",
            price=300000, stock=5, attributes={"Ukuran": "41"})
        ProductVariant.objects.create(product=product, group=black, name="Hitam / 42", sku="SPT-H-42", price=320000,
            stock=0, attributes={"Ukuran": "42"})
        ProductVariant.objects.create(product=product, group=white, name="Putih / 41", sku="SPT-P-41", price=300000,
            stock=1, attributes={"Ukuran": "41"})
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        b41.cost_price = 150000
        b41.save(update_fields=["cost_price"])
        from apps.tax.sales import create_sales_invoice
        create_sales_invoice(self.store, buyer_name="Budi", actor=self.owner,   # 5 on the shelf, 7 sold
            lines=[{"product": product, "variant": b41, "qty": 7, "unit_price": 300000}])
        self.assertTrue(StockDeficit.objects.filter(variant=b41).exists())
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.seller.get("/books/setup/products/")   # warm the per-session lookups
        with CaptureQueriesContext(connection) as few:
            self.seller.get("/books/setup/products/")
        for n in range(6):   # more rows, with variants, cost no more queries
            other = Product.objects.create(store=self.store, sku=f"P{n}", slug=f"p{n}", name=f"Produk {n}", price=1000)
            ProductVariant.objects.create(product=other, name="S", sku=f"P{n}-S", stock=1)
        with CaptureQueriesContext(connection) as many:
            page = self.seller.get("/books/setup/products/")
        self.assertEqual(len(many), len(few))
        html = page.content.decode()
        self.assertIn("2 warna · 3 varian", html)
        self.assertIn("Rp300.000 – Rp320.000", html)
        self.assertIn('<b class="stock-minus">-2</b>', html)   # 5 on the shelf, 7 sold
        self.assertIn("SPT-P-41", html)
        self.assertIn(f'id="pl-v{product.id}" data-pl-for="{product.id}" hidden', html)   # closed until opened
        self.assertIn("Buka semua varian", html)

    def test_switched_off_sizes_stay_out_of_the_opened_list_until_asked_for(self):
        """PT Sinar had every size entered twice; the old set was zeroed and switched off (a size with stock history
        can never be deleted). The list then shows the one live set, with a link to see the switched-off sizes."""
        product = Product.objects.create(store=self.store, sku="ZNK", slug="znk", name="Zenko", price=998000)
        ProductVariant.objects.create(product=product, name="Black 36 / 36", sku="ZNK-BLACK-36-36", is_active=False)
        ProductVariant.objects.create(product=product, name="Black / 36", sku="ZNK-36-Black", price=998000)
        page = self.seller.get("/books/setup/products/")
        self.assertContains(page, "ZNK-36-Black")
        self.assertNotContains(page, "ZNK-BLACK-36-36")
        self.assertContains(page, "1 varian nonaktif disembunyikan")
        self.assertContains(page, "1 varian")                  # the count is of the live sizes
        shown = self.seller.get("/books/setup/products/?varian=semua")
        self.assertContains(shown, "ZNK-BLACK-36-36")
        self.assertContains(shown, "Sembunyikan varian nonaktif")
        found = self.seller.get("/books/setup/products/?q=ZNK-BLACK-36-36")   # a search names it, so it shows
        self.assertContains(found, "ZNK-BLACK-36-36")
