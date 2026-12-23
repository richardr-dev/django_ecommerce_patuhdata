"""Pusat rekonsiliasi: every place money must tie, on one page, worst first.

* **Rekening** (``accounts``): per bank / cash / e-wallet account the bank's last balance, the books, what is not
  matched on either side since statements started, and the **selisih belum terjelaskan**: bank balance − (books +
  unmatched bank lines − unmatched book lines). Zero means every rupiah of difference is a line waiting to be
  matched; anything else is a missing or wrong statement line or posting.
* **Pemeriksaan** (``checks``): the ``controls`` ties that are reconciliations (sub-ledger vs ledger, money held by
  marketplaces, clearing accounts, intercompany, GRNI...).
* ``score``: the share of statement lines matched and checks clean, so a company sees at a glance how far it is.

Reads only; every action is on the page it links to.
"""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.db.models import Min, Sum
from django.urls import reverse
from django.utils import timezone

from apps.shops.currency import angka

from . import controls
from .bank import balances, bank_accounts, open_ledger_lines
from .models import BankStatementLine

ZERO = Decimal(0)
STALE_DAYS = 7      # a statement not imported for this long is said to be old
OLD_LINE_DAYS = 14  # an unmatched bank line older than this is late

RECON_CHECKS = [controls.cash_accounts, controls.receivable, controls.invoice_open_balance, controls.payable,
    controls.bill_open_balance, controls.customer_credit, controls.supplier_advance_tie, controls.held_by_providers,
    controls.marketplace_unreleased, controls.marketplace_double, controls.marketplace_pph22_tie,
    controls.unidentified, controls.grni_tie, controls.delivered_tie, controls.intercompany_tie,
    controls.pos_receipts, controls.withholding_tie, controls.payroll_tie, controls.commission_tie,
    controls.inventory_value]


@dataclass
class AccountRow:
    account: object
    book: Decimal
    statement: Decimal | None
    statement_date: object
    last_import: object
    unmatched_count: int
    unmatched_total: Decimal
    open_count: int
    open_total: Decimal
    oldest_days: int | None
    matched: int
    lines: int
    url: str
    unexplained: Decimal | None = None
    breaks: list = field(default_factory=list)
    status: str = "ok"
    notes: list = field(default_factory=list)

    @property
    def pct(self):
        return round(100 * self.matched / self.lines) if self.lines else None


def _account_row(bank, book, today):
    lines = BankStatementLine.objects.filter(bank_account=bank)
    first = lines.aggregate(first=Min("date"))["first"]
    unmatched = lines.filter(status=BankStatementLine.UNMATCHED)
    last = lines.exclude(balance__isnull=True).order_by("-date", "-id").first()
    oldest = unmatched.aggregate(first=Min("date"))["first"]
    open_lines = open_ledger_lines(bank).filter(entry__date__gte=first) if first else open_ledger_lines(bank).none()
    open_total = sum((j.debit - j.credit for j in open_lines), ZERO)
    row = AccountRow(account=bank, book=book, statement=last.balance if last else None,
        statement_date=last.date if last else None,
        last_import=lines.order_by("-created_at").values_list("created_at", flat=True).first(),
        unmatched_count=unmatched.count(), unmatched_total=unmatched.aggregate(t=Sum("amount", default=0))["t"],
        open_count=open_lines.count(), open_total=open_total, oldest_days=(today - oldest).days if oldest else None,
        matched=lines.filter(status=BankStatementLine.MATCHED).count(),
        lines=lines.exclude(status=BankStatementLine.IGNORED).count(),
        url=reverse("merchant-bank-account", args=[bank.pk]))
    if not first:
        row.status = "none" if bank.kind == "bank" else "ok"
        if bank.kind == "bank":
            row.notes.append("Belum ada mutasi bank: impor mutasi atau hubungkan mutasi otomatis.")
        return row
    if row.statement is not None:
        # Books on the statement's date, so later postings do not show as a difference.
        book_then = balances(bank.store, [bank], end=row.statement_date)[bank.id]
        open_then = sum((j.debit - j.credit for j in open_lines if j.entry.date <= row.statement_date), ZERO)
        waiting = unmatched.filter(date__lte=row.statement_date).aggregate(t=Sum("amount", default=0))["t"]
        row.unexplained = row.statement - (book_then + waiting - open_then)
    row.breaks = running_breaks(bank)
    if row.breaks:
        row.status = "fail"
        first = row.breaks[0]
        row.notes.append(f"Saldo berjalan bank putus di {len(row.breaks)} tempat (pertama {first['date']:%d/%m/%Y}, "
            f"selisih {angka(first['gap'])}): ada mutasi yang belum diimpor atau terimpor dua kali.")
    if row.unexplained:
        row.status = "fail"
        row.notes.append("Saldo bank tidak bisa dijelaskan oleh mutasi yang belum cocok: ada mutasi yang belum "
            "diimpor atau dicatat dua kali.")
    if row.unmatched_count:
        row.status = "warn" if row.status == "ok" else row.status
        row.notes.append(f"{row.unmatched_count} mutasi bank belum dicocokkan" + (
            f", yang tertua {row.oldest_days} hari" if row.oldest_days and row.oldest_days > OLD_LINE_DAYS else ""))
    if row.last_import and (timezone.now() - row.last_import) > timedelta(days=STALE_DAYS):
        row.status = "warn" if row.status == "ok" else row.status
        row.notes.append(f"Mutasi terakhir diimpor {(timezone.now() - row.last_import).days} hari lalu.")
    return row


def running_breaks(bank):
    """Where the bank's own running balance does not follow from the lines before it (previous balance + the
    lines since ≠ this balance): a statement line missing there, or a file imported twice. Banks list a day's
    lines in either order, so both orders within a day are tried and the one with fewer breaks kept."""
    lines = list(BankStatementLine.objects.filter(bank_account=bank).order_by("date", "id")
        .values("id", "date", "amount", "balance"))
    if sum(1 for line in lines if line["balance"] is not None) < 2:
        return []

    def walk(ordered):
        found, previous, carried = [], None, ZERO
        for line in ordered:
            if previous is None:
                previous = line["balance"]
                continue
            carried += line["amount"]
            if line["balance"] is not None:
                if previous + carried != line["balance"]:
                    found.append({"date": line["date"], "expected": previous + carried, "bank": line["balance"],
                        "gap": line["balance"] - previous - carried})
                previous, carried = line["balance"], ZERO
        return found
    reverse = sorted(lines, key=lambda line: (line["date"], -line["id"]))
    return min(walk(lines), walk(reverse), key=len)


ORDER = {"fail": 0, "error": 0, "warn": 1, "none": 2, "info": 3, "ok": 4}


def build(store, today=None):
    today = today or timezone.localdate()
    accounts = [a for a in bank_accounts(store)]
    book = balances(store, accounts)
    rows = sorted((_account_row(a, book[a.id], today) for a in accounts), key=lambda r: (ORDER[r.status],
        -r.unmatched_count))
    ledger = controls._balances(store)
    checks = []
    for check in RECON_CHECKS:
        try:
            found = check(store, today, ledger)
        except Exception:  # noqa: BLE001 - one broken check never hides the others
            controls.logger.exception("recon check %s failed", check.__name__)
            continue
        checks.extend(found if isinstance(found, list) else [found])
    checks.sort(key=lambda c: ORDER.get(c.status, 4))
    lines = sum(r.lines for r in rows)
    matched = sum(r.matched for r in rows)
    clean = sum(1 for c in checks if c.status in (controls.OK, controls.INFO))
    parts = [(matched, lines), (clean, len(checks))]
    total = sum(b for _a, b in parts)
    return {
        "accounts": rows,
        "checks": checks,
        "attention": [c for c in checks if c.status in (controls.WARN, controls.FAIL, controls.ERROR)],
        "matched": matched,
        "lines": lines,
        "unmatched": sum(r.unmatched_count for r in rows),
        "unexplained": [r for r in rows if r.unexplained],
        "score": round(100 * sum(a for a, _b in parts) / total) if total else None,
        "today": today,
    }
