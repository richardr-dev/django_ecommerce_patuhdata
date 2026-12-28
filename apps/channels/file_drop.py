"""One box for every Seller Center file: which file is this, whose shop is it, and what will it do.

A small seller downloads three files (orders, income report, balance history) and should not have to know which page each
goes to. ``recognise`` looks at the first rows of every sheet only, so a large file is read in full once, by the one
parser that fits. ``describe`` turns it into a plan in plain words. Nothing is written here and nothing is booked here:
the page hands the file to the ordinary import (Impor pesanan, Penghasilan & biaya, Riwayat saldo, our order template, or
the sales sheet)."""
from decimal import Decimal

import openpyxl

from . import later_settlements, wallet
from .models import ChannelOrder, ChannelOrderIncome, SalesChannel
from .parsers import income, lazada, order_template, parse_order_file, shopee, tokopedia
from .parsers._sheet import rows_of
from .parsing import ChannelImportError

ORDERS, INCOME, WALLET = "orders", "income", "wallet"
TEMPLATE, SHEET = "template", "sheet"     # our own: marketplace orders typed by hand, and the sales sheet of every channel
HEAD = 15                       # rows looked at per sheet
MAX_BYTES = 10 * 1024 * 1024
MARKETPLACES = ("shopee", "tokopedia", "tiktok_shop", "lazada")
UNKNOWN = ("File ini belum dikenali. Unggah file asli dari Seller Center, jangan diubah dulu di Excel: laporan pesanan, "
    "laporan penghasilan, atau riwayat saldo. Mengetik sendiri? Pakai template di halaman ini.")


def _heads(upload):
    """The first rows of every sheet (a CSV is one sheet), without loading the whole workbook."""
    name = (upload.name or "").lower()
    upload.seek(0)
    if name.endswith(".csv"):
        return [rows_of(upload)[:HEAD]]
    try:
        book = openpyxl.load_workbook(upload, read_only=True, data_only=True)
        heads = []
        for sheet in book.worksheets:
            sheet.reset_dimensions()        # Seller Center files often state a wrong size
            heads.append([list(row) for row in sheet.iter_rows(max_row=HEAD, values_only=True)])
        return heads
    except Exception as error:              # any unreadable workbook is the same message
        raise ChannelImportError("File tidak dapat dibuka. Unduh ulang dari Seller Center, lalu coba lagi.") from error


def _fits(check, row):
    try:
        check(row)
    except ChannelImportError:
        return False
    return True


def _lazada(row):
    """The Lazada reader needs an order number and a price only; to call a file Lazada's it must carry more."""
    if not {"sku", "status"} <= set(lazada._index(row)):
        raise ChannelImportError(UNKNOWN)


def recognise(upload):
    """``(kind, platform)``: platform is known for an order file only. Raises ChannelImportError."""
    if upload.size > MAX_BYTES:
        raise ChannelImportError("File terlalu besar (maksimal 10 MB). Unduh periode yang lebih pendek.")
    if not (upload.name or "").lower().endswith((".xlsx", ".csv")):
        raise ChannelImportError("Gunakan file .xlsx atau .csv dari Seller Center.")
    heads = [rows for rows in _heads(upload) if rows]
    if any(order_template.is_header(rows[0]) for rows in heads):
        return TEMPLATE, ""
    for rows in heads:
        for platform, check in (("shopee", shopee._build_col_index), ("tokopedia", tokopedia._build_col_index)):
            if _fits(check, rows[0]):
                return ORDERS, platform
    if any(income._header(rows) for rows in heads):
        return INCOME, ""
    if any(_fits(_lazada, rows[0]) for rows in heads):
        return ORDERS, "lazada"
    titles = [str(cell or "").lower() for rows in heads for row in rows[:3] for cell in row]
    if any("sku" in title for title in titles):     # a balance history never names an item
        return SHEET, ""
    if heads and wallet.header_at(heads[0]) is not None:
        return WALLET, ""
    raise ChannelImportError(UNKNOWN)


def shops(store):
    return list(SalesChannel.objects.filter(store=store, is_active=True, platform__in=MARKETPLACES).order_by("pk"))


def _known(channel, numbers):
    found = set()
    for start in range(0, len(numbers), 500):
        found |= set(ChannelOrder.objects.filter(channel=channel, external_order_id__in=numbers[start:start + 500])
            .values_list("external_order_id", flat=True))
    return found


def owner_of(store, numbers, chosen=""):
    """``(shop or None, its orders among numbers)``: the shop chosen, else the one holding most of these orders,
    else the only one there is. None = the person has to choose."""
    options = shops(store)
    if chosen:
        options = [shop for shop in options if str(shop.pk) == str(chosen)]
    counted = [(shop, _known(shop, numbers)) for shop in options]
    best = max(counted, key=lambda pair: len(pair[1]), default=(None, set()))
    if best[1] or len(options) == 1:
        return best
    return None, set()


def orders_plan(platform, upload):
    upload.seek(0)
    orders, skipped = parse_order_file(platform, upload)
    dates = [order.placed_at.date() if hasattr(order.placed_at, "date") else order.placed_at
        for order in orders if order.placed_at]
    return {"orders": orders, "skipped": skipped, "first": min(dates, default=None), "last": max(dates, default=None)}


def income_plan(store, upload, chosen=""):
    upload.seek(0)
    rows = income.parse_income(upload, upload.name)
    numbers = list(dict.fromkeys(row.order_id for row in rows))
    channel, known = owner_of(store, numbers, chosen)
    settled = set()
    if channel is not None and known:
        incomes = {income.channel_order.external_order_id: income for income in ChannelOrderIncome.objects.filter(
            channel_order__channel=channel, channel_order__external_order_id__in=list(known)).exclude(
            payout_reference="").select_related("channel_order").prefetch_related("settlements")}
        # An order with a row not booked yet (a refund after its release) is still to do.
        new = {row.order_id for row in rows if row.order_id in incomes and row.net
            and not later_settlements.is_booked(incomes[row.order_id], row)}
        settled = set(incomes) - new
    dates = [row.released_on for row in rows if row.released_on]
    return {"channel": channel, "total": len(numbers), "ready": len(known - settled), "done": len(settled),
        "missing": len(numbers) - len(known) if channel is not None else 0,
        "net": sum((row.net for row in rows), Decimal(0)), "first": min(dates, default=None),
        "last": max(dates, default=None), "needs_date": any(row.released_on is None for row in rows)}


def wallet_rows(store, upload, chosen=""):
    """``(shop or None, rows)`` of a balance history."""
    upload.seek(0)
    rows = wallet.parse(rows_of(upload))
    channel, _known_orders = owner_of(store, [row.order_id for row in rows if row.order_id], chosen)
    return channel, rows
