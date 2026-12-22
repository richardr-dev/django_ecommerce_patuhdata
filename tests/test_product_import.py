"""Impor produk: SKU or product name as the main key, blank cells keep what the product has, and a preview
that writes nothing."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.orders.setup_views import import_products, parse_import_rows, plan_import
from apps.shops.models import Store

D = Decimal


def csv_file(text):
    return SimpleUploadedFile("p.csv", text.encode())


class ProductImportKeyTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pi-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-pi")
        self.main = Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")
        self.kemeja = Product.objects.create(store=self.store, name="Kemeja Putih", slug="kemeja", sku="KMJ-1",
            price=99000, cost_price=D(60000), description="Katun")
        InventoryLevel.objects.create(warehouse=self.main, product=self.kemeja, on_hand=10)
        self.tanpa_sku = Product.objects.create(store=self.store, name="Celana Hitam", slug="celana", sku="",
            price=149000)
        self.client = Client()
        self.client.force_login(self.owner)

    def stock(self, product):
        return InventoryLevel.objects.get(product=product, warehouse=self.main).on_hand

    def test_sku_key_updates_only_the_cells_that_are_filled(self):
        rows = [{"sku": "KMJ-1", "price": "105000"}, {"sku": "BRU-1", "name": "Baru", "price": "5000"}]
        created, updated = import_products(self.store, parse_import_rows(rows), key="sku")
        self.assertEqual((created, updated), (1, 1))
        self.kemeja.refresh_from_db()
        self.assertEqual((self.kemeja.name, self.kemeja.price, self.kemeja.cost_price, self.kemeja.description),
            ("Kemeja Putih", D(105000), D(60000), "Katun"))
        self.assertEqual(self.stock(self.kemeja), 10)          # blank stock keeps the shelf
        self.assertEqual(self.stock(Product.objects.get(sku="BRU-1")), 0)

    def test_name_key_gives_a_product_made_by_hand_its_sku(self):
        rows = [{"name": "celana hitam", "sku": "CLN-2", "stock": "4"}]
        self.assertEqual(import_products(self.store, parse_import_rows(rows, key="name"), key="name"), (0, 1))
        self.tanpa_sku.refresh_from_db()
        self.assertEqual((self.tanpa_sku.sku, self.tanpa_sku.price), ("CLN-2", D(149000)))
        self.assertEqual(self.stock(self.tanpa_sku), 4)
        self.assertEqual(Product.objects.filter(store=self.store).count(), 2)

    def test_name_key_refuses_a_sku_that_belongs_to_another_product_and_writes_nothing(self):
        rows = [{"name": "Celana Hitam", "sku": "KMJ-1"}]
        plan = plan_import(self.store, parse_import_rows(rows, key="name"), key="name")
        self.assertEqual(plan[0].action, "error")
        with self.assertRaisesRegex(ValueError, "Baris 2: SKU KMJ-1 sudah dipakai produk Kemeja Putih"):
            import_products(self.store, parse_import_rows(rows, key="name"), key="name")
        self.tanpa_sku.refresh_from_db()
        self.assertEqual(self.tanpa_sku.sku, "")

    def test_a_new_product_needs_name_sku_and_price(self):
        with self.assertRaisesRegex(ValueError, "produk baru perlu name, sku, dan price"):
            import_products(self.store, parse_import_rows([{"sku": "X-9", "name": "Tanpa harga"}]))
        with self.assertRaisesRegex(ValueError, "Baris 2: kolom sku kosong"):
            parse_import_rows([{"name": "Tanpa SKU", "price": "1"}], key="sku")

    def test_two_products_with_the_same_name_ask_for_the_sku_key(self):
        Product.objects.create(store=self.store, name="Kemeja Putih", slug="kemeja-2", sku="KMJ-2", price=1)
        plan = plan_import(self.store, parse_import_rows([{"name": "Kemeja Putih", "price": "5"}], key="name"),
            key="name")
        self.assertIn("pakai kunci SKU", plan[0].error)

    def test_a_row_with_a_size_sku_updates_that_size(self):
        product = Product.objects.create(store=self.store, name="Kaos", slug="kaos", sku="KAOS", price=50000)
        size = ProductVariant.objects.create(product=product, name="L", sku="KAOS-L", price=50000)
        import_products(self.store, parse_import_rows([{"sku": "KAOS-L", "price": "55000"}]))
        size.refresh_from_db()
        self.assertEqual(size.price, D(55000))
        self.assertEqual(Product.objects.filter(store=self.store).count(), 3)   # no product made for KAOS-L

    def test_the_page_previews_without_writing_then_imports_with_indonesian_headers(self):
        text = "kode barang;nama;harga jual;stok;harga pokok\nKMJ-1;;110000;12;\nSPT-9;Sepatu;250000;;150000\n"
        url = reverse("merchant-product-import")
        page = self.client.post(url, {"file": csv_file(text), "key": ["name", "sku"], "action": "preview"})
        self.assertEqual((page.context["summary"]["create"], page.context["summary"]["update"]), (1, 1))
        self.assertContains(page, "harga, stok")
        self.assertFalse(Product.objects.filter(sku="SPT-9").exists())
        self.client.post(url, {"file": csv_file(text), "key": ["name", "sku"], "action": "import"})
        self.kemeja.refresh_from_db()
        self.assertEqual((self.kemeja.price, self.stock(self.kemeja)), (D(110000), 12))
        self.assertEqual(Product.objects.get(sku="SPT-9").cost_price, D(150000))

    def test_the_switch_off_matches_by_name(self):
        url = reverse("merchant-product-import")
        page = self.client.post(url, {"file": csv_file("name,sku\nCelana Hitam,CLN-2\n"), "key": "name",
            "action": "preview"})
        self.assertEqual(page.context["plans"][0].action, "update")
        self.assertContains(page, "Nama produk")
        page = self.client.post(url, {"file": csv_file("name,price\nCelana Hitam,1\n"), "key": "sku",
            "action": "preview"})
        self.assertContains(page, "Kolom sku tidak ditemukan")


class ProductAttributeTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pa-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-pa")
        Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_dimensions_and_attributes_come_in_with_indonesian_headers(self):
        text = ("kode barang;nama;harga jual;panjang;lebar;tinggi;berat;merek;warna;ukuran;bahan;barcode;"
                "Atribut: Garansi\nM41;Sepatu 41;1198000;32;20;12;900;Patuh;Hitam;41;Kulit;899123;6 bulan\n")
        self.client.post(reverse("merchant-product-import"), {"file": csv_file(text),
            "key": "sku", "action": "import"})
        shoe = Product.objects.get(sku="M41")
        self.assertEqual((shoe.length_cm, shoe.width_cm, shoe.height_cm, shoe.weight_grams), (32, 20, 12, 900))
        self.assertEqual((shoe.brand, shoe.color, shoe.size, shoe.material, shoe.barcode),
            ("Patuh", "Hitam", "41", "Kulit", "899123"))
        self.assertEqual(shoe.attributes, {"Garansi": "6 bulan"})
        self.assertEqual((shoe.dimensions, shoe.volume_weight_grams, shoe.shipping_weight_grams),
            ("32 × 20 × 12 cm", 1280, 1280))

    def test_one_dimensi_column_and_blank_cells_keep_what_is_saved(self):
        import_products(self.store, parse_import_rows([{"sku": "B1", "name": "Botol", "price": "5000",
            "dimensions": "10 x 8 x 25 cm", "brand": "Aqua", "attributes": {"Isi": "600 ml"}}]))
        import_products(self.store, parse_import_rows([{"sku": "B1", "price": "5500"}]))
        bottle = Product.objects.get(sku="B1")
        self.assertEqual((bottle.length_cm, bottle.width_cm, bottle.height_cm, bottle.brand, bottle.attributes,
            bottle.price), (10, 8, 25, "Aqua", {"Isi": "600 ml"}, D(5500)))
        with self.assertRaisesRegex(ValueError, "dimensi"):
            parse_import_rows([{"sku": "B2", "name": "X", "price": "1", "dimensions": "10 x 8"}])

    def test_the_product_form_saves_attributes_written_one_per_line(self):
        from apps.orders.forms import ProductForm, parse_attributes
        self.assertEqual(parse_attributes("Garansi: 1 tahun\nNegara asal: Indonesia"),
            {"Garansi": "1 tahun", "Negara asal": "Indonesia"})
        self.assertIsNone(parse_attributes("tanpa titik dua"))
        form = ProductForm(data={"name": "Tas", "slug": "tas", "sku": "TAS-1", "price": "100000", "is_active": "on",
            "length_cm": "40", "width_cm": "30", "height_cm": "10", "brand": "Eiger",
            "attributes_text": "Garansi: 1 tahun"}, store=self.store)
        self.assertTrue(form.is_valid(), form.errors)
        bag = form.save()
        self.assertEqual((bag.brand, bag.attributes, bag.dimensions), ("Eiger", {"Garansi": "1 tahun"},
            "40 × 30 × 10 cm"))


class MarketplaceFieldTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("mf-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-mf")
        Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")

    def test_listing_fields_come_in_with_the_words_sellers_use(self):
        row = {"sku": "S41", "name": "Sepatu", "price": "1198000", "condition": "Bekas", "min_order": "2",
            "max_order": "5", "country_of_origin": "Indonesia", "warranty_type": "Garansi toko", "warranty_months": "6",
            "dangerous_goods": "Baterai", "insurance_required": "Ya", "showcase": "Sepatu Pria",
            "video_url": "https://youtu.be/x", "shopee_category": "Sepatu Pria > Sneakers", "bpom_number": "NA123"}
        import_products(self.store, parse_import_rows([row]))
        shoe = Product.objects.get(sku="S41")
        self.assertEqual((shoe.condition, shoe.min_order, shoe.max_order, shoe.warranty_type, shoe.warranty_months,
            shoe.dangerous_goods, shoe.insurance_required, shoe.showcase, shoe.shopee_category, shoe.bpom_number),
            ("used", 2, 5, "shop", 6, "battery", True, "Sepatu Pria", "Sepatu Pria > Sneakers", "NA123"))
        import_products(self.store, parse_import_rows([{"sku": "S41", "warranty_type": "Tidak ada",
            "insurance_required": "Tidak"}]))
        shoe.refresh_from_db()
        self.assertEqual((shoe.warranty_type, shoe.insurance_required, shoe.condition, shoe.showcase),
            ("", False, "used", "Sepatu Pria"))                   # blank cells kept the rest

    def test_unknown_words_and_bad_numbers_are_named(self):
        for extra, message in (({"condition": "rusak"}, "condition"), ({"min_order": "dua"}, "min_order"),
                ({"insurance_required": "mungkin"}, "Ya atau Tidak"), ({"video_url": "youtube"}, "link"),
                ({"min_order": "5", "max_order": "2"}, "maksimal")):
            with self.assertRaisesRegex(ValueError, message):
                parse_import_rows([{"sku": "X", "name": "X", "price": "1", **extra}])

    def test_indonesian_headers_and_the_template_cover_the_listing_fields(self):
        from apps.orders.setup_views import normalise_headers
        rows = normalise_headers([{"kode barang": "S1", "kondisi": "Baru", "minimal pembelian": "3",
            "kategori shopee": "A > B", "etalase": "Promo", "wajib asuransi": "ya"}])
        self.assertEqual({k: rows[0][k] for k in ("condition", "min_order", "shopee_category", "showcase",
            "insurance_required")}, {"condition": "Baru", "min_order": "3", "shopee_category": "A > B",
            "showcase": "Promo", "insurance_required": "ya"})
        client = Client()
        client.force_login(self.owner)
        template = client.get(reverse("merchant-product-import-template") + "?format=csv").content.decode()
        for column in ("condition", "min_order", "warranty_type", "shopee_category", "tokopedia_category"):
            self.assertIn(column, template)
        page = client.get(reverse("merchant-entity-new", args=["products"]))
        self.assertContains(page, "Detail marketplace")
        self.assertContains(page, "Kategori Shopee")


class VariantImportTests(TestCase):
    """The retail SKU rule (2026-12-07): a product with sizes has one SKU induk (model code, no stock) and one row,
    one SKU and one stock per colour × size; the colour has no SKU of its own."""

    def setUp(self):
        self.owner = User.objects.create_user("vi-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-vi")
        self.main = Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")
        self.client = Client()
        self.client.force_login(self.owner)

    ROWS = [
        {"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-BLK-41", "color": "Hitam", "size": "41",
            "price": "1198000", "cost_price": "450000", "stock": "10", "barcode": "899001", "category": "Sepatu"},
        {"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-BLK-42", "color": "Hitam", "size": "42",
            "price": "1198000", "cost_price": "450000", "stock": "8"},
        {"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-WHT-41", "color": "Putih", "size": "41",
            "price": "1150000", "cost_price": "440000", "stock": "5"},
        {"name": "Celana", "sku": "CLN-1", "price": "149000", "stock": "25"},
    ]

    def test_one_sku_induk_one_sku_and_stock_per_colour_and_size(self):
        from apps.catalog.models import VariantGroup
        from apps.orders.variant_stock import at
        report = {}
        created, updated = import_products(self.store, parse_import_rows(self.ROWS), report=report)
        self.assertEqual((created, updated), (2, 0))
        self.assertEqual((report["variants_created"], report["variants_updated"]), (3, 0))
        shoe = Product.objects.get(store=self.store, sku="M2601")
        self.assertEqual((shoe.name, shoe.price, shoe.category.name), ("Sepatu M2601", D(1150000), "Sepatu"))
        self.assertFalse(InventoryLevel.objects.filter(product=shoe).exists())     # the SKU induk holds no stock
        sizes = {v.sku: v for v in shoe.variants.select_related("group")}
        self.assertEqual(set(sizes), {"M2601-BLK-41", "M2601-BLK-42", "M2601-WHT-41"})
        black = sizes["M2601-BLK-41"]
        self.assertEqual((black.group.name, black.size, black.cost_price, black.barcode, black.stock),
            ("Hitam", "41", D(450000), "899001", 10))
        self.assertEqual({v.sku: at(v, self.main) for v in sizes.values()},
            {"M2601-BLK-41": 10, "M2601-BLK-42": 8, "M2601-WHT-41": 5})
        self.assertEqual(sorted(VariantGroup.objects.filter(product=shoe).values_list("name", "sku")),
            [("Hitam", ""), ("Putih", "")])                                       # a colour has no SKU
        self.assertEqual(InventoryLevel.objects.get(product__sku="CLN-1").on_hand, 25)

    def test_the_same_file_again_updates_the_sizes_it_names(self):
        import_products(self.store, parse_import_rows(self.ROWS))
        again = [dict(self.ROWS[0], stock="7", price="1250000"), dict(self.ROWS[2], sku="M2601-PTH-41")]
        plans = plan_import(self.store, parse_import_rows(again))
        self.assertEqual([p.action for p in plans], ["update", "update"])
        self.assertIn("SKU M2601-WHT-41 → M2601-PTH-41", plans[1].changes)       # matched by colour + size
        report = {}
        import_products(self.store, parse_import_rows(again), report=report)
        self.assertEqual((report["variants_created"], report["variants_updated"]), (0, 2))
        black = ProductVariant.objects.get(sku="M2601-BLK-41")
        self.assertEqual((black.stock, black.price), (7, D(1250000)))
        self.assertTrue(ProductVariant.objects.filter(sku="M2601-PTH-41").exists())
        self.assertEqual(ProductVariant.objects.filter(product__sku="M2601").count(), 3)

    def test_what_breaks_the_rule_is_named_and_nothing_is_written(self):
        sandal = Product.objects.create(store=self.store, name="Sandal", slug="sandal", sku="SDL", price=1)
        ProductVariant.objects.create(product=sandal, name="40", sku="SDL-40", price=1)
        lone = Product.objects.create(store=self.store, name="Tas", slug="tas", sku="TAS", price=1)
        InventoryLevel.objects.create(warehouse=self.main, product=lone, on_hand=3)
        cases = [
            ([dict(self.ROWS[0], sku="SDL-40")], "SKU SDL-40 sudah dipakai ukuran produk Sandal"),
            ([self.ROWS[0], dict(self.ROWS[1], size="41")], "Hitam / 41 sudah ada di baris 2"),
            ([dict(self.ROWS[0], parent_sku="TAS")], "masih punya stok 3 tanpa ukuran"),
            ([{"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601", "price": "1", "stock": "4"},
                self.ROWS[0]], "M2601 adalah SKU induk: stok diisi di baris tiap ukuran"),
        ]
        for rows, message in cases:
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                import_products(self.store, parse_import_rows(rows))
        self.assertFalse(ProductVariant.objects.filter(product__store=self.store).exclude(product=sandal).exists())
        self.assertFalse(Product.objects.filter(store=self.store, sku="M2601").exists())
        with self.assertRaisesRegex(ValueError, "isi sku untuk varian ini"):
            parse_import_rows([{"parent_sku": "M2601", "name": "X", "price": "1"}])

    def test_sizes_kept_as_separate_products_are_folded_into_the_sku_induk(self):
        # A catalog made before the rule: every size its own product with its own stock (M2601-41-Black...).
        old = {}
        for sku, units in (("M2601-41-Black", 4), ("M2601-42-Black", 6)):
            old[sku] = Product.objects.create(store=self.store, name=f"Sepatu {sku}", slug=sku.lower(), sku=sku,
                price=1198000, cost_price=D(450000))
            InventoryLevel.objects.create(warehouse=self.main, product=old[sku], on_hand=units)
        rows = [{"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-41-Black", "color": "Hitam",
                "size": "41"},
            {"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-42-Black", "color": "Hitam", "size": "42",
                "stock": "9"},
            {"name": "Sepatu M2601", "parent_sku": "M2601", "sku": "M2601-43-Black", "color": "Hitam", "size": "43",
                "price": "1198000", "cost_price": "450000", "stock": "2"}]
        plans = plan_import(self.store, parse_import_rows(rows))
        self.assertEqual([p.action for p in plans], ["update", "update", "create"])
        self.assertIn("digabung jadi varian", plans[0].changes[0])
        report = {}
        import_products(self.store, parse_import_rows(rows), report=report)
        self.assertEqual((report["folded"], report["variants_created"], report["parents_created"]), (2, 1, 1))
        shoe = Product.objects.get(store=self.store, sku="M2601")
        self.assertEqual(sorted(shoe.variants.values_list("sku", "stock", "name")),
            [("M2601-41-Black", 4, "Hitam / 41"), ("M2601-42-Black", 9, "Hitam / 42"),
             ("M2601-43-Black", 2, "Hitam / 43")])
        self.assertEqual(list(shoe.variant_groups.values_list("name", flat=True)), ["Hitam"])
        self.assertEqual(shoe.variants.get(sku="M2601-41-Black").size, "41")
        for product in old.values():
            product.refresh_from_db()
            self.assertFalse(product.is_active)                  # kept for its history, no stock left
            self.assertEqual(InventoryLevel.objects.get(product=product).on_hand, 0)

    def test_the_downloaded_template_imports_as_it_promises(self):
        template = self.client.get(reverse("merchant-product-import-template") + "?format=csv").content.decode("utf-8-sig")
        self.assertTrue(template.startswith("name,sku_induk,sku,color,size,price,cost_price,harga_mitra,stock"))
        url = reverse("merchant-product-import")
        page = self.client.post(url, {"file": csv_file(template), "key": "sku", "action": "preview"})
        self.assertEqual(page.context["summary"]["error"], 0)
        self.client.post(url, {"file": csv_file(template), "key": "sku", "action": "import"})
        shoe = Product.objects.get(store=self.store, sku="M2601")
        self.assertEqual(sorted(shoe.variants.values_list("sku", "stock")),
            [("M2601-BLK-41", 10), ("M2601-BLK-42", 8), ("M2601-WHT-41", 5)])
        self.assertEqual(InventoryLevel.objects.get(product__sku="CLN-002").on_hand, 25)


class PlainProblemsTests(TestCase):
    """Clearer mistakes (2026-12-21, onboarding item 7): a file with several bad rows names every one of them in
    plain words, and prices are read as people type them."""

    def setUp(self):
        self.owner = User.objects.create_user("pp-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-pp")
        Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_every_bad_row_is_listed_and_typed_prices_are_read(self):
        from apps.orders.setup_views import ImportProblems
        rows = parse_import_rows([{"name": "Kaos", "sku": "K1", "price": "Rp 55.000", "cost_price": "30.000,50",
                                   "stock": "1.200"}])
        self.assertEqual((rows[0]["values"]["price"], rows[0]["values"]["cost_price"], rows[0]["stock"]),
                         (D(55000), D("30000.50"), 1200))
        with self.assertRaises(ImportProblems) as caught:
            parse_import_rows([{"name": "A", "sku": "A1", "price": "lima puluh"},
                               {"name": "B", "sku": "", "price": "1000"},
                               {"name": "C", "sku": "C1", "price": "1000", "stock": "2,5"}])
        problems = caught.exception.problems
        self.assertEqual(len(problems), 3)
        self.assertIn("Baris 2: price (harga jual) “lima puluh” bukan angka", problems[0])
        self.assertIn("Baris 3: kolom sku kosong", problems[1])
        self.assertIn("Baris 4: stock (stok) “2,5” harus bilangan bulat", problems[2])
        page = self.client.post(reverse("merchant-product-import"), {"action": "preview", "key": "sku",
            "file": csv_file("name,sku,price\nA,A1,lima puluh\nB,,1000\n")})
        self.assertContains(page, "2 baris perlu diperbaiki di file Anda")
        self.assertContains(page, "Baris 3: kolom sku kosong")
        self.assertFalse(Product.objects.filter(store=self.store).exists())


class SupplierAndCustomerProblemsTests(TestCase):
    def test_supplier_and_customer_files_name_every_bad_row(self):
        from apps.accounting import supplier_import
        from apps.shops import customer_import
        from apps.shops.tabular import RowProblems
        with self.assertRaises(RowProblems) as caught:
            supplier_import.parse([{"nama": ""}, {"nama": "CV A", "termin_hari": "400"}, {"nama": "CV B"}])
        self.assertEqual(len(caught.exception.problems), 2)
        self.assertIn("Baris 2: kolom nama kosong", str(caught.exception))
        self.assertIn("Baris 3: termin_hari paling lama 365 hari", str(caught.exception))
        with self.assertRaises(RowProblems) as caught:
            customer_import.parse([{"nama": "Ani", "batas_kredit": "lima juta"}, {"nama": ""}])
        self.assertEqual(len(caught.exception.problems), 2)
        self.assertIn("“lima juta” bukan angka", caught.exception.problems[0])


class PartnerPriceColumnTests(TestCase):
    """harga_mitra (2026-12-22, onboarding PT Sinar: 28 sizes priced for mitra ABShop): the product import sets the
    general mitra price on a size or a product without sizes; a blank cell keeps it; a mitra's own list still wins."""

    def setUp(self):
        self.owner = User.objects.create_user("pp-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-pp")
        Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")

    def rows(self, file_rows):
        from apps.orders.setup_views import normalise_headers
        return parse_import_rows(normalise_headers(file_rows))

    def test_the_file_sets_the_mitra_price_and_a_blank_cell_keeps_it(self):
        from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
        from apps.settlements.pricing import partner_price
        import_products(self.store, self.rows([
            {"name": "Sepatu M2601", "sku_induk": "M2601", "sku": "M2601-41", "color": "Hitam", "size": "41",
                "price": "599.000", "cost_price": "250000", "harga_mitra": "Rp 420.000"},
            {"name": "Sepatu M2601", "sku_induk": "M2601", "sku": "M2601-42", "color": "Hitam", "size": "42",
                "price": "599000", "cost_price": "250000", "harga_mitra": ""},
            {"name": "Kaos kaki", "sku": "KK-1", "price": "25000", "harga mitra": "18000"}]))
        shoe = Product.objects.get(store=self.store, sku="M2601")
        size41 = ProductVariant.objects.get(product=shoe, sku="M2601-41")
        size42 = ProductVariant.objects.get(product=shoe, sku="M2601-42")
        socks = Product.objects.get(store=self.store, sku="KK-1")
        self.assertEqual((size41.ab_shop_price, size42.ab_shop_price, socks.ab_shop_price),
            (Decimal(420000), None, Decimal(18000)))
        self.assertIsNone(shoe.ab_shop_price)      # the model code holds no price of its own
        mitra = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        self.assertEqual(partner_price(mitra, shoe, size41), Decimal(420000))
        self.assertEqual(partner_price(mitra, socks), Decimal(18000))

        # A later file: the change is shown in Periksa dulu, a blank cell keeps the saved price.
        plans = plan_import(self.store, self.rows([
            {"sku": "KK-1", "harga_mitra": "19.000"}, {"sku": "M2601-41", "harga_mitra": ""}]))
        self.assertIn("harga mitra", plans[0].changes)
        import_products(self.store, self.rows([
            {"sku": "KK-1", "harga_mitra": "19.000"},
            {"sku_induk": "M2601", "sku": "M2601-41", "color": "Hitam", "size": "41", "harga_mitra": ""}]))
        socks.refresh_from_db()
        size41.refresh_from_db()
        self.assertEqual((socks.ab_shop_price, size41.ab_shop_price), (Decimal(19000), Decimal(420000)))
        # A mitra's own price still wins over the general one.
        PartnerProductPrice.objects.create(partner=mitra, product=socks, price=Decimal(17000))
        self.assertEqual(partner_price(mitra, socks), Decimal(17000))

    def test_a_wrong_mitra_price_names_the_column(self):
        with self.assertRaises(ValueError) as caught:
            self.rows([{"name": "Kaos kaki", "sku": "KK-1", "price": "25000", "harga_mitra": "murah"}])
        self.assertIn("harga mitra", str(caught.exception))

    def test_the_template_has_the_column(self):
        from apps.shops import import_templates
        book = import_templates.workbook(import_templates.PRODUCTS)
        heads = [c.value for c in book.worksheets[0][1]]
        self.assertIn("harga_mitra", heads)
        self.assertLess(heads.index("cost_price"), heads.index("harga_mitra"))
