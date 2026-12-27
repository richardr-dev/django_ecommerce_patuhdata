"""Read a marketplace income / settlement report (Shopee "Penghasilan", TikTok Shop and
Tokopedia "Settlement") into one row per order.

The marketplaces change their column names between exports, so columns are recognised by
keywords in their headers, in Indonesian or English, instead of by exact names. Only the order
number and the amount released are required. Whatever the marketplace deducted beyond the fees
it itemises is kept as "other", so a row always reconciles to what was paid out."""
import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import openpyxl

from apps.channels.parsing import ChannelImportError, parse_amount

ORDER_WORDS = ("no. pesanan", "nomor pesanan", "order id", "order/adjustment id", "order no")
NET_WORDS = ("total penghasilan", "jumlah dana dilepas", "dana dilepas", "total settlement",
    "settlement amount", "net amount", "total payout", "penghasilan")
DATE_WORDS = ("tanggal dana dilepaskan", "dana dilepaskan", "release date", "settlement time",
    "settled time", "tanggal pencairan", "tanggal settlement", "payout date")
# Header keywords -> fee category. Checked in order, first match wins.
# PPh 22 collected by the marketplace (PMK 37/2025): tax, kept apart from the fees.
TAX_WORDS = ("pph 22", "pph pasal 22", "pph22", "pajak penghasilan", "withholding tax", "income tax")
FEE_WORDS = [
    ("pph22", TAX_WORDS),
    ("ads", ("biaya iklan", "iklan", "ads fee", "ads payment", "advertis", "gmv max", "promosi berbayar",
        "isi saldo otomatis")),   # Shopee tops the ads balance up from the release
    ("affiliate", ("afiliasi", "affiliate", "ams")),
    ("voucher", ("voucher", "diskon ditanggung penjual", "seller discount", "seller coupon")),
    ("commission", ("komisi", "commission")),
    ("service_fee", ("biaya layanan", "service fee", "biaya kampanye", "fbs fee")),
    ("admin_fee", ("administrasi", "transaction fee", "payment fee", "biaya transaksi",
        "biaya proses")),
    ("shipping_fee", ("potongan biaya pengiriman", "shipping fee charged", "seller shipping",
        "ongkir ditanggung", "selisih ongkir", "shipping fee difference", "return shipping",
        "ongkos kirim pengembalian", "dibayarkan ke jasa kirim", "return to seller fee")),
]
# Shipping the buyer paid, or the marketplace or the courier gave back: it lowers the shipping cost instead of adding
# to it. Shopee lists the courier's full charge beside the buyer's payment for it; only the difference is a cost.
SHIPPING_CREDIT_WORDS = ("ongkir dibayar pembeli", "gratis ongkir dari shopee", "potongan ongkos kirim dari jasa kirim",
    "pengembalian biaya kirim", "diskon ongkir ditanggung jasa kirim")
# Money given back to the buyer: a return, settled by its own credit note, never a fee.
REFUND_WORDS = ("jumlah pengembalian dana ke pembeli", "refund amount", "pengembalian dana ke pembeli")
# Shopee repeats each order on its "Sku" rows (one per product) under the same order number.
LEVEL_WORDS = ("lihat berdasarkan", "view by")
# The control total on Shopee's Summary sheet: what the whole file released.
CONTROL_WORDS = ("total yang dilepas", "total released")
NOT_A_FEE = ("harga", "price", "subtotal", "total pembayaran", "refund", "pengembalian dana",
    "kode", "code", "pro-rata", "pro-rated")   # a voucher's code, Shopee's own share on a return: not a fee
# A column of money nobody mapped above (a penalty, a new fee, a compensation): kept under its own name as "unknown".
# Without one of these words a column is not read, so a phone number is never taken for an amount.
MONEY_WORDS = ("biaya", "fee", "potongan", "denda", "penalt", "penyesuaian", "adjustment", "kompensasi", "compensation",
    "cashback", "premi", "promo", "subsid", "rebate", "diskon", "discount", "pajak", "tax", "charge", "deduction")
NOT_MONEY = ("dasar pengenaan", "tax base", "taxable", "metode", "method", "tipe", "type", "nama", "name", "status")
SKIPPABLE = {"", "none"}


@dataclass
class IncomeRow:
    order_id: str
    net: Decimal
    released_on: date | None
    fees: dict
    line: int
    refund: Decimal = Decimal(0)
    sheet: str = ""      # the sheet ``line`` is counted on
    # (name in the report, kind, amount) per deduction, see ``settlement_lines.py``. Never changes what is booked.
    lines: list = field(default_factory=list)


def _norm(value):
    return str(value or "").strip().lower()


def _find(headers, words):
    for word in words:  # earlier words are more specific
        for index, header in enumerate(headers):
            if word in header:
                return index
    return None


def _classify(headers, used):
    """{column index: fee category} for every itemised fee column."""
    columns = {}
    for index, header in enumerate(headers):
        if index in used or not header or any(word in header for word in NOT_A_FEE):
            continue
        for category, words in FEE_WORDS:
            if any(word in header for word in words):
                columns[index] = category
                break
    return columns


def _unknown(headers, used):
    """Columns that look like money taken or given but that no word list knows. Totals are left out: they repeat others."""
    return [index for index, header in enumerate(headers) if index not in used and header
        and not header.startswith("total") and any(word in header for word in MONEY_WORDS)
        and not any(word in header for word in NOT_A_FEE + NOT_MONEY)]


def _optional(row, index):
    """An unknown column's amount; text in it is not money."""
    try:
        return _cell(row, index)
    except ChannelImportError:
        return Decimal(0)


def _cell(row, index):
    """The amount in a cell, zero when it is empty or missing."""
    value = row[index] if index < len(row) else None
    return Decimal(0) if _norm(value) in SKIPPABLE else _amount(value)


def _charge_signs(rows, columns):
    """``{column index: 1 or -1}``: the sign the file writes a deduction with (Shopee: minus; other reports: plus).
    The most used sign of the column is the deduction, so the odd one out is a fee given back. A column with as many of
    each follows the other columns; one with only plus figures is money given back when at least two other columns all
    write their deductions with a minus."""
    counts = {index: [0, 0] for index in columns}     # [positive, negative]
    for row in rows:
        for index in columns:
            try:
                value = _cell(row, index)
            except ChannelImportError:
                continue    # reported with its row number when the row is read
            if value:
                counts[index][value < 0] += 1
    signs = {}
    for index, (plus, minus) in counts.items():
        others = [c for other, c in counts.items() if other != index and any(c)]
        total = [sum(c[0] for c in others), sum(c[1] for c in others)]
        if plus == minus:
            signs[index] = 1 if total[0] > total[1] else -1
        elif not minus and len(others) >= 2 and total[0] == 0:
            signs[index] = -1
        else:
            signs[index] = 1 if plus > minus else -1
    return signs


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    for layout in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, layout).date()
        except ValueError:
            continue
    return None


def _amount(value):
    """A cell as Decimal: numbers, "15.000", "Rp 15.000", "-15.000" and "(15.000)"."""
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = str(value or "").strip()
    if text in {"", "-"}:
        return Decimal(0)
    negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
    amount = parse_amount(text.strip("-()"))
    return -amount if negative else amount


def _header(rows):
    """``(index, headers, untaxed, order column)`` of the header row among the first rows, else None."""
    for start, row in enumerate(rows[:10]):
        headers = [_norm(cell) for cell in row]
        # "Pajak penghasilan" holds the word "penghasilan" but is the PPh 22 column, never the amount released.
        untaxed = ["" if any(word in header for word in TAX_WORDS) else header for header in headers]
        order_col = _find(headers, ORDER_WORDS)
        if order_col is not None and _find(untaxed, NET_WORDS) is not None:
            return start, headers, untaxed, order_col
    return None


def _missing(sheets):
    """Which needed column a refused file lacks."""
    heads = [[_norm(cell) for cell in row] for rows in sheets for row in rows[:10]
        if sum(cell not in (None, "") for cell in row) > 1]       # a title line is not a header
    order = any(_find(head, ORDER_WORDS) is not None for head in heads)
    net = any(_find(["" if any(word in cell for word in TAX_WORDS) else cell for cell in head], NET_WORDS) is not None
        for head in heads)
    if order and not net:
        return "Kolom jumlah dana yang dicairkan (mis. Total Penghasilan) tidak ditemukan."
    if net and not order:
        return "Kolom nomor pesanan (mis. No. Pesanan) tidak ditemukan."
    return "Kolom nomor pesanan dan jumlah dana yang dicairkan tidak ditemukan."


def _control(rows):
    """The released total a summary sheet states (Shopee: "3. Total yang Dilepas"), else None."""
    for row in rows:
        cells = [cell for cell in row if cell not in (None, "")]
        if cells and any(word in _norm(cells[0]) for word in CONTROL_WORDS) and len(cells) > 1:
            try:
                return _amount(cells[-1])
            except ChannelImportError:
                return None
    return None


def _sheets(upload, name):
    """``[(sheet title, rows)]``. Shopee's Penghasilan file opens on a Summary sheet; the orders are on another one."""
    if name.lower().endswith(".csv"):
        text = upload.read().decode("utf-8-sig") if hasattr(upload, "read") else upload
        return [("", list(csv.reader(io.StringIO(text))))]
    try:
        workbook = openpyxl.load_workbook(upload, data_only=True)
    except Exception as error:
        raise ChannelImportError(f"File tidak dapat dibaca sebagai Excel: {error}") from error
    return [(sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)]) for sheet in workbook.worksheets]


def parse_income(upload, name="income.xlsx"):
    """Rows of an income report, one per order. Every sheet is looked at: the orders are read from the first one with
    an order number and an amount released; a summary sheet's released total, when there is one, must equal the rows'
    (Shopee's Penghasilan file: Summary, Seller Fee, Penghasilan). Raises ChannelImportError when the columns are not
    found or the file does not add up."""
    named = _sheets(upload, name)
    sheets = [rows for _title, rows in named]
    found = next(((rows, header) for rows in sheets for header in [_header(rows)] if header), None)
    if found is None:
        raise ChannelImportError(f"{_missing(sheets)} Pastikan ini laporan penghasilan / settlement dari marketplace.")
    rows, (start, headers, untaxed, order_col) = found
    title = next(title for title, other in named if other is rows)
    control = next((total for other in sheets if other is not rows for total in [_control(other)]
        if total is not None), None)
    net_col = _find(untaxed, NET_WORDS)
    date_col = _find(headers, DATE_WORDS)
    level_col = _find(headers, LEVEL_WORDS)
    refund_col = _find(headers, REFUND_WORDS)
    credit_cols = {index for index, header in enumerate(headers) if any(word in header for word in SHIPPING_CREDIT_WORDS)}
    fee_cols = _classify(headers, {order_col, net_col, date_col, refund_col, level_col} | credit_cols)
    orders = [row for row in rows[start + 1:] if _norm(row[order_col] if order_col < len(row) else "") not in SKIPPABLE
        and not _norm(row[order_col]).startswith("total")]
    signs = _charge_signs(orders, fee_cols)
    unknown_cols = _unknown(headers, {order_col, net_col, date_col, refund_col, level_col} | credit_cols | set(fee_cols))
    unknown_signs = _charge_signs(orders, [*fee_cols, *unknown_cols]) if unknown_cols else {}
    names = [" ".join(str(cell or "").split())[:120] for cell in rows[start]]
    result = []
    for number, row in enumerate(rows[start + 1:], start=start + 2):
        order_id = str(row[order_col] if order_col < len(row) else "").strip()
        if _norm(order_id) in SKIPPABLE or order_id.lower().startswith("total"):
            continue
        if level_col is not None and level_col < len(row) and _norm(row[level_col]) not in ("order", "pesanan"):
            continue   # a product row repeating its order's figures
        try:
            net = _amount(row[net_col] if net_col < len(row) else 0)
            fees = {}
            for index, category in fee_cols.items():
                fees[category] = fees.get(category, Decimal(0)) + signs[index] * _cell(row, index)
            credit = sum((abs(_amount(row[index])) for index in credit_cols if index < len(row)
                and _norm(row[index]) not in SKIPPABLE), Decimal(0))
            if credit and fees.get("shipping_fee"):
                fees["shipping_fee"] = max(fees["shipping_fee"] - credit, Decimal(0))
            refund = abs(_amount(row[refund_col])) if refund_col is not None and refund_col < len(row) and \
                _norm(row[refund_col]) not in SKIPPABLE else Decimal(0)
        except ChannelImportError as error:
            raise ChannelImportError(f"Baris {number}: {error}") from error
        lines = [(names[index], category, signs[index] * _cell(row, index)) for index, category in fee_cols.items()]
        lines += [(names[index], "shipping_credit", -abs(_cell(row, index))) for index in sorted(credit_cols)]
        lines += [(names[index], "unknown", unknown_signs[index] * _optional(row, index)) for index in unknown_cols]
        released = _date(row[date_col]) if date_col is not None and date_col < len(row) else None
        result.append(IncomeRow(order_id=order_id[:80], net=net, released_on=released,
            fees={k: v for k, v in fees.items() if v}, line=number, refund=refund, sheet=title,
            lines=[line for line in lines if line[2]]))
    if not result:
        raise ChannelImportError("Tidak ada baris pesanan di file ini.")
    if control is not None:
        rows_total = sum((row.net for row in result), Decimal(0))
        if rows_total != control:
            raise ChannelImportError(f"Total dana dilepas per pesanan Rp{rows_total:,.0f} tidak sama dengan ringkasan "
                f"file Rp{control:,.0f}. File mungkin terpotong; unduh ulang dari Seller Center.".replace(",", "."))
    return result
