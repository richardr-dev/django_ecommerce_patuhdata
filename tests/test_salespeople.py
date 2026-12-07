"""Penjual on invoices, commission, and Laporan penjualan rinci (per pelanggan / barang / penjual / bulan).

Worked example (PKP 11%, Kabel 100.000 cost 60.000, Lampu 50.000 cost 30.000):
  Rina (komisi 2%) is Budi's penjual. Invoice A to Budi: 2 Kabel + 2 Lampu = 300.000, invoice discount 30.000
  → penjualan 270.000 (Kabel 180.000, Lampu 90.000), HPP 180.000, PPN 29.700, total 299.700.
  Invoice B without customer, no penjual: 1 Kabel 100.000, HPP 60.000.
  A nota kredit on A takes 1 Lampu back at 45.000 (what was paid after the spread discount), restocked at 30.000.
  → per pelanggan: Budi 270.000 − 45.000 = 225.000, HPP 150.000, laba 75.000.
  Budi pays 149.850 (half of 299.700) → DPP received 135.000 → komisi lunas 2.700; komisi faktur 2% × 225.000 = 4.500.
"""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.tax import sales_detail, salespeople
from apps.tax.credit_notes import create_credit_note
from apps.tax.models import Invoice
from apps.tax.sales import create_sales_invoice
from apps.tax.services import record_payment

D = Decimal


class SalespeopleTests(Base):
    def setUp(self):
        super().setUp()
        self.rina = salespeople.save(self.store, name="Rina", commission_rate="2", actor=self.owner)
        self.customer.salesperson = self.rina
        self.customer.save(update_fields=["salesperson"])
        self.a = create_sales_invoice(self.store, buyer_name="Budi", customer=self.customer, on_credit=True,
            discount=D(30_000), issued_on=self.today, lines=[
                {"product": self.kabel, "qty": 2, "unit_price": D(100_000)},
                {"product": self.lampu, "qty": 2, "unit_price": D(50_000)}])
        self.b = create_sales_invoice(self.store, buyer_name="Tamu", on_credit=True, issued_on=self.today,
            lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}])
        lamp = self.a.items.get(product=self.lampu)
        create_credit_note(self.a, issued_on=self.today, lines=[{"item": lamp, "description": "Lampu",
            "quantity": 1, "unit_price": D(45_000), "restock": True}])

    def test_customer_default_and_total(self):
        self.assertEqual(self.a.salesperson, self.rina)       # taken from the customer
        self.assertIsNone(self.b.salesperson)
        self.assertEqual((self.a.subtotal, self.a.discount, self.a.tax, self.a.total),
            (D(300_000), D(30_000), D(29_700), D(299_700)))

    def test_per_customer_worked_example(self):
        report = sales_detail.build(self.store, self.today, self.today, group="pelanggan")
        budi = next(r for r in report["rows"] if r.label == "Budi")
        self.assertEqual((budi.sales, budi.returns, budi.net, budi.cogs, budi.profit),
            (D(270_000), D(45_000), D(225_000), D(150_000), D(75_000)))
        totals = report["totals"]
        self.assertEqual((totals.sales, totals.net, totals.cogs), (D(370_000), D(325_000), D(210_000)))
        self.assertEqual(report["missing_cost"], 0)

    def test_per_item_and_per_salesperson_add_up(self):
        items = sales_detail.build(self.store, self.today, self.today, group="barang")
        kabel = next(r for r in items["rows"] if r.label == "Kabel")
        lampu = next(r for r in items["rows"] if r.label == "Lampu")
        self.assertEqual((kabel.quantity, kabel.sales, kabel.cogs), (D(3), D(280_000), D(180_000)))
        self.assertEqual((lampu.quantity, lampu.sales, lampu.returns, lampu.cogs), (D(1), D(90_000), D(45_000),
            D(30_000)))
        people = sales_detail.build(self.store, self.today, self.today, group="penjual")
        self.assertEqual({r.label: r.net for r in people["rows"]}, {"Rina": D(225_000),
            sales_detail.NO_SALESPERSON: D(100_000)})
        for group in sales_detail.GROUPS:
            report = sales_detail.build(self.store, self.today, self.today, group=group)
            self.assertEqual(report["totals"].net, D(325_000), group)
            self.assertEqual(report["totals"].cogs, D(210_000), group)

    def test_commission_on_payment_and_on_sales(self):
        record_payment(self.a, D(149_850), self.today, "transfer")
        paid = salespeople.commission(self.store, self.today, self.today, basis="lunas")
        rina = next(r for r in paid["rows"] if r["person"] == self.rina)
        self.assertEqual((rina["received"], rina["dpp"], rina["commission"]), (D(149_850), D(135_000), D(2_700)))
        sold = salespeople.commission(self.store, self.today, self.today, basis="faktur")
        rina = next(r for r in sold["rows"] if r["person"] == self.rina)
        self.assertEqual(rina["commission"], D(4_500))

    def test_void_is_left_out_and_salesperson_changes_after_lock(self):
        from apps.tax.posting import void_invoice
        void_invoice(self.b, actor=self.owner)
        report = sales_detail.build(self.store, self.today, self.today, group="pelanggan")
        self.assertEqual(report["totals"].net, D(225_000))
        dewi = salespeople.save(self.store, name="Dewi", commission_rate="1,5")
        salespeople.assign(self.a, dewi, actor=self.owner)    # the invoice has a credit note: amounts locked
        self.assertEqual(Invoice.objects.get(pk=self.a.pk).salesperson, dewi)
        with self.assertRaises(salespeople.SalespersonError):
            salespeople.save(self.store, name="dewi  ")       # a name is unique whatever its case and spaces
        with self.assertRaises(salespeople.SalespersonError):
            salespeople.save(self.store, name="X", commission_rate="120")

    def test_pages(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-sales-detail") + "?per=barang")
        self.assertContains(page, "Kabel")
        self.assertContains(page, "Laba kotor")
        csv = self.client.get(reverse("merchant-sales-detail") + "?per=pelanggan&format=csv").content.decode()
        self.assertIn("Budi", csv)
        xlsx = self.client.get(reverse("merchant-report-xlsx", args=["penjualan-rinci"]))
        self.assertEqual(xlsx.status_code, 200)
        page = self.client.get(reverse("merchant-salespeople"))
        self.assertContains(page, "Rina")
        self.client.post(reverse("merchant-salespeople"), {"name": "Andi", "commission_rate": "3"})
        self.assertTrue(self.store.salespeople.filter(name="Andi", commission_rate=3).exists())
        form = self.client.get(reverse("merchant-invoice-new") + f"?customer={self.customer.pk}")
        self.assertContains(form, 'name="salesperson"')
        detail = self.client.get(reverse("merchant-invoice-detail", args=[self.a.pk]))
        self.assertContains(detail, "Penjual")
