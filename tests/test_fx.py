"""Foreign-currency bills: booked at the bill's rate, paid at the day's rate with realised selisih kurs, revalued
at month end and reversed the next day.

Worked example (see ``apps/accounting/fx.py``): USD 1.000 at 15.500 = Rp15.500.000. Pay USD 400 at 16.000: bank
Rp6.400.000, the bill falls by Rp6.200.000, rugi kurs Rp200.000. Month end: USD 600 open at 15.800 → Rp9.480.000 vs
Rp9.300.000 carried, rugi belum terealisasi Rp180.000, reversed the next day. Pay the last USD 600 at 15.000: bank
Rp9.000.000, the last Rp9.300.000 cleared, laba kurs Rp300.000.
"""
import datetime
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base, balance

from apps.accounting import controls, fx
from apps.accounting.ledger import FX_GAIN, FX_LOSS, PAYABLE, live_entry
from apps.accounting.models import Bill, Supplier
from apps.accounting.payables import PayableError, create_bill, pay_bill

D = Decimal


class ForeignBillTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.supplier = Supplier.objects.create(store=self.store, name="Shenzhen Parts")
        self.day = self.today - datetime.timedelta(days=20)
        self.bill = create_bill(self.store, supplier=self.supplier, number="PI-88", lines=[{"description": "Kabel",
            "sku": "KBL", "qty": 100, "unit_price": D(10)}], bill_date=self.day, category="1400", currency="USD",
            rate=D(15_500))

    def test_worked_example(self):
        bill = self.bill
        self.assertEqual((bill.currency, bill.foreign_total, bill.total), ("USD", D(1000), D(15_500_000)))
        self.assertEqual(bill.items.get().unit_price, D(155_000))
        self.assertEqual(balance(self.store, PAYABLE), D(15_500_000))

        first = pay_bill(bill, foreign_amount=D(400), rate=D(16_000), paid_on=self.day + datetime.timedelta(days=2),
            bank_account=self.main)
        self.assertEqual((first.amount, first.fx_difference), (D(6_200_000), D(200_000)))
        lines = {l.account.code: (l.debit, l.credit) for l in live_entry(self.store, "bill_payment", first.pk)
            .lines.select_related("account")}
        self.assertEqual(lines[PAYABLE], (D(6_200_000), 0))
        self.assertEqual(lines[FX_LOSS], (D(200_000), 0))
        self.assertEqual(lines[self.main.account.code], (0, D(6_400_000)))
        bill = Bill.objects.get(pk=bill.pk)
        self.assertEqual((fx.foreign_open(bill), bill.amount_due), (D(600), D(9_300_000)))

        month_end = self.day + datetime.timedelta(days=5)
        made = fx.revalue(self.store, month_end, {"USD": D(15_800)}, actor=self.owner)
        self.assertEqual([r.amount for r in made], [D(180_000)])
        self.assertEqual(fx.revalue(self.store, month_end, {"USD": D(15_800)}), [])        # once per day
        self.assertEqual(balance(self.store, PAYABLE), D(9_300_000))                         # reversed the next day
        self.assertEqual(balance(self.store, FX_LOSS), D(200_000))
        self.assertIsNotNone(live_entry(self.store, "fx_revalue_reversal", made[0].pk))

        last = pay_bill(Bill.objects.get(pk=bill.pk), foreign_amount=D(600), rate=D(15_000),
            paid_on=self.day + datetime.timedelta(days=10), bank_account=self.main)
        self.assertEqual((last.amount, last.fx_difference), (D(9_300_000), D(-300_000)))
        self.assertEqual(balance(self.store, FX_GAIN), D(300_000))
        bill = Bill.objects.get(pk=bill.pk)
        self.assertEqual((bill.status, bill.amount_due), (Bill.STATUS_PAID, 0))
        self.assertEqual(balance(self.store, PAYABLE), 0)
        ledger = controls._balances(self.store)
        self.assertEqual(controls.payable(self.store, self.today, ledger).status, controls.OK)

    def test_refusals(self):
        with self.assertRaises(PayableError):
            pay_bill(self.bill, foreign_amount=D(1001), rate=D(16_000), paid_on=self.today)
        with self.assertRaises(PayableError):
            pay_bill(self.bill, amount=D(1_000_000), paid_on=self.today)            # needs USD and a rate
        with self.assertRaises(PayableError):
            pay_bill(self.bill, foreign_amount=D(100), rate=D(16_000), paid_on=self.today,
                withholding=("pph23_jasa", None))
        with self.assertRaises(PayableError):
            create_bill(self.store, supplier=self.supplier, lines=[{"description": "x", "qty": 1,
                "unit_price": D(5)}], bill_date=self.today, currency="USD")          # no rate
        with self.assertRaises(fx.FxError):
            fx.parse_rate("0")
        self.assertEqual(fx.parse_rate("16.250"), D(16250))
        self.assertEqual(fx.parse_rate("16.250,50"), D("16250.50"))
        self.assertEqual(fx.parse_rate("15500.25"), D("15500.25"))

    def test_pages(self):
        new = self.client.post(reverse("merchant-bill-new"), {"supplier_id": self.supplier.pk, "number": "PI-90",
            "bill_date": self.today.isoformat(), "currency": "CNY", "rate": "2.250", "category": "1400",
            "description[]": ["Lampu"], "qty[]": ["10"], "unit_price[]": ["12,50"], "sku[]": [""], "tax": "",
            "idem": "fx-1"})
        self.assertEqual(new.status_code, 302)
        bill = Bill.objects.get(number="PI-90")
        self.assertEqual((bill.currency, bill.foreign_total, bill.total), ("CNY", D("125.00"), D(281_250)))
        page = self.client.get(reverse("merchant-bill-detail", args=[bill.pk]))
        self.assertContains(page, 'name="foreign_amount"')
        paid = self.client.post(reverse("merchant-bill-detail", args=[bill.pk]), {"action": "pay",
            "foreign_amount": "125", "rate": "2.300", "paid_on": self.today.isoformat(), "method": "transfer",
            "idem": "fx-2"})
        self.assertEqual(paid.status_code, 302)
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.STATUS_PAID)
        self.assertEqual(bill.payments.get().fx_difference, D(6_250))
        overview = self.client.get(reverse("merchant-fx"))
        self.assertContains(overview, "PI-88")
