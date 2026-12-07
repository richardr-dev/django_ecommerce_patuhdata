"""Saldo awal: starting the books on a day when the business already has money, stock, debts.

One balanced entry on the opening date: bank balances, receivables, stock, payables and loans on
one side, and Modal pemilik (the rest) on the other. Receivables and payables go in as totals; as
the customer pays (Terima uang / Terima pembayaran) or the supplier is paid, they come down, and
the aging pages show how much of the book balance is not itemised by invoice yet."""
from decimal import Decimal

from django.db import transaction

from .ledger import (
    CONSIGNED,
    EQUITY,
    INVENTORY,
    LOANS,
    PAYABLE,
    RECEIVABLE,
    LedgerError,
    chart_of_accounts,
    live_entry,
    money,
    post_entry,
    reverse_entry,
)
from .models import JournalEntry

SOURCE = ("opening", "balance")


def existing(store):
    """The opening entry that stands, if one was posted."""
    return live_entry(store, *SOURCE)


@transaction.atomic
def post_opening(store, *, date, banks=None, receivable=0, payable=0, loans=0,
        stock=None, lines=None, memo="Saldo awal pembukuan", actor=None):
    """``banks`` maps a BankAccount to its balance; ``stock`` is ``(shelf_value, mitra_value)``
    to book as Persediaan, or None to leave stock out. ``lines`` maps any other account code to its
    balance, debit positive (a trial balance from the old system: fixed assets, other debts, equity,
    the year's revenue and costs so far). Modal pemilik takes what is left. Returns the entry."""
    if existing(store):
        raise LedgerError("Saldo awal sudah dicatat. Batalkan dulu bila ingin mengubahnya.")
    chart_of_accounts(store)
    debit = {}
    for bank, amount in (banks or {}).items():
        amount = money(amount or 0)
        if amount < 0:
            raise LedgerError(f"Saldo {bank.name} tidak boleh negatif.")
        if bank.store_id != store.id:
            raise LedgerError("Rekening tidak ditemukan.")
        if amount:
            debit[bank.account.code] = debit.get(bank.account.code, Decimal(0)) + amount
    if money(receivable or 0) < 0:
        raise LedgerError("Piutang tidak boleh negatif.")
    if money(receivable or 0):
        debit[RECEIVABLE] = money(receivable)
    if stock:
        shelf, mitra = money(stock[0] or 0), money(stock[1] or 0)
        if shelf:
            debit[INVENTORY] = shelf
        if mitra:
            debit[CONSIGNED] = mitra
    credit = {}
    if money(payable or 0) < 0 or money(loans or 0) < 0:
        raise LedgerError("Utang tidak boleh negatif.")
    if money(payable or 0):
        credit[PAYABLE] = money(payable)
    if money(loans or 0):
        credit[LOANS] = money(loans)
    other = {code: money(value) for code, value in (lines or {}).items() if money(value)}
    if not debit and not credit and not other:
        raise LedgerError("Isi minimal satu saldo.")
    amounts = dict(debit)
    for code, value in credit.items():
        amounts[code] = amounts.get(code, Decimal(0)) - value
    for code, value in other.items():
        amounts[code] = amounts.get(code, Decimal(0)) + value
    equity = sum(amounts.values(), Decimal(0))
    amounts[EQUITY] = amounts.get(EQUITY, Decimal(0)) - equity  # modal pemilik: aset dikurangi utang
    entry = post_entry(store, date=date, source=SOURCE, memo=memo,
        amounts=amounts, strict=True, actor=actor)
    if entry is None:
        raise LedgerError("Isi minimal satu saldo.")
    return entry


@transaction.atomic
def undo_opening(store, *, actor=None):
    entry = existing(store)
    if not entry:
        return None
    return reverse_entry(entry, strict=True, actor=actor, memo="Pembatalan saldo awal pembukuan")


def breakdown(entry):
    """The lines of an opening entry as ``[(account name, debit, credit)]``."""
    return [(line.account.name, line.debit, line.credit) for line in
        JournalEntry.objects.get(pk=entry.pk).lines.select_related("account").order_by("account__code")]


def unitemised(store, code):
    """The part of Piutang usaha (``RECEIVABLE``) or Utang usaha (``PAYABLE``) that no open invoice or bill explains:
    a Saldo awal typed as one total. It may be collected or paid through Kas & bank, never more than this."""
    from .ledger import PAYABLE, RECEIVABLE, account_balances
    if code not in (RECEIVABLE, PAYABLE) or not existing(store):
        return Decimal(0)
    from django.utils import timezone
    today = timezone.localdate()
    if code == RECEIVABLE:
        from apps.tax.receivables import aging
    else:
        from .payables import aging
    _, totals = aging(store, today)
    book = {a.code: a.balance for a in account_balances(store)}.get(code, Decimal(0))
    return max(Decimal(0), book - totals["total"])
