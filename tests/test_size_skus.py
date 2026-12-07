"""SKU per ukuran comes from the person (user decision 2026-12-07): nothing is added to the end of it.

Worked example: Zenko X (M3601), varian Black typed with sizes 36 and 37 and SKUs M3601-36 and ZX37 → the sizes keep
exactly those SKUs (not M3601-BLK-36). An empty SKU, one typed twice, or one another item already uses is refused with
the size it is about, and nothing is saved.
"""
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog import variant_groups as vg
from apps.catalog.models import Product, VariantGroup


class SizeSkuTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.zenko = Product.objects.create(store=self.store, sku="M3601", name="Zenko X", slug="zenko-s",
            price=650_000, cost_price=400_000)
        self.url = reverse("merchant-variant-group", args=[self.zenko.pk])

    def add(self, sizes, skus, name="Black", sku="M3601-BLK"):
        return self.client.post(self.url, {"action": "add", "name": name, "sku": sku, "sizes": ", ".join(sizes),
            "new_size": sizes, "new_size_sku": skus}, follow=True)

    def test_typed_skus_are_kept_exactly(self):
        self.add(["36", "37"], ["m3601-36", " ZX37 "])
        group = VariantGroup.objects.get(product=self.zenko, name="Black")
        self.assertEqual(sorted((v.size, v.sku) for v in group.sizes.all()), [("36", "M3601-36"), ("37", "ZX37")])

    def test_empty_twice_or_taken_is_refused_and_nothing_saved(self):
        reply = self.add(["36", "37"], ["M3601-36", ""])
        self.assertContains(reply, "Isi SKU untuk ukuran 37")
        reply = self.add(["36", "37"], ["M3601-36", "m3601-36"])
        self.assertContains(reply, "SKU M3601-36 diketik untuk ukuran 36 dan 37")
        reply = self.add(["36"], ["KBL"])                            # the Kabel product's SKU
        self.assertContains(reply, "SKU KBL untuk ukuran 36 sudah dipakai produk Kabel")
        reply = self.client.post(self.url, {"action": "add", "name": "Black", "sku": "M3601-BLK", "sizes": "36"},
            follow=True)                                            # sizes without their SKUs (no script)
        self.assertContains(reply, "Isi SKU untuk ukuran 36")
        self.assertFalse(VariantGroup.objects.filter(product=self.zenko).exists())

    def test_edit_swaps_and_refuses_a_repeat(self):
        group = vg.create_group(self.zenko, name="Black", sku="M3601-BLK", sizes=["36", "37"],
            size_skus={"36": "A36", "37": "A37"})
        s36, s37 = sorted(group.sizes.all(), key=lambda v: v.size)
        vg.update_group(group, size_skus={s36.pk: "A37", s37.pk: "A36"})     # a swap is fine
        s36.refresh_from_db()
        s37.refresh_from_db()
        self.assertEqual((s36.sku, s37.sku), ("A37", "A36"))
        with self.assertRaisesMessage(vg.VariantGroupError, "diketik untuk ukuran"):
            vg.update_group(group, size_skus={s36.pk: "A36"})               # the same as 37's
        with self.assertRaisesMessage(vg.VariantGroupError, "sudah dipakai produk Kabel"):
            vg.update_group(group, add_sizes=["38"], new_size_skus={"38": "KBL"})
        self.assertEqual(group.sizes.count(), 2)

    def test_live_check(self):
        url = reverse("merchant-sku-check")
        self.assertEqual(self.client.get(url, {"sku": "kbl"}).json()["message"],
            "Sudah dipakai produk Kabel. Pakai SKU lain.")
        self.assertTrue(self.client.get(url, {"sku": "NEW-1"}).json()["free"])
        page = self.client.get(reverse("merchant-entity-edit", args=["products", self.zenko.pk]))
        self.assertContains(page, "size-skus.js")
        self.assertContains(page, 'data-size-name="new_size"')

    def test_new_product_rows_take_typed_skus(self):
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko R", "slug": "zenko-r", "sku": "M3700",
            "price": "650000", "preorder_days": 1, "vg_name_0": "Black", "vg_sku_0": "M3700-BLK", "vg_sizes_0": "36",
            "vg_size_0": ["36"], "vg_size_sku_0": ["M3700-36"]})
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(list(Product.objects.get(sku="M3700").variants.values_list("sku", flat=True)), ["M3700-36"])
        reply = self.client.post("/books/setup/products/new/", {"name": "Zenko S", "slug": "zenko-s2", "sku": "M3800",
            "price": "650000", "preorder_days": 1, "vg_name_0": "Black", "vg_sku_0": "M3800-BLK", "vg_sizes_0": "36",
            "vg_size_0": ["36"], "vg_size_sku_0": ["M3700-36"]})
        self.assertEqual(reply.status_code, 200)
        self.assertContains(reply, "sudah dipakai Zenko R")
        self.assertContains(reply, 'value="M3700-36"')                       # what was typed stays on the page
        self.assertFalse(Product.objects.filter(sku="M3800").exists())
