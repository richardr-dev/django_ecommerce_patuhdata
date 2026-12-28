"""The company's own marketplace order template (Excel, Indonesian titles): orders typed by hand, with the buyer's name,
phone and address, for a shop whose Seller Center file is not at hand.

One row per item; rows sharing a No. pesanan are one order. ``parse`` reads the whole file or refuses it, naming every
row to fix, so half a file is never booked."""
import datetime
import re
from collections import OrderedDict
from decimal import Decimal

import openpyxl

from apps.channels.adapters import (
    STATE_ACTIVE,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_RETURNED,
    STATE_SHIPPED,
    MarketplaceOrder,
    OrderLine,
    parse_marketplace_time,
)
from apps.channels.parsing import ChannelImportError, parse_amount

from ._sheet import rows_of, text

SHEET, SKIPPED_SHEETS = "Pesanan", ("contoh", "petunjuk", "daftar sku", "pilihan")
COLUMNS = ["tanggal", "marketplace", "toko", "no_pesanan", "sku", "jumlah", "harga_satuan", "diskon_pesanan",
    "ongkir_pembeli", "nama_pelanggan", "no_hp", "alamat", "kota", "provinsi", "kurir", "no_resi", "status"]
REQUIRED = ("tanggal", "marketplace", "no_pesanan", "sku", "jumlah", "harga_satuan")
# TikTok Shop and Tokopedia share one Seller Center and one shop here, as in the marketplace's own file.
MARKETPLACES = OrderedDict([("Shopee", "shopee"), ("TikTok Shop", "tokopedia"), ("Tokopedia", "tokopedia"),
    ("Lazada", "lazada")])
STATUSES = OrderedDict([("Selesai", STATE_COMPLETED), ("Dikirim", STATE_SHIPPED), ("Diproses", STATE_ACTIVE),
    ("Batal", STATE_CANCELLED), ("Retur", STATE_RETURNED)])
SHOWN = 100


class TemplateProblems(ChannelImportError):
    """``problems``: one text per row to fix."""

    def __init__(self, problems):
        super().__init__(f"Belum ada yang dimasukkan. Perbaiki {len(problems)} baris ini di Excel, lalu unggah lagi.")
        self.problems = problems[:SHOWN] + ([f"dan {len(problems) - SHOWN} baris lain"] if len(problems) > SHOWN else [])


def _key(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def is_header(row):
    """A header of this template. ``marketplace`` and ``harga_satuan`` together are in no other file or template."""
    return {"marketplace", "no_pesanan", "sku", "harga_satuan"} <= {_key(cell) for cell in row}


def _rows(upload):
    """The order sheet: the one named Pesanan, else the first other sheet with these titles; never Contoh, whichever
    sheet was open when the file was saved."""
    if (getattr(upload, "name", "") or "").lower().endswith(".csv"):
        return rows_of(upload)
    try:
        book = openpyxl.load_workbook(upload, data_only=True)
    except Exception as error:      # any unreadable workbook is the same message
        raise ChannelImportError("File tidak dapat dibuka. Simpan sebagai .xlsx, lalu coba lagi.") from error
    sheets = [s for s in book.worksheets if s.title.strip().lower() not in SKIPPED_SHEETS]
    for sheet in sorted(sheets, key=lambda s: s.title != SHEET):
        rows = [[text(cell) for cell in row] for row in sheet.iter_rows(values_only=True)]
        if rows and is_header(rows[0]):
            return rows
    raise ChannelImportError("Sheet Pesanan tidak ditemukan. Unduh template lagi dan jangan ubah judul kolomnya.")


def _day(value):
    """The order's moment: a real Excel date, or text read day/month/year; None when unreadable."""
    if isinstance(value, datetime.datetime):
        return parse_marketplace_time(value)
    if isinstance(value, datetime.date):
        return parse_marketplace_time(datetime.datetime.combine(value, datetime.time(12)))
    found = re.fullmatch(r"\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\s*", str(value))
    if found:
        day, month, year = (int(part) for part in found.groups())
        try:
            return parse_marketplace_time(datetime.datetime(year + 2000 if year < 100 else year, month, day, 12))
        except ValueError:
            return None
    return parse_marketplace_time(value)


def _phone(value):
    """A number Excel stored as a number has lost its first 0."""
    value = str(value).strip()
    return "0" + value if re.fullmatch(r"8\d{7,12}", value) else value


def parse(upload, *, today):
    """``[(platform, shop name, MarketplaceOrder)]``. Raises ``TemplateProblems`` naming every row to fix."""
    upload.seek(0)
    header, *body = _rows(upload)
    index = {_key(cell): i for i, cell in enumerate(header) if _key(cell)}
    missing = [name for name in REQUIRED if name not in index]
    if missing:
        raise ChannelImportError(f"Kolom wajib tidak ada: {', '.join(missing)}. Unduh template lagi.")
    places = {_key(name): platform for name, platform in MARKETPLACES.items()}
    states = {_key(name): name for name in STATUSES}
    problems, orders = [], OrderedDict()
    for number, cells in enumerate(body, start=2):
        row = {name: cells[i] if i < len(cells) else "" for name, i in index.items() if name in COLUMNS}
        row = {name: value.strip() if isinstance(value, str) else value for name, value in row.items()}
        if not any(row.get(name) for name in ("no_pesanan", "sku", "tanggal", "nama_pelanggan")):
            continue        # an empty line, or a total under the table
        wrong = [f"{name} kosong" for name in REQUIRED if row[name] == ""]
        placed = _day(row["tanggal"]) if row["tanggal"] else None
        if row["tanggal"] and placed is None:
            wrong.append(f"tanggal “{row['tanggal']}” tidak terbaca (pakai hari/bulan/tahun)")
        elif placed and placed.date() > today:
            wrong.append(f"tanggal {placed:%d/%m/%Y} belum terjadi")
        platform = places.get(_key(row["marketplace"]))
        if row["marketplace"] and platform is None:
            wrong.append(f"marketplace “{row['marketplace']}” tidak dikenal (pilih {', '.join(MARKETPLACES)})")
        status = states.get(_key(row.get("status")) or "selesai")
        if status is None:
            wrong.append(f"status “{row['status']}” tidak dikenal (pilih {', '.join(STATUSES)})")
        amounts = {}
        for name in ("jumlah", "harga_satuan", "diskon_pesanan", "ongkir_pembeli"):
            value = row.get(name, "")
            try:
                amounts[name] = parse_amount(value)
            except ChannelImportError:
                wrong.append(f"{name} “{value}” bukan angka")
                continue
            if amounts[name] < 0:
                wrong.append(f"{name} tidak boleh minus")
        units = amounts.get("jumlah")
        if row["jumlah"] != "" and units is not None and units >= 0 and (units < 1 or units != int(units)):
            wrong.append("jumlah harus bilangan bulat 1 ke atas")
        if wrong:
            problems.append(f"Baris {number}: {', '.join(wrong)}")
            continue
        shop = str(row.get("toko") or "")
        reference = str(row["no_pesanan"])[:80]
        head = orders.setdefault((platform, shop.casefold(), reference), {"shop": shop, "rows": [], "lines": [],
            "placed": placed, "status": status, "first": number, "diskon_pesanan": Decimal(0), "ongkir_pembeli": Decimal(0),
            "text": {}})
        if head["placed"].date() != placed.date():
            problems.append(f"Baris {number}: tanggal pesanan {reference} berbeda dengan baris {head['first']}")
        if head["status"] != status:
            problems.append(f"Baris {number}: status pesanan {reference} berbeda dengan baris {head['first']}")
        for name in ("diskon_pesanan", "ongkir_pembeli"):       # once per order; repeated on each row still counts once
            if amounts[name] and head[name] and amounts[name] != head[name]:
                problems.append(f"Baris {number}: {name} pesanan {reference} berbeda dengan baris di atasnya "
                    "(tulis sekali per pesanan)")
            head[name] = head[name] or amounts[name]
        for name in ("nama_pelanggan", "no_hp", "alamat", "kota", "provinsi", "kurir", "no_resi"):
            head["text"][name] = head["text"].get(name) or str(row.get(name) or "")
        head["rows"].append(number)
        head["lines"].append(OrderLine(sku=str(row["sku"]), quantity=int(units), unit_price=amounts["harga_satuan"]))
    if problems:
        raise TemplateProblems(problems)
    if not orders:
        raise ChannelImportError("Sheet Pesanan masih kosong. Isi mulai baris 2; sheet Contoh tidak dibaca.")
    return [(platform, head["shop"], _order(reference, head)) for (platform, _shop, reference), head in orders.items()]


def _order(reference, head):
    said = head["text"]
    city, province = said["kota"][:100], said["provinsi"][:100]
    return MarketplaceOrder(external_id=reference, buyer_name=said["nama_pelanggan"][:120], phone=_phone(said["no_hp"])[:30],
        address=", ".join(part for part in (said["alamat"], city, province) if part), lines=head["lines"],
        shipping_cost=head["ongkir_pembeli"], discount=head["diskon_pesanan"], placed_at=head["placed"],
        paid_at=head["placed"], courier=said["kurir"], tracking_number=said["no_resi"], status_text=head["status"],
        rows=head["rows"], raw={"typed": True, "city": city, "province": province})
