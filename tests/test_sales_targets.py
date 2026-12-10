"""Target penjualan per penjual, against the net sales of the commission report.

Worked example (the one in test_salespeople): Rina's net sales this month are 225.000 (270.000 less a 45.000 return).
Her target of 300.000 → tercapai 75.0%, kurang 75.000. Dedi has a target of 100.000 and sold nothing → 0%, and he
is listed although he has no sales. Totals: 225.000 of 400.000 = 56.3%.
"""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.tax import salespeople
from apps.tax.credit_notes import create_credit_note
from apps.tax.models import SalesTarget
from apps.tax.sales import create_sales_invoice

D = Decimal


class SalesTargetTests(Base):
    def setUp(self):
        super().setUp()
        # The invoices and return of test_salespeople's worked example.
        self.rina = salespeople.save(self.store, name="Rina", commission_rate="2", actor=self.owner)
        self.customer.salesperson = self.rina
        self.customer.save(update_fields=["salesperson"])
        a = create_sales_invoice(self.store, buyer_name="Budi", customer=self.customer, on_credit=True,
            discount=D(30_000), issued_on=self.today, lines=[
                {"product": self.kabel, "qty": 2, "unit_price": D(100_000)},
                {"product": self.lampu, "qty": 2, "unit_price": D(50_000)}])
        create_sales_invoice(self.store, buyer_name="Tamu", on_credit=True, issued_on=self.today,
            lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}])
        create_credit_note(a, issued_on=self.today, lines=[{"item": a.items.get(product=self.lampu),
            "description": "Lampu", "quantity": 1, "unit_price": D(45_000), "restock": True}])
        self.dedi = salespeople.save(self.store, name="Dedi", actor=self.owner)
        self.month = self.today.replace(day=1)

    def test_worked_example(self):
        changed = salespeople.set_targets(self.store, self.month, {str(self.rina.pk): "300.000",
            str(self.dedi.pk): "Rp 100.000"}, actor=self.owner)
        self.assertEqual(changed, 2)
        report = salespeople.commission(self.store, self.month, self.today, basis="faktur")
        rows = {r["name"]: r for r in report["rows"]}
        rina, dedi = rows["Rina"], rows["Dedi"]
        self.assertEqual((rina["net"], rina["target"], rina["achieved"], rina["short"]),
            (D(225_000), D(300_000), D("75.0"), D(75_000)))
        self.assertEqual((dedi["net"], dedi["achieved"], dedi["short"]), (D(0), D("0.0"), D(100_000)))
        totals = report["totals"]
        self.assertEqual((totals["target"], totals["achieved"], totals["short"]), (D(400_000), D("56.3"), D(175_000)))
        self.assertTrue(report["has_targets"])
        # Next month's target is not this month's.
        next_month = (self.month.replace(day=28) + timedelta(days=5)).replace(day=1)
        salespeople.set_targets(self.store, next_month, {str(self.rina.pk): "999.000"})
        again = salespeople.commission(self.store, self.month, self.today)
        self.assertEqual(next(r for r in again["rows"] if r["name"] == "Rina")["target"], D(300_000))

    def test_saving_is_all_or_nothing_and_empty_removes(self):
        with self.assertRaisesMessage(salespeople.SalespersonError, "Dedi"):
            salespeople.set_targets(self.store, self.month, {str(self.rina.pk): "300000", str(self.dedi.pk): "abc"})
        self.assertFalse(SalesTarget.objects.exists())
        with self.assertRaisesMessage(salespeople.SalespersonError, "minus"):
            salespeople.set_targets(self.store, self.month, {str(self.rina.pk): "-5"})
        salespeople.set_targets(self.store, self.month, {str(self.rina.pk): "300000"})
        self.assertEqual(salespeople.set_targets(self.store, self.month, {str(self.rina.pk): "300.000"}), 0)
        salespeople.set_targets(self.store, self.month, {str(self.rina.pk): ""})
        self.assertFalse(SalesTarget.objects.exists())
        report = salespeople.commission(self.store, self.month, self.today)
        self.assertFalse(report["has_targets"])
        self.assertIsNone(next(r for r in report["rows"] if r["name"] == "Rina")["target"])

    def test_the_page(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-salespeople")
        response = self.client.post(url, {"action": "targets", "bulan": f"{self.month:%Y-%m}",
            f"target_{self.rina.pk}": "300000"})
        self.assertEqual(response.status_code, 302)
        page = self.client.get(url + "?dasar=faktur")
        self.assertContains(page, "Target bulanan")
        self.assertContains(page, "75,0%")      # Indonesian decimal comma
        self.assertContains(page, 'value="300000"')
        csv = self.client.get(url + "?format=csv&dasar=faktur").content.decode()
        self.assertIn("Tercapai %", csv)
