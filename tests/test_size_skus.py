"""SKU per ukuran comes from the person (user decision 2026-12-07): nothing is added to the end of it.

Worked example: Zenko X (M3601), varian Black typed with sizes 36 and 37 and SKUs M3601-36 and ZX37 → the sizes keep
exactly those SKUs (not M3601-BLK-36). An empty SKU, one typed twice, or one another item already uses is refused with
the size it is about, and nothing is saved.
"""
from test_sales_docs import Base

from apps.catalog import variant_groups as vg
from apps.catalog.models import Product, VariantGroup


class SizeSkuTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.zenko = Product.objects.create(store=self.store, sku="M3601", name="Zenko X", slug="zenko-s",
            price=650_000, cost_price=400_000)

    def make(self, skus):
        return vg.create_group(self.zenko, name="Black", sizes=list(skus), size_skus=skus)

    def test_typed_skus_are_kept_exactly(self):
        group = self.make({"36": "m3601-36", "37": " ZX37 "})
        self.assertEqual(sorted((v.size, v.sku) for v in group.sizes.all()), [("36", "M3601-36"), ("37", "ZX37")])

    def test_empty_twice_or_taken_is_refused_and_nothing_saved(self):
        for skus, words in (({"36": "M3601-36", "37": ""}, "Isi SKU untuk ukuran 37"),
                ({"36": "M3601-36", "37": "m3601-36"}, "SKU M3601-36 diketik untuk ukuran 36 dan 37"),
                ({"36": "KBL"}, "SKU KBL untuk ukuran 36 sudah dipakai produk Kabel")):   # the Kabel product's SKU
            with self.assertRaisesMessage(vg.VariantGroupError, words):
                self.make(skus)
        self.assertFalse(VariantGroup.objects.filter(product=self.zenko).exists())

    def test_new_product_rows_take_typed_skus(self):
        from test_product_variants import PRODUCT, variant_rows

        def row(sku):
            return {"variant_name": "Black", "size": "36", "sku": sku, "price": "650000", "stock": 0, "is_active": "on"}
        reply = self.client.post("/books/setup/products/new/", {**PRODUCT, "name": "Zenko R", "slug": "zenko-r",
            "sku": "M3700", **variant_rows([row("M3700-36")])})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(list(Product.objects.get(sku="M3700").variants.values_list("sku", flat=True)), ["M3700-36"])
        reply = self.client.post("/books/setup/products/new/", {**PRODUCT, "name": "Zenko S", "slug": "zenko-s2",
            "sku": "M3800", **variant_rows([row("M3700-36")])})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "sudah dipakai")
        self.assertContains(reply, 'value="M3700-36"')                       # what was typed stays on the page
        self.assertFalse(Product.objects.filter(sku="M3800").exists())
