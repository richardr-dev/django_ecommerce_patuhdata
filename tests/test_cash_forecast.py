"""Proyeksi kas: thirteen weeks from today's cash, receivables, bills, payroll, loans and tax.

Worked example: Rp5.000.000 in the bank; Budi owes an invoice of Rp222.000 (2 × 100.000 + PPN 11%) due in 10 days
and one of Rp111.000 already 10 days late; a supplier bill of Rp6.000.000 is due in 3 days. Week 1 gets the late
invoice and (when the bill falls in it) the bill; the PPN of the month's sales is paid by the end of next
month; the bill takes the balance below zero, which Beranda reports.
"""
import datetime
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import bank, cash_forecast
from apps.accounting.models import Supplier
from apps.accounting.payables import create_bill
from apps.accounting.todo import todo_items

D = Decimal


class CashForecastTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        bank.record_cash_transaction(self.store, kind="receive", bank_account=self.main, date=self.today,
            lines=[("3100", "Setoran modal", D(5_000_000))])
        self.invoice(kabel=2, due_days=10)
        self.invoice(kabel=1, days_ago=40, due_days=30)
        supplier = Supplier.objects.create(store=self.store, name="Pabrik")
        create_bill(self.store, supplier=supplier, number="B-1", lines=[{"description": "Barang", "qty": 1,
            "unit_price": D(6_000_000)}], bill_date=self.today, due_date=self.today + datetime.timedelta(days=3),
            category="6900")

    def week_of(self, data, day):
        return next(w for w in data["weeks"] if w.start <= max(day, self.today) <= w.end)

    def test_worked_example(self):
        data = cash_forecast.build(self.store, self.today)
        self.assertEqual(data["opening"], D(5_000_000))
        self.assertEqual(len(data["weeks"]), 13)
        self.assertEqual(data["overdue_in"], D(111_000))
        self.assertEqual(data["total_in"], D(333_000))
        bills = sum((w.money_out["bill"] for w in data["weeks"]), D(0))
        taxes = sum((w.money_out["tax"] for w in data["weeks"]), D(0))
        self.assertEqual(bills, D(6_000_000))
        self.assertGreater(taxes, 0)                  # PKP: the month's PPN keluaran is paid next month
        self.assertEqual(data["total_out"], bills + taxes)
        self.assertEqual(data["closing"], D(5_000_000) + D(333_000) - bills - taxes)
        late_week = data["weeks"][0]
        self.assertEqual(late_week.money_in["invoice"] >= D(111_000), True)
        bill_week = self.week_of(data, self.today + datetime.timedelta(days=3))
        self.assertEqual(bill_week.money_out["bill"], D(6_000_000))
        self.assertIsNotNone(data["short"])
        self.assertLessEqual(data["short"].start, bill_week.start)
        # every week starts where the one before ended
        for before, after in zip(data["weeks"], data["weeks"][1:]):
            self.assertEqual(before.closing, after.opening)

    def test_beranda_warns_and_the_page_shows_the_documents(self):
        labels = [item["label"] for item in todo_items(self.store, self.today, self.owner)]
        self.assertTrue(any("kas diperkirakan minus" in label for label in labels), labels)
        page = self.client.get(reverse("merchant-cash-forecast"))
        self.assertContains(page, "Proyeksi kas 13 minggu")
        self.assertContains(page, "B-1 · Pabrik")
        self.assertContains(page, "terlambat")
