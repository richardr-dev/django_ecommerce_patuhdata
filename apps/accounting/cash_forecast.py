"""Proyeksi kas: will there be cash on the 25th? Thirteen weeks ahead, from what the books already know.

Starting point: today's ledger balance of every money account (Kas & bank). Then, week by week (Monday to Sunday):

money in
  * open sales invoices by due date (no due date: issue date); anything already overdue lands in this week and is
    shown apart, because late money may come later still;
  * what marketplaces still hold (1300 Piutang marketplace) in week 2: payouts usually come within two weeks;
  * active recurring invoices on each run in the horizon, paid ``due_days`` later (before PPN: an estimate).

  * a giro still waiting, on its own due date; the invoice part it covers is not counted a second time.

money out
  * open supplier bills by due date (overdue: this week);
  * payroll: a posted, unpaid run now; then the last run's take-home pay on each month end and its BPJS on the 10th;
  * loan installments not yet paid by due date (overdue: this week);
  * tax duties from the tax calendar with an amount, not yet done, by due date.

Nothing is written. Each line names its source so a person can check it; the forecast is only as good as the due
dates in the books, and the page says so.
"""
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import Sum

ZERO = Decimal(0)
WEEKS = 13
IN_KINDS = {"invoice": "Piutang pelanggan", "giro": "Giro diterima", "marketplace": "Dana marketplace belum cair",
    "recurring": "Invoice berulang"}
OUT_KINDS = {"bill": "Tagihan supplier", "giro": "Giro keluar", "payroll": "Gaji", "bpjs": "BPJS", "loan": "Angsuran pinjaman",
    "tax": "Pajak"}


@dataclass
class Week:
    start: datetime.date
    end: datetime.date
    opening: Decimal = ZERO
    money_in: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    money_out: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    items: list = field(default_factory=list)

    @property
    def total_in(self):
        return sum(self.money_in.values(), ZERO)

    @property
    def total_out(self):
        return sum(self.money_out.values(), ZERO)

    @property
    def closing(self):
        return self.opening + self.total_in - self.total_out


def _monday(day):
    return day - datetime.timedelta(days=day.weekday())


def _month_ends(start, end):
    day = start.replace(day=1)
    while day <= end:
        nxt = (day.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        last = nxt - datetime.timedelta(days=1)
        if start <= last <= end:
            yield last
        day = nxt


def build(store, today=None, *, weeks=WEEKS, duties=None):
    """``duties``: tax duties already worked out on this page, ``{(year, month): obligations}`` (Beranda)."""
    from django.urls import reverse
    from django.utils import timezone

    from .bank import balances, bank_accounts
    today = today or timezone.localdate()
    first = _monday(today)
    horizon = first + datetime.timedelta(days=7 * weeks - 1)
    rows = [Week(first + datetime.timedelta(days=7 * n), first + datetime.timedelta(days=7 * n + 6))
        for n in range(weeks)]
    accounts = bank_accounts(store)
    cash = balances(store, accounts)
    overdue = {"in": ZERO, "out": ZERO}

    def put(day, side, kind, amount, label, url=""):
        amount = Decimal(amount or 0)
        if amount <= 0 or day > horizon:
            return
        late = day < today
        if late:
            overdue[side] += amount
        week = rows[0] if day < first else rows[(day - first).days // 7]
        (week.money_in if side == "in" else week.money_out)[kind] += amount
        week.items.append({"date": day, "side": side, "kind": kind, "amount": amount, "label": label, "url": url,
            "late": late})

    for item in _invoices(store):
        put(item[0], "in", "invoice", *item[1:])
    held = _marketplace_held(store)
    if held > 0:
        put(today + datetime.timedelta(days=7), "in", "marketplace", held, "Saldo Piutang marketplace (1300)")
    for giro in _giros(store):
        put(giro.due_date, "in" if giro.direction == "in" else "out", "giro", giro.amount,
            f"{giro.label} · {giro.party_name}", reverse("merchant-giro", args=[giro.pk]))
    for item in _recurring(store, today, horizon):
        put(item[0], "in", "recurring", *item[1:])
    for item in _bills(store):
        put(item[0], "out", "bill", *item[1:])
    for day, kind, amount, label in _payroll(store, today, horizon):
        put(day, "out", kind, amount, label)
    for item in _loans(store):
        put(item[0], "out", "loan", *item[1:])
    for item in _taxes(store, today, horizon, duties or {}):
        put(item[0], "out", "tax", *item[1:])

    running = sum(cash.values(), ZERO)
    for week in rows:
        week.opening = running
        week.items.sort(key=lambda i: (i["date"], i["side"]))
        running = week.closing
    lowest = min(rows, key=lambda w: w.closing)
    short = next((w for w in rows if w.closing < 0), None)
    return {"today": today, "accounts": [(a, cash[a.id]) for a in accounts], "opening": sum(cash.values(), ZERO),
        "weeks": rows, "lowest": lowest, "short": short, "overdue_in": overdue["in"], "overdue_out": overdue["out"],
        "total_in": sum((w.total_in for w in rows), ZERO), "total_out": sum((w.total_out for w in rows), ZERO),
        "closing": rows[-1].closing, "in_kinds": IN_KINDS, "out_kinds": OUT_KINDS}


def _giros(store):
    from apps.tax.giro import waiting
    return waiting(store)


def _promised(store, field):
    """What waiting giros already cover, per invoice or bill: those lines carry the giro's date instead."""
    from apps.tax.models import Giro, GiroLine
    return dict(GiroLine.objects.filter(giro__store=store, giro__status=Giro.OPEN, **{f"{field}__isnull": False})
        .order_by().values_list(field).annotate(Sum("amount")))


def _invoices(store):
    from django.urls import reverse

    from apps.tax.models import CreditNote, Invoice, InvoicePayment
    invoices = Invoice.objects.filter(store=store, status__in=[Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL,
        Invoice.STATUS_OVERDUE])
    # ``Invoice.amount_due`` summed in the database: Beranda asks this on every visit, for every open invoice.
    ids = invoices.order_by().values("pk")
    paid = dict(InvoicePayment.objects.filter(invoice__in=ids).order_by().values_list("invoice").annotate(Sum("amount")))
    credited = dict(CreditNote.objects.filter(invoice__in=ids).exclude(status=CreditNote.STATUS_VOID).order_by()
        .values_list("invoice").annotate(Sum("applied")))
    promised = _promised(store, "invoice")
    for pk, total, due_date, issued_on, number, buyer in invoices.values_list(
            "pk", "total", "due_date", "issued_on", "number", "buyer_name"):
        due = total - paid.get(pk, ZERO) - credited.get(pk, ZERO) - promised.get(pk, ZERO)
        if due > 0:
            yield due_date or issued_on, due, f"{number} · {buyer}", reverse("merchant-invoice-detail", args=[pk])


def _marketplace_held(store):
    from .ledger import MARKETPLACE
    from .models import JournalLine
    sums = JournalLine.objects.filter(entry__store=store, account__code=MARKETPLACE).aggregate(
        d=Sum("debit", default=ZERO), c=Sum("credit", default=ZERO))
    return sums["d"] - sums["c"]


def _recurring(store, today, horizon):
    from django.urls import reverse

    from apps.tax.models import RecurringInvoice
    from apps.tax.recurring import advance
    for plan in RecurringInvoice.objects.filter(store=store, is_active=True).prefetch_related("items"):
        amount = sum((i.quantity * i.unit_price for i in plan.items.all()), ZERO) - plan.discount + plan.shipping
        run, guard = plan.next_run, 0
        while run <= horizon and guard < 60 and amount > 0:
            if plan.end_date and run > plan.end_date:
                break
            paid = max(run, today) + datetime.timedelta(days=plan.due_days)
            yield (paid, amount, f"{plan.name} (berulang, perkiraan)", reverse("merchant-recurring"))
            run, guard = advance(run, plan.interval), guard + 1


def _bills(store):
    from django.urls import reverse

    from .models import Bill
    promised = _promised(store, "bill")
    for bill in Bill.objects.filter(store=store, status__in=[Bill.STATUS_OPEN, Bill.STATUS_PARTIAL,
            Bill.STATUS_OVERDUE]).select_related("supplier"):
        due = bill.amount_due - promised.get(bill.pk, ZERO)
        if due > 0:
            yield (bill.due_date or bill.bill_date, due, f"{bill.number or 'Tagihan'} · {bill.supplier.name}",
                reverse("merchant-bill-detail", args=[bill.pk]))


def _payroll(store, today, horizon):
    from .models import PayrollRun
    unpaid = PayrollRun.objects.filter(store=store, status=PayrollRun.POSTED).order_by("period")
    for run in unpaid:
        yield today, "payroll", run.net, f"Gaji {run.period:%m/%Y} sudah diposting, belum dibayar"
        if not run.bpjs_paid_on:
            yield today, "bpjs", _bpjs(run), f"BPJS {run.period:%m/%Y}"
    last = PayrollRun.objects.filter(store=store, status__in=[PayrollRun.POSTED, PayrollRun.PAID]).order_by(
        "-period").prefetch_related("lines").first()
    if last is None:
        return
    after = (last.period.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)   # the month after the last run
    for end in _month_ends(max(after, today.replace(day=1)), horizon):
        if end < today:
            continue
        yield end, "payroll", last.net, f"Gaji {end:%m/%Y} (seperti {last.period:%m/%Y})"
        bpjs_day = end + datetime.timedelta(days=10)
        yield bpjs_day, "bpjs", _bpjs(last), f"BPJS {end:%m/%Y} (seperti {last.period:%m/%Y})"


def _bpjs(run):
    return run.bpjs_total


def _loans(store):
    from django.urls import reverse

    from .models import LoanInstallment
    for row in LoanInstallment.objects.filter(loan__store=store, loan__status="active", paid_on__isnull=True
            ).select_related("loan"):
        yield (row.due_date, row.amount, f"Angsuran {row.number} · {row.loan.lender}",
            reverse("merchant-loans"))


def _taxes(store, today, horizon, known):
    from apps.tax import tax_calendar
    seen = set()
    year, month = today.year, today.month
    for _ in range(4):
        rows = known.get((year, month))
        for duty in tax_calendar.obligations(store, year, month, today) if rows is None else rows:
            if duty["code"] in seen or duty["status"] == "done" or not duty["amount"] or duty["amount"] <= 0:
                continue
            seen.add(duty["code"])
            if duty["due"] <= horizon:
                yield duty["due"], duty["amount"], duty["title"], duty["url"]
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
