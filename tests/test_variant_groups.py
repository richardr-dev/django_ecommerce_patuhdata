"""Varian with sizes: one varian (a colour) has one photo, its own fields and many sizes; each size is a SKU.

Worked example: Sepatu Lari (SPT) with Hitam 39-42 (photo, Bahan: Mesh) and Putih 40-41. Six SKUs
SPT-HITAM-39 ... SPT-PUTIH-41, every one at stock 0, named "Hitam / 39" and carrying
{"Varian": "Hitam", "Bahan": "Mesh", "Ukuran": "39"}."""
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image
from test_sales_docs import Base

from apps.catalog import variant_groups as vg
from apps.catalog.models import InventoryLevel, Product, ProductVariant, VariantGroup


def photo(name="hitam.png", fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", (30, 30), "black").save(buffer, fmt)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class VariantGroupTests(Base):
    def setUp(self):
        super().setUp()
        self.shoe = Product.objects.create(store=self.store, sku="SPT", name="Sepatu Lari", slug="sepatu-lari",
            price=500_000, cost_price=300_000)

    def hitam(self):
        return vg.create_group(self.shoe, name="Hitam", sizes=vg.parse_sizes("39, 40,41 ,42"), photo=photo(),
            fields=vg.parse_fields("Bahan: Mesh"))

    def test_a_varian_makes_one_sku_per_size_at_stock_zero(self):
        group = self.hitam()
        vg.create_group(self.shoe, name="Putih", sizes=["40", "41"])
        sizes = list(group.sizes.order_by("id"))
        self.assertEqual([v.sku for v in sizes], ["SPT-HITAM-39", "SPT-HITAM-40", "SPT-HITAM-41", "SPT-HITAM-42"])
        self.assertEqual(sizes[0].name, "Hitam / 39")
        self.assertEqual(sizes[0].attributes, {"Varian": "Hitam", "Bahan": "Mesh", "Ukuran": "39"})
        self.assertEqual({v.stock for v in sizes}, {0})
        self.assertTrue(group.image_url)
        self.assertEqual(sizes[0].image_url, group.image_url)
        self.assertEqual(self.shoe.variants.count(), 6)

    def test_rules(self):
        self.hitam()
        with self.assertRaises(vg.VariantGroupError):
            vg.create_group(self.shoe, name="hitam", sizes=["43"])            # same name
        with self.assertRaises(vg.VariantGroupError):
            vg.parse_fields("tanpa titik dua")
        with self.assertRaises(vg.VariantGroupError):
            vg.parse_fields("Ukuran: 40")                                   # filled automatically
        with self.assertRaises(vg.VariantGroupError):
            vg.create_group(self.shoe, name="Merah", sizes=[], photo=None)
        bad = SimpleUploadedFile("x.png", b"not an image", content_type="image/png")
        with self.assertRaises(vg.VariantGroupError):
            vg.create_group(self.shoe, name="Merah", sizes=["40"], photo=bad)
        self.assertFalse(VariantGroup.objects.filter(name="Merah").exists())

    def test_a_product_holding_stock_without_variants_is_refused(self):
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=5)
        with self.assertRaises(vg.VariantGroupError):
            vg.create_group(self.kabel, name="Hitam", sizes=["1m"])

    def test_rename_add_sizes_and_photo(self):
        group = self.hitam()
        vg.update_group(group, name="Hitam Pekat", fields={"Bahan": "Kanvas"}, add_sizes=["43"], remove_photo=True)
        group.refresh_from_db()
        names = sorted(group.sizes.values_list("name", flat=True))
        self.assertIn("Hitam Pekat / 43", names)
        self.assertIn("Hitam Pekat / 39", names)
        self.assertEqual(group.sizes.get(name="Hitam Pekat / 39").attributes["Bahan"], "Kanvas")
        self.assertEqual(group.sizes.get(name="Hitam Pekat / 39").sku, "SPT-HITAM-39")   # SKUs never change
        self.assertFalse(group.image)

    def test_delete_refused_while_stock_then_removed(self):
        group = self.hitam()
        ProductVariant.objects.filter(sku="SPT-HITAM-40").update(stock=2)
        with self.assertRaises(vg.VariantGroupError):
            vg.delete_group(group)
        ProductVariant.objects.filter(sku="SPT-HITAM-40").update(stock=0)
        self.assertEqual(vg.delete_group(group), 0)
        self.assertFalse(VariantGroup.objects.filter(pk=group.pk).exists())
        self.assertEqual(self.shoe.variants.count(), 0)

    def test_the_product_page_adds_and_shows_a_varian(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-variant-group", args=[self.shoe.pk])
        reply = self.client.post(url, {"action": "add", "name": "Navy", "sku": "SPT-NAVY", "sizes": "S, M, L",
            "new_size": ["S", "M", "L"], "new_size_sku": ["NV-S", "NV-M", "NV-L"], "fields": "Warna: Biru dongker", "price": "550.000", "photo": photo()})
        self.assertRedirects(reply, reverse("merchant-entity-edit", args=["products", self.shoe.pk]) + "#variants",
            fetch_redirect_response=False)
        group = VariantGroup.objects.get(product=self.shoe, name="Navy")
        self.assertEqual(sorted(v.price for v in group.sizes.all()), [550_000] * 3)
        page = self.client.get(reverse("merchant-entity-edit", args=["products", self.shoe.pk]))
        for text in ("3</span>Varian</h2>", "Navy", "Warna: <b>Biru dongker</b>", f'id="vg-edit-{group.pk}"',
                "Tambah varian"):
            self.assertContains(page, text)
        self.client.post(url, {"action": "edit", "group": group.pk, "name": "Navy", "sku": "SPT-NAVY", "sizes": "XL",
            "new_size": ["XL"], "new_size_sku": ["NV-XL"], "fields": "Warna: Biru dongker"})
        self.assertEqual(sorted(group.sizes.values_list("sku", flat=True)), ["NV-L", "NV-M", "NV-S", "NV-XL"])
        self.assertEqual(group.sizes.count(), 4)
        self.client.post(url, {"action": "delete", "group": group.pk})
        self.assertFalse(VariantGroup.objects.filter(pk=group.pk).exists())

    def test_another_companys_product_is_not_reachable(self):
        from django.contrib.auth.models import User

        from apps.shops.models import Store
        other = Store.objects.create(owner=User.objects.create_user("vg-other"), name="Lain", slug="lain-vg")
        theirs = Product.objects.create(store=other, sku="X", name="X", slug="x", price=1)
        self.client.force_login(self.owner)
        reply = self.client.post(reverse("merchant-variant-group", args=[theirs.pk]),
            {"action": "add", "name": "A", "sizes": "1"})
        self.assertEqual(reply.status_code, 404)


class AssignFromTheTableTests(Base):
    def test_an_existing_size_is_put_in_a_varian_from_the_sku_table(self):
        from test_product_variants import PRODUCT, variant_rows
        product = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=100000)
        loose = ProductVariant.objects.create(product=product, name="M", sku="KAOS-M", stock=0)
        group = vg.create_group(product, name="Merah", sizes=["S"])
        self.client.force_login(self.owner)
        self.client.get(f"/books/setup/products/{product.pk}/")
        rows = [{"id": v.id, "sku": v.sku, "stock": 0, "is_active": "on",
                 "variant_name": "Merah" if v.pk == loose.pk else (v.group.name if v.group_id else ""),
                 "size": "M" if v.pk == loose.pk else v.size}
                for v in product.variants.order_by("group__position", "group_id", "id")]
        reply = self.client.post(f"/books/setup/products/{product.pk}/", {**PRODUCT, **variant_rows(rows,
            initial=len(rows))})
        self.assertEqual(reply.status_code, 302)
        loose.refresh_from_db()
        self.assertEqual(loose.group, group)


class ZenkoTests(Base):
    """Zenko X (SKU M3601): Black with its own SKU M3601-BLK, notes and sizes 41-42; White with the suggested SKU."""

    def setUp(self):
        super().setUp()
        self.zenko = Product.objects.create(store=self.store, sku="M3601", name="Zenko X", slug="zenko-x",
            price=650_000, cost_price=400_000)

    def test_a_varian_has_no_sku_only_its_sizes_do(self):
        # Retail rule (2026-12-07): SKU induk (the product) + one SKU per size; the colour has none of its own.
        black = vg.create_group(self.zenko, name="Black", sku="m3601-blk", sizes=["41", "42"],
            fields={"Warna": "Hitam"}, notes="Ukuran kecil, naik satu nomor")
        white = vg.create_group(self.zenko, name="White", sizes=["41"])
        self.assertEqual((black.sku, white.sku), ("", ""))                     # a typed varian SKU is ignored
        self.assertEqual(sorted(black.sizes.values_list("sku", flat=True)), ["M3601-BLACK-41", "M3601-BLACK-42"])
        self.assertEqual(white.sizes.get().sku, "M3601-WHITE-41")
        self.assertEqual(black.notes, "Ukuran kecil, naik satu nomor")
        made = vg.create_group(self.zenko, name="Merah", sizes=["40"], size_skus={"40": "m3601-mrh-40"})
        self.assertEqual(made.sizes.get().sku, "M3601-MRH-40")

    def test_edit_changes_a_size_sku_and_new_sizes_take_the_typed_sku(self):
        black = vg.create_group(self.zenko, name="Black", sizes=["41"])
        size = black.sizes.get()
        vg.update_group(black, notes="Baru", size_skus={size.pk: "m3601-bk-41"}, add_sizes=["43"],
            new_size_skus={"43": "M3601-BK-43"})
        size.refresh_from_db()
        self.assertEqual(size.sku, "M3601-BK-41")
        self.assertTrue(black.sizes.filter(sku="M3601-BK-43").exists())
        ProductVariant.objects.create(product=self.kabel, name="x", sku="TAKEN")
        with self.assertRaises(vg.VariantGroupError):
            vg.update_group(black, size_skus={size.pk: "TAKEN"})

    def test_the_page_edits_size_skus_and_a_new_product_opens_the_varian_dialog(self):
        self.client.force_login(self.owner)
        black = vg.create_group(self.zenko, name="Black", sizes=["41"])
        size = black.sizes.get()
        url = reverse("merchant-variant-group", args=[self.zenko.pk])
        self.client.post(url, {"action": "edit", "group": black.pk, "name": "Black", "sku": "M3601-BLACK",
            f"size_sku_{size.pk}": "M3601-BLACK-41A", "notes": "Catatan", "fields": "Warna: Hitam"})
        size.refresh_from_db()
        self.assertEqual(size.sku, "M3601-BLACK-41A")
        page = self.client.get(reverse("merchant-entity-edit", args=["products", self.zenko.pk]))
        for text in ("M3601-BLACK-41A", "Catatan", f'name="size_sku_{size.pk}"', f'name="size_price_{size.pk}"',
                "3</span>Varian</h2>", "SKU induk"):
            self.assertContains(page, text)
        self.assertNotContains(page, "SKU varian</span>")             # no SKU box for the colour
        new = self.client.get("/books/setup/products/new/")
        self.assertContains(new, "data-vn-add")                    # varian are typed on the new product itself
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko Y", "slug": "zenko-y", "sku": "M3602",
            "price": "650000", "preorder_days": 1, "vg_name_0": "Black", "vg_sizes_0": "39-50",
            "vg_size_0": [str(n) for n in range(39, 51)], "vg_size_sku_0": [f"B{n}" for n in range(39, 51)],
            "vg_name_1": "White", "vg_sizes_1": "40, 41", "vg_photo_1": photo(),
            "vg_size_1": ["40", "41"], "vg_size_sku_1": ["W40", "W41"]})
        self.assertEqual(reply.status_code, 302)
        made = Product.objects.get(sku="M3602")
        self.assertEqual(sorted(made.variant_groups.values_list("name", "sku")), [("Black", ""), ("White", "")])
        self.assertEqual(sorted(made.variants.filter(group__name="White").values_list("sku", flat=True)),
            ["W40", "W41"])
        self.assertEqual(made.variants.filter(group__name="Black").count(), 12)
        self.assertTrue(made.variant_groups.get(name="White").image)
        self.assertFalse(made.inventory_levels.filter(on_hand__gt=0).exists())

    def test_a_wrong_varian_row_saves_nothing_and_keeps_what_was_typed(self):
        self.client.force_login(self.owner)
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko Z", "slug": "zenko-z", "sku": "M3603",
            "price": "650000", "preorder_days": 1, "vg_name_0": "Black", "vg_sizes_0": ""})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "Varian Black")
        self.assertContains(reply, 'value="Black"')
        self.assertFalse(Product.objects.filter(sku="M3603").exists())


class VariantTableTests(Base):
    """The table: one row per SKU with Varian, Ukuran, SKU, price, stock and the person's own attribute columns."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def post(self, rows, **product):
        from test_product_variants import PRODUCT, variant_rows
        return self.client.post("/books/setup/products/new/", {**PRODUCT, "name": "Zenko X", "slug": "zenko-x",
            "sku": "M3601", **product, **variant_rows(rows)})

    def test_rows_make_varian_sizes_and_custom_attributes(self):
        reply = self.post([
            {"variant_name": "Black", "size": "41", "sku": "M3601-BLACK-41", "stock": 0, "is_active": "on",
             "attributes": '{"Bahan": "Mesh"}'},
            {"variant_name": "black", "size": "42", "sku": "M3601-BLACK-42", "stock": 0, "is_active": "on"},
            {"variant_name": "White", "size": "41", "sku": "M3601-WHITE-41", "stock": 0, "is_active": "on"}])
        self.assertEqual(reply.status_code, 302)
        zenko = Product.objects.get(sku="M3601")
        self.assertEqual(sorted(zenko.variant_groups.values_list("name", "sku")), [("Black", ""), ("White", "")])
        first = zenko.variants.get(sku="M3601-BLACK-41")
        self.assertEqual((first.name, first.attributes, first.group.name),
            ("Black / 41", {"Varian": "Black", "Bahan": "Mesh", "Ukuran": "41"}, "Black"))
        self.assertEqual(zenko.variants.get(sku="M3601-BLACK-42").group, first.group)   # "black" = Black
        page = self.client.get(f"/books/setup/products/{zenko.pk}/")
        self.assertNotContains(page, 'name="color"')                             # product-level Warna is gone
        self.assertNotContains(page, 'name="size" ')

    def test_the_same_varian_and_size_twice_is_refused(self):
        reply = self.post([
            {"variant_name": "Black", "size": "41", "sku": "A-1", "stock": 0, "is_active": "on"},
            {"variant_name": "Black", "size": "41", "sku": "A-2", "stock": 0, "is_active": "on"}])
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "Varian dan ukuran ini sudah ada")
        self.assertFalse(Product.objects.filter(sku="M3601").exists())

    def test_the_invoice_picker_carries_each_photo(self):
        from apps.tax.invoice_form_views import _catalog
        shoe = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu-p", price=1)
        group = vg.create_group(shoe, name="Hitam", sizes=["41"], photo=photo())
        entries = {e["sku"]: e for e in _catalog(self.store)}
        self.assertEqual(entries["SPT-HITAM-41"]["img"], group.image.url)
        self.assertIn("img", entries["KBL"])
        page = self.client.get(reverse("merchant-invoice-new"))
        self.assertContains(page, 'aria-controls="pp-menu"')


class MinusTests(Base):
    def test_a_size_sold_short_shows_minus_and_starter_reaches_the_switch(self):
        from apps.billing import modules
        from apps.tax.sales import create_sales_invoice
        shoe = Product.objects.create(store=self.store, sku="ZX", name="Zenko", slug="zenko-m", price=100_000,
            cost_price=60_000)
        group = vg.create_group(shoe, name="Black", sizes=["41"])
        size = group.sizes.get()
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        create_sales_invoice(self.store, lines=[{"variant": size, "qty": 2, "unit_price": 100_000}],
            buyer_name="Budi", on_credit=True, actor=self.owner)
        size.refresh_from_db()
        self.assertEqual((size.stock, size.stock_shown), (0, -2))
        self.client.force_login(self.owner)
        # The product page edits the size; the minus is read on the product list (its size rows) and Stok gudang.
        page = self.client.get("/books/setup/products/?q=" + shoe.sku)
        self.assertContains(page, '<b class="stock-minus">-2</b>')
        self.assertTrue(modules.path_open(reverse("merchant-stock-minus")))

    def test_a_newly_installed_company_allows_minus(self):
        from apps.shops.provisioning import install
        made = install(store_name="Toko Baru Minus", slug="toko-baru-minus", owner_email="minus@example.com",
            owner_name="Pemilik")
        self.assertTrue(made["store"].allow_negative_stock)


class AttributeColumnTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_new_product_rows_with_attribute_columns_and_photo(self):
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko X", "slug": "zenko-x2", "sku": "M3601",
            "price": "650000", "preorder_days": 1, "vg_attr_keys": '["Bahan", "Motif"]',
            "vg_name_0": "Black", "vg_sku_0": "M3601-BLACK", "vg_sizes_0": "39-41", "vg_attr_0_0": "Mesh", "vg_attr_0_1": "",
            "vg_photo_0": photo(), "vg_size_0": ["39", "40", "41"],
            "vg_size_sku_0": ["M3601-BLACK-39", "M3601-BLACK-40", "M3601-BLACK-41"],
            "vg_name_3": "White", "vg_sku_3": "M3601-WHITE", "vg_sizes_3": "40", "vg_attr_3_0": "Kanvas",
            "vg_size_3": ["40"], "vg_size_sku_3": ["M3601-WHITE-40"],
            "vg_attr_3_1": "Polos"})
        self.assertEqual(reply.status_code, 302)
        zenko = Product.objects.get(sku="M3601")
        black, white = zenko.variant_groups.get(name="Black"), zenko.variant_groups.get(name="White")
        self.assertEqual((black.attributes, white.attributes), ({"Bahan": "Mesh"}, {"Bahan": "Kanvas", "Motif": "Polos"}))
        self.assertTrue(black.image)
        self.assertEqual(black.sizes.get(sku="M3601-BLACK-39").attributes,
            {"Varian": "Black", "Bahan": "Mesh", "Ukuran": "39"})

    def test_a_failed_save_keeps_the_columns_and_values(self):
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko X", "slug": "zenko-x3", "sku": "M3609",
            "price": "650000", "preorder_days": 1, "vg_attr_keys": '["Bahan"]', "vg_name_0": "Black",
            "vg_sizes_0": "", "vg_attr_0_0": "Mesh"})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "&quot;Bahan&quot;")
        self.assertContains(reply, 'value="Mesh"')

    def test_dialog_attribute_rows_and_removing_the_photo(self):
        shoe = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu-a", price=1)
        group = vg.create_group(shoe, name="Black", sizes=["41"], photo=photo(), fields={"Bahan": "Mesh"})
        url = reverse("merchant-variant-group", args=[shoe.pk])
        self.client.post(url, {"action": "edit", "group": group.pk, "name": "Black", "sku": group.sku,
            "attr_key": ["Bahan", "Sol", ""], "attr_val": ["Kanvas", "Karet", "x"], "remove_photo": "1"})
        group.refresh_from_db()
        self.assertEqual(group.attributes, {"Bahan": "Kanvas", "Sol": "Karet"})
        self.assertFalse(group.image)
        reply = self.client.post(url, {"action": "edit", "group": group.pk, "name": "Black", "sku": group.sku,
            "attr_key": ["Ukuran"], "attr_val": ["40"]}, follow=True)
        self.assertContains(reply, "sudah diisi otomatis")
        page = self.client.get(reverse("merchant-entity-edit", args=["products", shoe.pk]))
        self.assertContains(page, "data-photo-tile")
        self.assertContains(page, 'name="attr_key" value="Bahan"')


class TypedSkuAndStockTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.zenko = Product.objects.create(store=self.store, sku="M3601", name="Zenko X", slug="zenko-t",
            price=650_000, cost_price=400_000)

    def test_each_size_sku_must_be_typed_and_free_the_varian_needs_none(self):
        url = reverse("merchant-variant-group", args=[self.zenko.pk])
        reply = self.client.post(url, {"action": "add", "name": "Black", "new_size": "41", "new_size_sku": ""},
            follow=True)
        self.assertContains(reply, "Isi SKU untuk ukuran 41")
        reply = self.client.post(url, {"action": "add", "name": "Black", "new_size": "41", "new_size_sku": "KBL"},
            follow=True)
        self.assertContains(reply, "sudah dipakai produk Kabel")                   # KBL is the Kabel product
        self.assertFalse(self.zenko.variant_groups.exists())
        reply = self.client.post(url, {"action": "add", "name": "Black", "new_size": "41",
            "new_size_sku": "M3601-BLK-41"}, follow=True)
        self.assertEqual(self.zenko.variants.get().sku, "M3601-BLK-41")
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko Q", "slug": "zenko-q", "sku": "M3700",
            "price": "1", "preorder_days": 1, "vg_name_0": "Black", "vg_sizes_0": "41", "vg_size_0": "41",
            "vg_size_sku_0": ""})
        self.assertContains(reply, "Isi SKU untuk ukuran 41")

    def test_stock_per_varian_saves_each_changed_size(self):
        from apps.orders.variant_stock import at
        black = vg.create_group(self.zenko, name="Black", sku="M3601-BLK", sizes=["40", "41", "42"])
        sizes = {v.size: v for v in black.sizes.all()}
        page = self.client.get(reverse("merchant-stock"))
        self.assertContains(page, "Hitung ukuran")
        self.assertContains(page, f'&quot;id&quot;: {sizes["41"].pk}')
        reply = self.client.post(reverse("merchant-stock"), {"action": "varian_stock", "group": black.pk,
            f"qty_{sizes['40'].pk}": "0", f"qty_{sizes['41'].pk}": "5", f"qty_{sizes['42'].pk}": "3",
            "reason_code": "opening"}, follow=True)
        self.assertContains(reply, "Black diperbarui")
        for size, units in (("40", 0), ("41", 5), ("42", 3)):
            variant = ProductVariant.objects.get(pk=sizes[size].pk)
            self.assertEqual((variant.stock, at(variant, variant.product.store.warehouses.first())), (units, units))
        reply = self.client.post(reverse("merchant-stock"), {"action": "varian_stock", "group": black.pk,
            f"qty_{sizes['41'].pk}": "-1"}, follow=True)
        self.assertContains(reply, "tidak boleh negatif")

    def test_the_picker_names_the_varian_and_size(self):
        from apps.tax.invoice_form_views import _catalog
        vg.create_group(self.zenko, name="Black", sizes=["41"], size_skus={"41": "M3601-BLK-41"})
        entry = next(e for e in _catalog(self.store) if e["sku"] == "M3601-BLK-41")
        self.assertEqual((entry["base_name"], entry["var"]), ("Zenko X", "Black · 41"))


class NoSeoTests(Base):
    def test_slug_is_made_and_seo_text_is_kept(self):
        self.client.force_login(self.owner)
        page = self.client.get("/books/setup/products/new/")
        self.assertNotContains(page, "SEO")
        self.client.post("/books/setup/products/new/", {"name": "Zenko X", "sku": "Z1", "price": "1", "preorder_days": 1})
        self.client.post("/books/setup/products/new/", {"name": "Zenko X", "sku": "Z2", "price": "1", "preorder_days": 1})
        self.assertEqual((Product.objects.get(sku="Z1").slug, Product.objects.get(sku="Z2").slug),
            ("zenko-x", "zenko-x-2"))
        kabel = self.kabel
        Product.objects.filter(pk=kabel.pk).update(seo_description="Kabel tembaga murni", slug="kabel-lama")
        reply = self.client.post(f"/books/setup/products/{kabel.pk}/", {"name": "Kabel", "sku": "KBL", "price": "100000",
            "preorder_days": 1})
        self.assertEqual(reply.status_code, 302)
        kabel.refresh_from_db()
        self.assertEqual((kabel.slug, kabel.seo_description), ("kabel-lama", "Kabel tembaga murni"))


class InvoicePhotoTests(Base):
    def test_foto_column_and_the_minus_flag(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-invoice-new"))
        self.assertContains(page, 'data-colbox="foto"')
        self.assertFalse(page.context["allow_minus"])
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.assertTrue(self.client.get(reverse("merchant-invoice-new")).context["allow_minus"])
        shoe = Product.objects.create(store=self.store, sku="ZP", name="Zenko", slug="zenko-p", price=10, cost_price=5)
        group = vg.create_group(shoe, name="Black", sku="ZP-BLK", sizes=["41"], photo=photo())
        from apps.tax.sales import create_sales_invoice
        invoice = create_sales_invoice(self.store, lines=[{"variant": group.sizes.get(), "qty": 1, "unit_price": 10}],
            buyer_name="Budi", on_credit=True, actor=self.owner)
        item = invoice.items.get()
        self.assertEqual(item.photo_url, group.image.url)
        detail = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertContains(detail, "data-items-foto")
        self.assertContains(detail, group.image.url)
