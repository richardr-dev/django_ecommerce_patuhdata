"""Akrual akhir bulan otomatis: the month-end entries that keep the books on the accrual basis (SAK EP / SAK EMKM)
where a cost is otherwise only booked when it is paid.

* **PPh Final UMKM** (0,5% of the month's turnover, PP 55/2022): owed for the month it was earned, paid by the
  15th of the next. At each month end, ``("pph_final_accrual", "YYYY-MM")`` books Beban PPh final 6990 against Utang
  PPh final 2155 for what is still to deposit (the part a marketplace collected as PPh 22 is already 6990 on its
  payout). Trued up while the month is open: a later sale in the month reverses and books it again. The deposit is
  then a Kas & bank payment on 2155, never on an expense account.
* **Bunga pinjaman**: a loan installment books its interest when paid, so interest that has run to a month end but
  is not paid yet is accrued, ``("loan_interest_accrual", "<loan>:YYYY-MM")`` Beban bunga 8200 / Utang biaya 2310,
  and reversed on the first day of the next month (the payment then books the whole installment as before).

* **Potongan marketplace** on the month's marketplace sales: the cut is booked when the marketplace releases the
  money (income report or API, often next month), so at each month end ``("mp_fee_accrual", "YYYY-MM")`` books the
  estimated cut of sales that have no actual figure yet (``order_profit.unbooked_cut``: no sales-sheet cost, no
  income released by then) as Biaya komisi marketplace 6110 / Utang biaya 2310, reversed the next day
  (``mp_fee_accrual_reversal``), so the actual cut on release is never counted twice. Trued up while the month is
  open (an order file imported late changes it).

All start with ``ACCRUE_FROM``: months before it were booked when paid, and accruing them now would count them twice.
Closed months are never touched. Run daily by ``run_books``."""
from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction

from .adjustments import add_months, month_end
from .ledger import (
    ACCRUED,
    FEE_ACCOUNTS,
    INTEREST,
    PPH_FINAL_EXPENSE,
    PPH_FINAL_PAYABLE,
    LedgerError,
    chart_of_accounts,
    live_entry,
    locked_through,
    money,
    post_entry,
    reverse_entry,
)
from .models import JournalEntry, Loan

ACCRUE_FROM = date(2026, 11, 1)
ZERO = Decimal(0)


def _months(store, through):
    """Month ends from ``ACCRUE_FROM`` (or the books' first entry) to ``through`` that are still open."""
    first = JournalEntry.objects.filter(store=store).order_by("date").values_list("date", flat=True).first()
    if first is None:
        return []
    start = max(ACCRUE_FROM, first.replace(day=1))
    locked = locked_through(store)
    out, day = [], start
    while month_end(day.year, day.month) <= through:
        end = month_end(day.year, day.month)
        if not locked or end > locked:
            out.append(end)
        day = add_months(day, 1)
    return out


def _credit(entry, code):
    return sum((line.credit - line.debit for line in entry.lines.all() if line.account.code == code), ZERO)


def pph_final_due(store, end, profile=None):
    """PPh Final still to deposit for the month ending ``end`` (0 outside PPh Final UMKM)."""
    from apps.tax.services import monthly_tax, tax_profile
    profile = profile or tax_profile(store)
    if profile.pph_regime != "umkm_final":
        return ZERO
    return money(monthly_tax(store, end.year, end.month, profile).pph_to_deposit)


def accrue_pph_final(store, *, through, actor=None):
    """Book (or true up) each open month's PPh Final. Returns the entries posted."""
    from apps.tax.services import tax_profile
    profile, posted = tax_profile(store), []
    for end in _months(store, through):
        key = f"{end:%Y-%m}"
        due = pph_final_due(store, end, profile)
        entry = live_entry(store, "pph_final_accrual", key)
        if entry is not None and _credit(entry, PPH_FINAL_PAYABLE) == due:
            continue
        if entry is None and not due:
            continue
        try:
            with transaction.atomic():
                if entry is not None:
                    reverse_entry(entry, date=end, memo=f"Koreksi akrual PPh final {end:%m/%Y}", actor=actor)
                if due:
                    chart_of_accounts(store)
                    posted.append(post_entry(store, date=end, actor=actor, source=("pph_final_accrual", key),
                        memo=f"Akrual PPh Final UMKM 0,5% {end:%m/%Y}",
                        amounts={PPH_FINAL_EXPENSE: due, PPH_FINAL_PAYABLE: -due}))
        except (IntegrityError, LedgerError):
            continue
    return posted


def interest_accrued(loan, end):
    """Interest that has run on ``loan`` up to ``end`` and was not paid by then: each installment's interest
    spread evenly over the days from the previous due date (or the start) to its own due date."""
    total, previous = ZERO, loan.start_date
    for installment in loan.installments.all():
        period_start, period_end = previous, installment.due_date
        previous = installment.due_date
        if period_start >= end:
            break
        if installment.paid_on and installment.paid_on <= end:
            continue
        days = (period_end - period_start).days
        ran = min((end - period_start).days, days)
        if days > 0 and ran > 0:
            total += installment.interest * ran / days
    return money(total)


def accrue_loan_interest(store, *, through, actor=None):
    """Accrue unpaid loan interest at each open month end, reversed the next day. Returns the entries posted."""
    posted = []
    months = _months(store, through)
    if not months:
        return posted
    for loan in Loan.objects.filter(store=store, start_date__lt=months[-1]).prefetch_related("installments"):
        for end in months:
            key = f"{loan.pk}:{end:%Y-%m}"
            if end <= loan.start_date or live_entry(store, "loan_interest_accrual", key):
                continue
            amount = interest_accrued(loan, end)
            if not amount:
                continue
            try:
                with transaction.atomic():
                    chart_of_accounts(store)
                    entry = post_entry(store, date=end, actor=actor, source=("loan_interest_accrual", key),
                        memo=f"Akrual bunga {loan.lender} {end:%m/%Y}", amounts={INTEREST: amount, ACCRUED: -amount})
                    post_entry(store, date=end + timedelta(days=1), actor=actor,
                        source=("loan_interest_reversal", key), memo=f"Pembalikan akrual bunga {loan.lender} {end:%m/%Y}",
                        amounts={INTEREST: -amount, ACCRUED: amount})
            except (IntegrityError, LedgerError):
                continue
            posted.append(entry)
    return posted


MP_FEE = FEE_ACCOUNTS["commission"]   # 6110 Biaya komisi marketplace


def accrue_marketplace_fees(store, *, through, actor=None):
    """Accrue each open month's estimated marketplace cut not yet booked, reversed the next day; trued up when the
    estimate changes. Returns the entries posted."""
    from apps.channels.order_profit import unbooked_cut
    posted = []
    for end in _months(store, through):
        key = f"{end:%Y-%m}"
        amount, _ = unbooked_cut(store, end.replace(day=1), end)
        entry = live_entry(store, "mp_fee_accrual", key)
        if entry is not None and _credit(entry, ACCRUED) == amount:
            continue
        if entry is None and not amount:
            continue
        try:
            with transaction.atomic():
                if entry is not None:
                    reverse_entry(entry, date=end, memo=f"Koreksi akrual potongan marketplace {end:%m/%Y}", actor=actor)
                    undo = live_entry(store, "mp_fee_accrual_reversal", key)
                    if undo is not None:
                        reverse_entry(undo, date=end + timedelta(days=1), actor=actor,
                            memo=f"Koreksi pembalikan akrual potongan marketplace {end:%m/%Y}")
                if amount:
                    chart_of_accounts(store)
                    posted.append(post_entry(store, date=end, actor=actor, source=("mp_fee_accrual", key),
                        memo=f"Akrual potongan marketplace (perkiraan) {end:%m/%Y}",
                        amounts={MP_FEE: amount, ACCRUED: -amount}))
                    post_entry(store, date=end + timedelta(days=1), actor=actor, source=("mp_fee_accrual_reversal", key),
                        memo=f"Pembalikan akrual potongan marketplace {end:%m/%Y}", amounts={MP_FEE: -amount,
                        ACCRUED: amount})
        except (IntegrityError, LedgerError):
            continue
    return posted


def run(store, *, through, actor=None):
    return (accrue_pph_final(store, through=through, actor=actor) + accrue_loan_interest(store, through=through,
        actor=actor) + accrue_marketplace_fees(store, through=through, actor=actor))


def pph_final_overdue(store, today):
    """Utang PPh final whose deposit date (the 15th of the next month) has passed: the 2155 balance less what was
    accrued for months not yet due."""
    from .ledger import account_balances
    balance = sum((a.balance for a in account_balances(store, end=today) if a.code == PPH_FINAL_PAYABLE), ZERO)
    not_due = ZERO
    for entry in JournalEntry.objects.filter(store=store, source_type="pph_final_accrual", superseded=False,
            date__gte=today - timedelta(days=50)).prefetch_related("lines__account"):
        due_day = add_months(entry.date.replace(day=1), 1).replace(day=15)
        if due_day >= today:
            not_due += _credit(entry, PPH_FINAL_PAYABLE)
    return max(ZERO, balance - not_due)
