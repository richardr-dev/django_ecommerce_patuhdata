"""Product entry kept simple (2026-12-06): no slug box anywhere on the product side, optional groups folded,
and "Simpan & tambah produk lain" for entering many products in a row."""
from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.catalog.models import Category, Product, Warehouse
from apps.shops.models import Store

PRODUCT = {"name": "Kaos Polos Hitam", "sku": "KAOS-HTM", "price": "100000", "is_active": "on"}


class ProductEntryTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_the_product_page_has_no_slug_and_folds_the_optional_groups(self):
        html = self.client.get("/books/setup/products/new/").content.decode()
        self.assertNotIn('name="slug"', html)
        self.assertNotIn("Slug", html)
        self.assertIn('class="panel pf-sec pf-fold">', html)    # both optional groups closed
        self.assertNotIn("pf-fold\" open", html)
        self.assertIn("Simpan &amp; tambah produk lain", html)
        self.assertIn("mis. KAOS-HTM", html)

    def test_a_new_product_gets_its_address_from_the_name(self):
        self.client.post("/books/setup/products/new/", PRODUCT)
        self.client.post("/books/setup/products/new/", {**PRODUCT, "sku": "KAOS-HTM-2", "slug": "typed"})
        slugs = sorted(Product.objects.filter(store=self.store).values_list("slug", flat=True))
        self.assertEqual(slugs, ["kaos-polos-hitam", "kaos-polos-hitam-2"])   # a posted slug is ignored

    def test_editing_keeps_the_address(self):
        product = Product.objects.create(store=self.store, sku="K1", slug="lama", name="Kaos", price=1000)
        reply = self.client.post(f"/books/setup/products/{product.id}/", {**PRODUCT, "sku": "K1", "name": "Kaos baru"})
        self.assertEqual(reply.status_code, 302)
        product.refresh_from_db()
        self.assertEqual((product.name, product.slug), ("Kaos baru", "lama"))

    def test_save_and_add_another_opens_a_blank_page_with_the_same_category(self):
        category = Category.objects.create(store=self.store, name="Kaos", slug="kaos")
        reply = self.client.post("/books/setup/products/new/", {**PRODUCT, "category": category.id,
            "warehouse": self.warehouse.id, "initial_stock": 3, "then": "lagi"})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(reply["Location"],
            f"/books/setup/products/new/?category={category.id}&warehouse={self.warehouse.id}")
        page = self.client.get(reply["Location"])
        self.assertEqual(page.context["form"]["category"].value(), str(category.id))
        self.assertEqual(page.context["form"]["name"].value(), None)
        self.assertTrue(Product.objects.filter(store=self.store, sku="KAOS-HTM").exists())

    def test_a_group_holding_data_opens_by_itself(self):
        product = Product.objects.create(store=self.store, sku="K1", slug="k1", name="Kaos", price=1000,
            brand="Nike")
        html = self.client.get(f"/books/setup/products/{product.id}/").content.decode()
        self.assertEqual(html.count('pf-fold" open'), 1)   # Dimensi & atribut open, Detail marketplace closed

    def test_a_repeated_sku_is_refused_with_a_message(self):
        Product.objects.create(store=self.store, sku="KAOS-HTM", slug="x", name="Kaos lama", price=1000)
        reply = self.client.post("/books/setup/products/new/", {**PRODUCT, "sku": "kaos-htm"})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "sudah dipakai produk “Kaos lama”")
        self.assertEqual(Product.objects.filter(store=self.store).count(), 1)

    def test_the_category_form_has_no_slug(self):
        html = self.client.get("/books/setup/categories/new/").content.decode()
        self.assertNotIn('name="slug"', html)
        self.client.post("/books/setup/categories/new/", {"name": "Sepatu Lari"})
        self.assertEqual(Category.objects.get(store=self.store).slug, "sepatu-lari")


class IndonesianDateTests(TestCase):
    def test_months_are_indonesian_whatever_the_locale(self):
        import datetime

        from django.utils import timezone, translation

        from apps.shops.dates import tgl
        with translation.override("en"):
            self.assertEqual(tgl(datetime.date(2026, 12, 6)), "06 Des 2026")
            self.assertEqual(tgl(datetime.date(2026, 8, 1), year=False), "01 Agu")
            self.assertEqual(tgl(datetime.date(2026, 5, 1), long=True), "01 Mei 2026")
            moment = timezone.make_aware(datetime.datetime(2026, 12, 6, 7, 5))
            self.assertEqual(tgl(moment, time=True), f"06 Des 2026 {timezone.localtime(moment):%H:%M}")
        self.assertEqual(tgl(None), "")


class CompanyUniqueCodeTests(TestCase):
    """A per-company code typed twice is a message under the field, never a database error page."""

    def setUp(self):
        self.owner = User.objects.create_user("seller2")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma2")

    def test_warehouse_and_coupon_codes(self):
        from apps.orders.forms import CouponForm, WarehouseForm
        from apps.orders.models import Coupon
        Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        form = WarehouseForm({"name": "Gudang 2", "code": "MAIN"}, store=self.store)
        self.assertFalse(form.is_valid())
        self.assertIn("sudah dipakai", form.errors["code"][0])
        Coupon.objects.create(store=self.store, code="HEMAT", kind="percent", value=10)
        form = CouponForm({"code": "HEMAT", "kind": "percent", "value": "5"}, store=self.store)
        self.assertFalse(form.is_valid())
        self.assertIn("sudah dipakai", form.errors["code"][0])
        other = Store.objects.create(owner=self.owner, name="Lain", slug="lain")
        form = WarehouseForm({"name": "Gudang", "code": "MAIN"}, store=other)
        form.is_valid()
        self.assertNotIn("code", form.errors)   # another company may use the same code


class AmountParserTests(TestCase):
    """A box pre-filled with a saved cost ("60000.00") was read as 6.000.000 by scripts that dropped every dot
    (Penyesuaian stok, Beli tunai, bills, purchase orders...). Every page script must read both "60000.00" and
    the typed "60.000" (the robust ``num`` in those templates)."""

    def test_no_template_drops_every_dot_blindly(self):
        import pathlib
        import re
        naive = re.compile(r'function num\((?:v|t)\)\s*\{\s*return\s+(?:Number|parseFloat)\(\s*(?:String\()?\(?\s*[vt]\s*\|\|\s*"0?"\s*\)?\)?'
            r'\.replace\(/\\\./g,\s*""\)')
        offenders = [str(path) for path in pathlib.Path("templates").rglob("*.html") if naive.search(path.read_text())]
        self.assertEqual(offenders, [])
