"""Piutang usaha (1250) and Utang usaha (2300) are control accounts: only their own documents post to them, so the
customer and supplier lists always add up to the general ledger, and a check names any invoice or bill that is off.

Worked example: a bill of 1.000.000 + PPN 110.000 = 1.110.000, paid 500.000 → Utang usaha 610.000 in the books and
610.000 left on the bill; the per-bill check is clean. The same 500.000 put on Utang usaha by a manual journal is
refused, because it would leave the bill at 610.000 and the books at 110.000.
"""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import adjustments, bank, controls
from apps.accounting.adjustments import AdjustmentError
from apps.accounting.ledger import (
    CONTROL_ACCOUNTS,
    PAYABLE,
    RECEIVABLE,
    LedgerError,
    account_balances,
    chart_of_accounts,
    post_entry,
    post_journal,
)
from apps.accounting.models import Bill, JournalEntry, Supplier
from apps.accounting.payables import create_bill, pay_bill

D = Decimal


def balance(store, code):
    return {a.code: a.balance for a in account_balances(store)}.get(code, D(0))


class ControlAccountTests(Base):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(store=self.store, name="PT Pemasok")
        self.bill = create_bill(self.store, supplier=self.supplier, number="B-1", bill_date=self.today,
            lines=[{"description": "Jasa", "qty": 1, "unit_price": D(1_000_000)}], tax=D(110_000), category="6300")

    def checks(self):
        return {c.key: c for c in controls.run_checks(self.store, self.today)}

    def test_the_chart_is_there_from_the_first_day(self):
        accounts = chart_of_accounts(self.store)
        self.assertEqual((accounts[RECEIVABLE].name, accounts[PAYABLE].name), ("Piutang usaha", "Utang usaha"))
        self.assertEqual(set(CONTROL_ACCOUNTS), {RECEIVABLE, PAYABLE, "1350"})  # + Uang muka pembelian

    def test_the_worked_example(self):
        pay_bill(self.bill, amount=D(500_000), paid_on=self.today)
        self.assertEqual(balance(self.store, PAYABLE), D(610_000))
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.amount_due, D(610_000))
        found = self.checks()
        self.assertEqual((found["bill_open_balance"].status, found["payable"].status), ("ok", "ok"))
        with self.assertRaisesMessage(LedgerError, "Utang usaha (2300) hanya bergerak lewat dokumennya"):
            post_journal(self.store, date=self.today, memo="Bayar", lines=[(PAYABLE, 500_000, 0), ("1100", 0, 500_000)])

    def test_a_person_cannot_post_to_piutang_or_utang_anywhere(self):
        with self.assertRaises(LedgerError):
            post_journal(self.store, date=self.today, memo="x", lines=[(RECEIVABLE, 1, 0), ("3100", 0, 1)])
        with self.assertRaisesMessage(bank.BankError, "Piutang usaha (1250)"):
            bank.record_cash_transaction(self.store, kind="receive", bank_account=self.main, date=self.today,
                lines=[(RECEIVABLE, "Pelunasan", D(100_000))])
        with self.assertRaises(AdjustmentError):
            adjustments.add_template(self.store, kind="recurring", name="Sewa", debit_code="6300",
                credit_code=PAYABLE, amount=D(1_000), first_date=self.today, frequency="monthly")
        with self.assertRaises(AdjustmentError):
            adjustments.add_prepaid(self.store, name="Asuransi", start_date=self.today, months=12, total=D(1_200_000),
                expense_code="6300", paid_from_code=PAYABLE)
        self.assertFalse(JournalEntry.objects.filter(store=self.store, source_type="journal").exists())

    def test_an_opening_total_not_itemised_is_settled_through_kas_and_bank_up_to_what_is_left(self):
        from apps.accounting import opening
        opening.post_opening(self.store, date=self.today, receivable=1_000_000, payable=400_000)
        receive = {"kind": "receive", "bank_account": self.main, "date": self.today}
        bank.record_cash_transaction(self.store, lines=[(RECEIVABLE, "Piutang awal Budi", D(800_000))], **receive)
        with self.assertRaisesMessage(bank.BankError, "Melebihi saldo awal yang belum dirinci (200.000)"):
            bank.record_cash_transaction(self.store, lines=[(RECEIVABLE, "Piutang awal", D(300_000))], **receive)
        with self.assertRaises(bank.BankError):     # money in never lowers Utang usaha
            bank.record_cash_transaction(self.store, lines=[(PAYABLE, "x", D(100_000))], **receive)
        # The bill of setUp (1.110.000) is itemised; only the 400.000 opening total may be paid here.
        bank.record_cash_transaction(self.store, kind="spend", bank_account=self.main, date=self.today,
            lines=[(PAYABLE, "Utang awal", D(400_000))])
        self.assertEqual(opening.unitemised(self.store, PAYABLE), D(0))

    def test_the_journal_form_says_why_and_books_nothing(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-journal-new"))
        self.assertNotContains(page, 'value="1250"')
        response = self.client.post(reverse("merchant-journal-new"), {"date": self.today.isoformat(), "memo": "Koreksi",
            "account[]": [RECEIVABLE, "3100"], "debit[]": ["50000", ""], "credit[]": ["", "50000"]}, follow=True)
        self.assertContains(response, "Piutang usaha (1250) hanya bergerak lewat dokumennya")
        self.assertFalse(JournalEntry.objects.filter(store=self.store, source_type="journal").exists())

    def test_a_bill_off_from_its_ledger_is_named(self):
        pay_bill(self.bill, amount=D(500_000), paid_on=self.today)
        Bill.objects.filter(pk=self.bill.pk).update(total=D(1_200_000))   # changed after it was posted
        check = self.checks()["bill_open_balance"]
        self.assertEqual(check.status, "warn")
        self.assertIn("PT Pemasok B-1", check.items[0])

    def test_a_poster_bug_still_shows_on_the_checks(self):
        post_entry(self.store, date=self.today, memo="bug", source=("bug", 1), amounts={PAYABLE: 10_000, "6300": -10_000})
        self.assertEqual(self.checks()["payable"].status, "warn")
