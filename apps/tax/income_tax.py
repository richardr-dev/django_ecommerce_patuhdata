"""Bukukan PPh badan: the SPT Tahunan worksheet (``fiscal.worksheet``) booked as the year's current income tax.

One entry ``("pph_badan", year)`` dated 31 December:

    Dr 9100 Beban pajak penghasilan          PPh terutang
        Cr 1520 PPh dibayar di muka              PPh withheld by buyers this year (already debited by the payments)
        Cr 1525 PPh 22 dipungut marketplace      PPh 22 the marketplaces collected this year
        Cr 1530 PPh 25 dibayar di muka           the credits typed on the worksheet (PPh 25 instalments, PPh 22 import)
        Cr 2157 Utang PPh badan (PPh 29)         kurang bayar, or
    Dr 1540 Klaim lebih bayar PPh badan          lebih bayar

The worksheet starts from the profit *before* this expense (``fiscal.worksheet`` adds 9100 back), so booking never
changes the figure it books. Booking again after the worksheet changed reverses the old entry and posts the new one.
PPh 25 instalments are paid through Kas & bank › Kirim uang on 1530 (the cash import suggests it). Deferred tax is not
computed: the accountant books it with a manual journal."""
import datetime

from django.db import transaction

from apps.accounting.ledger import (
    MARKETPLACE_PPH22,
    PPH_PREPAID,
    LedgerError,
    chart_of_accounts,
    live_entry,
    post_entry,
    reverse_entry,
)

from . import fiscal

SOURCE = "pph_badan"
INCOME_TAX_EXPENSE = "9100"
PPH25_PREPAID = "1530"
PPH29_PAYABLE = "2157"
PPH_OVERPAID = "1540"


class IncomeTaxError(Exception):
    pass


def amounts(sheet):
    """The entry's lines for a worksheet, debit positive; empty when there is nothing to book."""
    lines = {INCOME_TAX_EXPENSE: sheet["tax"], PPH_PREPAID: -sheet["buyer_withheld"],
        MARKETPLACE_PPH22: -sheet["marketplace_withheld"], PPH25_PREPAID: -sheet["credits"]}
    if sheet["pph29"] > 0:
        lines[PPH29_PAYABLE] = -sheet["pph29"]
    elif sheet["pph29"] < 0:
        lines[PPH_OVERPAID] = -sheet["pph29"]
    return {code: value for code, value in lines.items() if value}


def booked(store, year):
    return live_entry(store, SOURCE, year)


def _signed(entry):
    out = {}
    for line in entry.lines.select_related("account"):
        out[line.account.code] = out.get(line.account.code, 0) + line.debit - line.credit
    return {code: value for code, value in out.items() if value}


def status(store, year):
    """``(entry, sheet, current)``: the booked entry, today's worksheet, and whether the entry still matches it."""
    sheet = fiscal.worksheet(store, year)
    entry = booked(store, year)
    return entry, sheet, entry is not None and _signed(entry) == amounts(sheet)


def book(store, year, *, actor=None):
    """Book (or re-book) the year's PPh badan from the worksheet. Raises ``IncomeTaxError``."""
    sheet = fiscal.worksheet(store, year)
    if sheet["not_applicable"]:
        raise IncomeTaxError(sheet["not_applicable"])
    lines = amounts(sheet)
    if not lines:
        raise IncomeTaxError("Tidak ada PPh terutang atau kredit pajak untuk dibukukan.")
    end = datetime.date(year, 12, 31)
    entry = booked(store, year)
    if entry is not None and _signed(entry) == lines:
        return entry
    try:
        with transaction.atomic():
            if entry is not None:
                reverse_entry(entry, date=end, memo=f"Koreksi PPh badan {year}", strict=True, actor=actor)
            chart_of_accounts(store)
            return post_entry(store, date=end, memo=f"PPh badan {year} (SPT Tahunan)", amounts=lines,
                source=(SOURCE, year), strict=True, actor=actor)
    except LedgerError as error:
        raise IncomeTaxError(f"Tidak bisa dibukukan: {error}") from error


def unbook(store, year, *, actor=None):
    entry = booked(store, year)
    if entry is None:
        raise IncomeTaxError("PPh badan tahun ini belum dibukukan.")
    try:
        with transaction.atomic():
            reverse_entry(entry, date=datetime.date(year, 12, 31), memo=f"Batal PPh badan {year}", strict=True,
                actor=actor)
    except LedgerError as error:
        raise IncomeTaxError(f"Tidak bisa dibatalkan: {error}") from error
