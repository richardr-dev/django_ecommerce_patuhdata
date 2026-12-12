"""Salin produk: a new product page filled from an existing one; SKU, barcode, photos and stock left out."""
import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.catalog.models import Category, Product, ProductVariant
from apps.shops.models import Store

D = Decimal


class ProductCopyTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("copy-owner")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma-copy")
        self.client = Client()
        self.client.force_login(self.owner)
        self.category = Category.objects.create(store=self.store, name="Sepatu", slug="sepatu")
        self.runner = Product.objects.create(store=self.store, name="Runner Hitam", slug="runner", sku="RUN",
            price=D(300_000), cost_price=D(150_000), brand="Ruuma", category=self.category, barcode="8991",
            weight_grams=800, attributes={"Bahan": "Mesh"})
        ProductVariant.objects.create(product=self.runner, name="Hitam / 41 / Karet", sku="RUN-41", stock=5,
            price=D(300_000), cost_price=D(150_000), attributes={"Varian": "Hitam", "Ukuran": "41", "Sol": "Karet"})
        ProductVariant.objects.create(product=self.runner, name="Hitam / 42", sku="RUN-42", stock=3,
            price=D(320_000), attributes={"Varian": "Hitam", "Ukuran": "42"})
        ProductVariant.objects.create(product=self.runner, name="Hitam / 43", sku="RUN-43", is_active=False,
            price=D(320_000), attributes={"Varian": "Hitam", "Ukuran": "43"})

    def test_the_new_page_is_filled_without_sku_barcode_or_stock(self):
        page = self.client.get(f"/books/setup/products/new/?salin={self.runner.pk}")
        self.assertEqual(page.status_code, 200)
        form, rows = page.context["form"], page.context["variants"].forms
        self.assertEqual(form["name"].value(), "Runner Hitam (salinan)")
        self.assertEqual(form["brand"].value(), "Ruuma")
        self.assertEqual(str(form["category"].value()), str(self.category.pk))
        self.assertFalse(form["sku"].value())
        self.assertFalse(form["barcode"].value())
        self.assertIn("Bahan: Mesh", form["attributes_text"].value())
        self.assertEqual([(r["variant_name"].value(), r["size"].value(), r["sku"].value()) for r in rows],
            [("Hitam", "41", None), ("Hitam", "42", None)])                   # switched-off size left out
        self.assertEqual(rows[1]["cost_price"].value(), 150000)              # followed the product's cost
        self.assertContains(page, "Disalin dari")

    def test_saving_the_copy_makes_a_new_product_with_its_own_skus(self):
        page = self.client.get(f"/books/setup/products/new/?salin={self.runner.pk}")
        self.assertContains(self.client.get(f"/books/setup/products/{self.runner.pk}/"), "Salin produk")
        data = self.post_data(page)
        data.update({"name": "Runner Putih", "sku": "RUNP"})
        for i, row in enumerate(page.context["variants"].forms):
            data[f"variants-{i}-variant_name"] = "Putih"
            data[f"variants-{i}-sku"] = f"RUNP-{row['size'].value()}"
        response = self.client.post("/books/setup/products/new/", data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", {}) and [
            response.context["form"].errors, response.context["variants"].errors])
        copy = Product.objects.get(store=self.store, name="Runner Putih")
        self.assertEqual((copy.brand, copy.category_id, copy.cost_price), ("Ruuma", self.category.pk, D(150_000)))
        sizes = {v.sku: (v.price, v.stock, (v.attributes or {}).get("Sol")) for v in copy.variants.all()}
        self.assertEqual(sizes, {"RUNP-41": (D(300_000), 0, "Karet"), "RUNP-42": (D(320_000), 0, None)})
        self.assertEqual(ProductVariant.objects.get(sku="RUN-41").stock, 5)     # the original is untouched

    def test_a_save_of_the_product_page_records_what_changed(self):
        url = f"/books/setup/products/{self.runner.pk}/"
        data = self.post_data(self.client.get(url))
        data["name"] = "Runner Hitam Pro"
        row = next(k for k, v in data.items() if v == "RUN-42" and k.endswith("-sku"))
        data[row.replace("-sku", "-price")] = "335000"
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", {}) and [
            response.context["form"].errors, response.context["variants"].errors])
        from apps.shops.models import AuditLog
        entry = AuditLog.objects.get(object_type="Product", object_id=str(self.runner.pk), action="products.updated")
        self.assertIn("Nama: Runner Hitam → Runner Hitam Pro", entry.details["changes"])
        self.assertIn("Varian RUN-42: Hitam / 42 · harga 320.000 · pokok 150.000 → Hitam / 42 · harga 335.000",
            entry.details["changes"])
        self.assertNotIn("RUN-41", entry.details["changes"])
        self.assertContains(self.client.get(url), "Runner Hitam → Runner Hitam Pro")

    def post_data(self, page):
        """The page's own fields as the browser would post them."""
        form, formset = page.context["form"], page.context["variants"]
        rows = formset.forms
        data = {}
        for name in form.fields:
            value = form[name].value()
            if value is None or value is False or name in ("photos", "digital_file"):
                continue
            data[name] = "on" if value is True else value
        data.update({"variants-TOTAL_FORMS": str(len(rows)), "variants-INITIAL_FORMS": str(formset.initial_form_count()),
            "variants-MIN_NUM_FORMS": "0", "variants-MAX_NUM_FORMS": "1000"})
        for i, row in enumerate(rows):
            for name in row.fields:
                value = row[name].value()
                if value is None or value is False:
                    continue
                data[f"variants-{i}-{name}"] = "on" if value is True else (
                    json.dumps(value or {}) if isinstance(value, dict) or name == "attributes" and not value
                    else value)
        return data


class ProductDeleteTests(TestCase):
    def setUp(self):
        from apps.catalog.models import InventoryLevel, Warehouse
        self.owner = User.objects.create_user("del-owner")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma-del")
        self.client = Client()
        self.client.force_login(self.owner)
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        self.typo = Product.objects.create(store=self.store, name="Kaos Salah", slug="kaos-salah", sku="KAOS-01",
            price=D(80_000))
        ProductVariant.objects.create(product=self.typo, name="S", sku="KAOS-01-S", price=D(80_000))
        InventoryLevel.objects.create(warehouse=gudang, product=self.typo, on_hand=0)
        self.sold = Product.objects.create(store=self.store, name="Kaos Laku", slug="kaos-laku", sku="LAKU",
            price=D(80_000))
        from apps.orders.models import Order, OrderItem
        order = Order.objects.create(store=self.store, customer_name="B", phone="1", shipping_address="-",
            subtotal=D(80_000), total=D(80_000), status="completed", idempotency_key="del-1")
        OrderItem.objects.create(order=order, product=self.sold, name="Kaos", sku="LAKU", unit_price=D(80_000),
            quantity=1, line_total=D(80_000))

    def test_a_product_without_history_is_deleted_and_frees_its_sku(self):
        page = self.client.get(f"/books/setup/products/{self.typo.pk}/")
        self.assertEqual(page.context["delete_blockers"], [])
        self.assertContains(page, 'id="pf-delete-form"')
        response = self.client.post(f"/books/products/{self.typo.pk}/hapus/", follow=True)
        self.assertContains(response, "dihapus")
        self.assertFalse(Product.objects.filter(pk=self.typo.pk).exists())
        self.assertFalse(ProductVariant.objects.filter(sku="KAOS-01-S").exists())
        from apps.shops.models import AuditLog
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="products.deleted").exists())

    def test_a_product_with_history_or_stock_is_refused(self):
        page = self.client.get(f"/books/setup/products/{self.sold.pk}/")
        self.assertEqual(page.context["delete_blockers"], ["penjualan"])
        self.assertNotContains(page, 'id="pf-delete-form"')
        response = self.client.post(f"/books/products/{self.sold.pk}/hapus/", follow=True)
        self.assertContains(response, "tidak bisa dihapus")
        self.assertTrue(Product.objects.filter(pk=self.sold.pk).exists())
        ProductVariant.objects.filter(sku="KAOS-01-S").update(stock=3)
        from apps.catalog.product_delete import blockers
        self.assertIn("stok yang masih ada", blockers(self.typo))
