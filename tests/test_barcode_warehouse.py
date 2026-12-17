"""The warehouse kit (2026-12-17, user: "continue ... the product and the barcode ecosystem"): a scanner and a label
printer. Labels are printed for a goods receipt, one per unit that arrived, and a stok opname is counted by
scanning: every code a scanner reads for a line (SKU, barcode, SKU alias) is on the page."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import receipts, stock_counts
from apps.accounting.models import Supplier
from apps.catalog.models import Product, ProductVariant, SkuAlias, Warehouse
from apps.orders.stock import receive_goods, record_opening_balances

D = Decimal


class BarcodeWarehouseTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.client.force_login(self.owner)
        self.gudang = Warehouse.objects.get(store=self.store)
        self.shoe = Product.objects.create(store=self.store, sku="ZNK", name="Zenko", slug="zenko", price=998_000)
        self.b41 = ProductVariant.objects.create(product=self.shoe, name="Black / 41", sku="ZNK-41-Black",
            barcode="2000000000411", price=D(998_000), cost_price=D(299_450))
        self.b42 = ProductVariant.objects.create(product=self.shoe, name="Black / 42", sku="ZNK-42-Black",
            price=D(998_000), cost_price=D(299_450))

    def test_a_goods_receipt_prints_one_label_per_unit_received(self):
        supplier = Supplier.objects.create(store=self.store, name="Pabrik Sepatu")
        receipt = receipts.create_receipt(self.store, supplier=supplier, received_on=self.today, number="SJ-9",
            lines=[{"sku": "ZNK-41-Black", "qty": D(3), "unit_cost": D(299_450)},
                   {"sku": "ZNK-42-Black", "qty": D(2), "unit_cost": D(299_450)},
                   {"sku": "ZNK-41-Black", "qty": D(1), "unit_cost": D(299_450)}], actor=self.owner)
        page = self.client.get(reverse("merchant-goods-receipt", args=[receipt.pk]))
        self.assertContains(page, f"?penerimaan={receipt.pk}")
        labels = self.client.get(reverse("merchant-product-labels"), {"penerimaan": receipt.pk})
        self.assertEqual({label.sku: label.copies for label in labels.context["labels"]},
            {"ZNK-41-Black": 4, "ZNK-42-Black": 2})            # the same size on two lines is one SKU, 3 + 1
        self.assertEqual(len(labels.context["copies"]), 6)
        self.assertContains(labels, "1 label per unit diterima")
        self.assertContains(labels, "2000000000411")              # the barcode, else the SKU
        other = self.client.get(reverse("merchant-product-labels"), {"penerimaan": "not-a-uuid"})
        self.assertEqual(other.status_code, 404)

    def test_a_stock_count_carries_every_code_a_scanner_reads(self):
        for variant in (self.b41, self.b42):
            receive_goods(store=self.store, product=self.shoe, variant=variant, quantity=5, unit_cost=D(299_450),
                warehouse=self.gudang)
        SkuAlias.objects.create(store=self.store, alias="M2601-42", product=self.shoe, variant=self.b42)
        count = stock_counts.open_count(self.store, warehouse=self.gudang, count_date=self.today, actor=self.owner)
        page = self.client.get(reverse("merchant-stock-count", args=[count.pk]))
        self.assertContains(page, 'id="sc-scan-box"')
        self.assertContains(page, 'data-codes="2000000000411|znk-41-black"')
        self.assertContains(page, 'data-codes="m2601-42|znk-42-black"')
        # Scanning only fills the boxes; saving is the same post as typing the counts.
        line = count.lines.get(variant=self.b42)
        self.client.post(reverse("merchant-stock-count", args=[count.pk]), {"action": "save", f"counted_{line.pk}": "4"})
        line.refresh_from_db()
        self.assertEqual(line.counted_qty, 4)

    def test_terima_barang_offers_a_scan_box_that_knows_every_code(self):
        SkuAlias.objects.create(store=self.store, alias="M2601-42", product=self.shoe, variant=self.b42)
        page = self.client.get(reverse("merchant-goods-receipt-new"))
        self.assertContains(page, 'id="gr-scan"')
        codes = {item["sku"]: item["codes"] for item in page.context["receipt_catalog"]}
        self.assertEqual(codes["ZNK-41-Black"], ["2000000000411"])
        self.assertEqual(codes["ZNK-42-Black"], ["m2601-42"])
        self.assertNotIn("ZNK", codes)                                    # a product with sizes is received per size
