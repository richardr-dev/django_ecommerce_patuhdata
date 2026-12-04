"""Month-end accruals (accounting/period_accruals.py): PPh Final UMKM is an expense of the month the turnover was
earned, not of the month it is deposited, and loan interest that has run to a month end is an expense of that month
even when the installment is paid later.

Worked example, PPh Final: sales Rp10.000.000 on 10 Nov, the 30 Nov accrual is Rp50.000 (0,5%); a sale of
Rp2.000.000 on 20 Nov found later trues it up to Rp60.000. Paid on 15 Dec against 2155.

Worked example, interest: Rp12.000.000 flat at 12% a year for 12 months from 15 Nov, Rp120.000 interest per
installment. 30 Nov: 15 of the 30 days ran, Rp60.000 accrued (reversed 1 Dec). 31 Dec: the first installment was paid
on 15 Dec, 16 of the next 31 days ran, Rp61.935,48 accrued. Beban bunga: November Rp60.000, December Rp121.935,48."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounting import controls, loans, period_accruals
from apps.accounting.ledger import (
    CASH,
    INTEREST,
    PPH_FINAL_EXPENSE,
    PPH_FINAL_PAYABLE,
    SALES,
    account_balances,
    post_entry,
)
from apps.accounting.models import JournalEntry, LedgerLock
from apps.shops.models import Store
from apps.tax.models import TaxProfile

D = Decimal


class Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("akrual")
        self.store = Store.objects.create(owner=self.owner, name="CV Akrual", slug="cv-akrual")
        TaxProfile.objects.create(store=self.store, legal_name="CV Akrual", taxpayer_type="company",
            pph_regime="umkm_final")

    def sale(self, day, amount):
        post_entry(self.store, date=day, memo="jual", amounts={CASH: amount, SALES: -amount},
            source=("t", f"{day}:{amount}"))

    def balance(self, code, start, end):
        return sum((a.balance for a in account_balances(self.store, start=start, end=end, exclude_closing=True)
            if a.code == code), D(0))


class PphFinalTests(Base):
    def test_the_tax_is_an_expense_of_the_month_it_was_earned(self):
        self.sale(date(2026, 11, 10), 10_000_000)
        period_accruals.run(self.store, through=date(2026, 11, 30))
        self.assertEqual(self.balance(PPH_FINAL_EXPENSE, date(2026, 11, 1), date(2026, 11, 30)), D(50_000))
        self.assertEqual(self.balance(PPH_FINAL_PAYABLE, None, date(2026, 11, 30)), D(50_000))
        self.assertEqual(period_accruals.run(self.store, through=date(2026, 11, 30)), [])   # nothing twice

    def test_a_later_sale_in_the_month_trues_it_up(self):
        self.sale(date(2026, 11, 10), 10_000_000)
        period_accruals.run(self.store, through=date(2026, 11, 30))
        self.sale(date(2026, 11, 20), 2_000_000)
        period_accruals.run(self.store, through=date(2026, 11, 30))
        self.assertEqual(self.balance(PPH_FINAL_EXPENSE, date(2026, 11, 1), date(2026, 11, 30)), D(60_000))
        self.assertEqual(JournalEntry.objects.filter(source_type="pph_final_accrual", superseded=False).count(), 1)

    def test_months_before_the_start_and_closed_months_are_left_alone(self):
        self.sale(date(2026, 10, 10), 10_000_000)      # paid the old way: never accrued now
        self.sale(date(2026, 11, 10), 10_000_000)
        LedgerLock.objects.create(store=self.store, locked_through=date(2026, 11, 30))
        period_accruals.run(self.store, through=date(2026, 11, 30))
        self.assertFalse(JournalEntry.objects.filter(source_type="pph_final_accrual").exists())

    def test_not_under_pph_final_nothing_is_accrued(self):
        TaxProfile.objects.filter(store=self.store).update(pph_regime="general")
        self.sale(date(2026, 11, 10), 10_000_000)
        self.assertEqual(period_accruals.run(self.store, through=date(2026, 11, 30)), [])

    def test_the_check_warns_after_the_15th_until_it_is_deposited(self):
        self.sale(date(2026, 11, 10), 10_000_000)
        period_accruals.run(self.store, through=date(2026, 11, 30))

        def check(today):
            return next(c for c in controls.run_checks(self.store, today) if c.key == "pph_final")

        self.assertEqual(check(date(2026, 12, 10)).status, controls.OK)
        self.assertEqual(check(date(2026, 12, 16)).status, controls.WARN)
        post_entry(self.store, date=date(2026, 12, 15), memo="setor PPh final",
            amounts={PPH_FINAL_PAYABLE: 50_000, CASH: -50_000}, source=("t", "setor"))
        self.assertFalse([c for c in controls.run_checks(self.store, date(2026, 12, 16)) if c.key == "pph_final"])


class LoanInterestTests(Base):
    def test_interest_that_ran_is_accrued_and_reversed(self):
        loan = loans.create_loan(self.store, lender="Bank BCA", principal=12_000_000, annual_rate=12, term_months=12,
            start_date=date(2026, 11, 15), received_into_code=CASH, method="flat")
        period_accruals.accrue_loan_interest(self.store, through=date(2026, 11, 30))
        self.assertEqual(self.balance(INTEREST, date(2026, 11, 1), date(2026, 11, 30)), D(60_000))
        loans.pay_installment(loan.installments.get(number=1), paid_on=date(2026, 12, 15), paid_from_code=CASH)
        period_accruals.accrue_loan_interest(self.store, through=date(2026, 12, 31))
        self.assertEqual(self.balance(INTEREST, date(2026, 12, 1), date(2026, 12, 31)), D("121935.48"))
        self.assertEqual(self.balance("2310", None, date(2027, 1, 1)), D(0))        # reversed on day one
        self.assertEqual(period_accruals.accrue_loan_interest(self.store, through=date(2026, 12, 31)), [])

    def test_an_unpaid_installment_keeps_its_whole_interest_in_its_month(self):
        loans.create_loan(self.store, lender="Koperasi", principal=12_000_000, annual_rate=12, term_months=12,
            start_date=date(2026, 11, 1), received_into_code=CASH, method="flat")
        period_accruals.accrue_loan_interest(self.store, through=date(2026, 12, 31))
        # 30 Nov: 29 of 30 days, Rp116.000. 31 Dec: the 1 Dec installment still unpaid (Rp120.000) + 30 of 31 days
        # of the next (Rp116.129,03) = Rp236.129,03, less November's Rp116.000 reversed on 1 Dec.
        self.assertEqual(self.balance(INTEREST, date(2026, 11, 1), date(2026, 11, 30)), D(116_000))
        self.assertEqual(self.balance(INTEREST, date(2026, 12, 1), date(2026, 12, 31)), D("120129.03"))
