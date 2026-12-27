"""Semua perusahaan: one screen for a bookkeeper or tax consultant who keeps the books of many companies.

For every company the person may read the books of (``books.view``), what needs their hand this month: cash,
receivables past due, supplier bills due within 7 days or late, bank lines not matched, tax duties overdue or due
within 7 days, and how far the books are closed. The checks (``controls.run_checks``) are heavier, so the page asks
for them per company afterwards (htmx). Reads only; every link opens that company's own page with ``?store=``.
"""
import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from apps.shops import permissions
from apps.shops.models import Store

ZERO = Decimal(0)


def companies(user):
    from apps.shops import sites
    stores = (Store.objects.filter(owner=user) | Store.objects.filter(staff_members__user=user)).distinct()
    # The auditor (accountant) is read-only and reads every viewer page, so it counts as reading the books.
    # Someone limited to some locations of a company never sees its company-wide figures (``shops/sites.py``).
    return [store for store in stores.order_by("name") if (permissions.can(user, store, "books.view")
        or permissions.role_of(user, store) == "accountant") and not sites.limited(user, store)]


@dataclass
class Row:
    store: Store
    cash: Decimal = ZERO
    late_invoices: int = 0
    late_receivable: Decimal = ZERO
    bills_due: int = 0
    bills_amount: Decimal = ZERO
    unmatched: int = 0
    tax_late: int = 0
    tax_soon: int = 0
    duty_late: int = 0
    next_tax: dict | None = None
    locked_through: datetime.date | None = None
    last_month_closed: bool = False
    full_books: bool = True
    attention: list = field(default_factory=list)

    @property
    def score(self):
        """Higher first on the page: what is late weighs most."""
        return ((self.tax_late + self.duty_late) * 100 + self.late_invoices * 3 + self.bills_due * 3 + self.unmatched
            + (0 if self.last_month_closed else 5))


def row(store, today):
    from apps.billing.modules import full_books
    from apps.tax import tax_calendar
    from apps.tax.models import Invoice

    from .bank import balances, bank_accounts
    from .models import BankStatementLine, Bill, LedgerLock
    out = Row(store=store, full_books=full_books(store))
    out.cash = sum(balances(store, bank_accounts(store)).values(), ZERO)
    late = Invoice.objects.filter(store=store, due_date__lt=today, status__in=[Invoice.STATUS_ISSUED,
        Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE]).prefetch_related("payments", "credit_notes")
    out.late_invoices = len(late)
    out.late_receivable = sum((i.amount_due for i in late), ZERO)
    bills = Bill.objects.filter(store=store, due_date__lte=today + datetime.timedelta(days=7),
        status__in=[Bill.STATUS_OPEN, Bill.STATUS_PARTIAL, Bill.STATUS_OVERDUE])
    out.bills_due = len(bills)
    out.bills_amount = sum((b.amount_due for b in bills), ZERO)
    out.unmatched = BankStatementLine.objects.filter(store=store, status=BankStatementLine.UNMATCHED).count()
    duties = tax_calendar.attention(store, today)
    out.tax_late = sum(1 for d in duties if d["status"] == "overdue")
    out.tax_soon = sum(1 for d in duties if d["status"] == "soon")
    from apps.tax import compliance
    out.duty_late = sum(1 for d in compliance.attention(store, today) if d["status"] == "overdue")
    out.next_tax = min(duties, key=lambda d: d["due"]) if duties else None
    lock = LedgerLock.objects.filter(store=store).first()
    out.locked_through = lock.locked_through if lock else None
    last_month_end = today.replace(day=1) - datetime.timedelta(days=1)
    out.last_month_closed = bool(lock and lock.locked_through >= last_month_end)
    if out.tax_late:
        out.attention.append(f"{out.tax_late} kewajiban pajak terlambat")
    if out.duty_late:
        out.attention.append(f"{out.duty_late} kewajiban perusahaan terlambat")
    if out.late_invoices:
        out.attention.append(f"{out.late_invoices} invoice lewat jatuh tempo")
    if out.bills_due:
        out.attention.append(f"{out.bills_due} tagihan jatuh tempo ≤ 7 hari")
    if out.unmatched:
        out.attention.append(f"{out.unmatched} mutasi bank belum dicocokkan")
    if not out.last_month_closed:
        out.attention.append(f"buku {last_month_end:%m/%Y} belum ditutup")
    return out


def build(user, today):
    rows = sorted((row(store, today) for store in companies(user)), key=lambda r: (-r.score, r.store.name))
    return {"rows": rows, "today": today,
        "totals": {"companies": len(rows), "tax_late": sum(r.tax_late for r in rows),
            "late_receivable": sum((r.late_receivable for r in rows), ZERO),
            "unmatched": sum(r.unmatched for r in rows),
            "open_month": sum(1 for r in rows if not r.last_month_closed)}}


def checks(store, today):
    """``{"fail": n, "warn": n, "worst": [titles]}`` from the books checks."""
    from . import controls
    results = controls.run_checks(store, today)
    bad = [r for r in results if r.status in (controls.FAIL, controls.ERROR)]
    warn = [r for r in results if r.status == controls.WARN]
    return {"fail": len(bad), "warn": len(warn), "worst": [r.title for r in (bad + warn)[:3]]}



