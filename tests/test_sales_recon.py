"""Rekonsiliasi penjualan (2026-12-19, user: "how do I reconcile all these financial data from the marketplace and
also the pure sales from mitra and also the manual sales. The mitra have special price").

Worked example, one month, a PKP company (PPN 11%):

- Shopee (sales sheet): Kabel 2 x 100.000 + PPN = 222.000, Penjualan bersih 199.800 and ongkir 9.000, so Shopee
  kept 22.200 + 9.000 = 31.200 and still holds 190.800 (Piutang marketplace).
- Mitra ABShop: Kabel 1 at its own price 70.000, Lampu 1 at 40.000 (its Harga mitra is 35.000: sold above it), Topi 1
  at 20.000 (no mitra price). Lines 130.000 + PPN = 144.300; at the catalog price the goods were 170.000, so the
  special price gave away 40.000. Nothing paid: ABShop owes 144.300.
- Langsung: Kabel 1 = 111.000 on credit, due on the first of the month: overdue five days after month end."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base
from test_sheet_imports import xlsx
from test_sheet_settlement import HEAD

from apps.catalog.models import InventoryLevel, Product
from apps.channels import sales_recon
from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
from apps.tax import invoice_batch as batch
from apps.tax import sheet_import
from apps.tax.sales import create_sales_invoice

D = Decimal


class SalesReconTests(Base):
    def setUp(self):
        super().setUp()
        self.month = self.today.replace(day=1)
        text, _ = sheet_import.invoice_rows(self.store, xlsx([HEAD, [self.today.strftime("%d/%m/%Y"), "SHP-1", "KBL",
            2, "Budi", "Shopee Zenko", "Sales", 222000, 199800, 9000]]))
        batch.create_all(self.store, batch.parse_paste(self.store, text, inclusive=True))
        self.partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        PartnerProductPrice.objects.create(partner=self.partner, product=self.kabel, price=D(70_000))
        Product.objects.filter(pk=self.lampu.pk).update(ab_shop_price=D(35_000))
        self.lampu.refresh_from_db()
        topi = Product.objects.create(store=self.store, sku="TOP", name="Topi", slug="topi", price=20_000,
            cost_price=10_000)
        InventoryLevel.objects.create(warehouse=InventoryLevel.objects.first().warehouse, product=topi, on_hand=10)
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": D(70_000)},
            {"product": self.lampu, "qty": 1, "unit_price": D(40_000)}, {"product": topi, "qty": 1,
            "unit_price": D(20_000)}], buyer_name="ABShop", issued_on=self.today, partner=self.partner, on_credit=True)
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}],
            buyer_name="Budi", customer=self.customer, issued_on=self.month, on_credit=True, due_date=self.month)
        self.end = (self.month + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    def test_the_worked_example(self):
        data = sales_recon.build(self.store, self.month, self.end, today=self.end + timedelta(days=5))
        groups = {g["key"]: g for g in data["groups"]}
        self.assertEqual(list(groups), ["marketplace", "mitra", "langsung"])
        shopee = groups["marketplace"]["rows"][0]
        self.assertEqual((shopee["label"], shopee["sold"], shopee["kept"], shopee["released"], shopee["at_marketplace"],
            shopee["outstanding"]), ("Shopee", D(222_000), D(31_200), D(0), D(190_800), D(0)))
        mitra = groups["mitra"]["rows"][0]
        self.assertEqual((mitra["label"], mitra["sold"], mitra["retail"], mitra["given"], mitra["outstanding"],
            mitra["account_open"]), ("ABShop", D(144_300), D(170_000), D(40_000), D(144_300), D(144_300)))
        self.assertEqual(mitra["above_price"], [("Lampu", D(40_000), D(35_000), D(1))])
        self.assertEqual(mitra["no_price"], ["Topi"])
        direct = groups["langsung"]["rows"][0]
        self.assertEqual((direct["sold"], direct["outstanding"], direct["overdue"], direct["overdue_count"]),
            (D(111_000), D(111_000), D(111_000), 1))
        self.assertEqual(data["totals"]["net"], D(222_000 + 144_300 + 111_000))
        self.assertEqual([tone for tone, *_rest in data["issues"]], ["bad", "warn", "warn"])
        checks = {c.key: c.status for c in data["books"]}
        self.assertEqual(checks["receivable"], "ok")        # 1250 = ABShop 144.300 + Budi 111.000
        self.assertEqual(checks["providers"], "ok")         # 1300 = Shopee's 190.800

    def test_the_page_and_both_dashboards(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-sales-recon"))
        self.assertContains(page, "Rekonsiliasi penjualan")
        self.assertContains(page, "1 baris dijual di atas harga mitra")
        self.assertContains(page, "belum ada harga mitra: Topi")
        self.assertContains(page, "Cocok dengan pembukuan?")
        csv = self.client.get(reverse("merchant-sales-recon"), {"bulan": self.month.strftime("%Y-%m"),
            "format": "csv"}).content.decode()
        self.assertIn("Mitra,ABShop,1,144300", csv)
        self.assertEqual(self.client.get(reverse("merchant-sales-recon"), {"bulan": "2026-13"}).status_code, 200)
        self.assertContains(self.client.get(reverse("merchant-sales")), "Buka rekonsiliasi")
        self.assertContains(self.client.get(reverse("merchant-accounting")), "Buka rekonsiliasi")
