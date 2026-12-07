"""Impor buku kas: the cash book of a simple app or an Excel sheet (date, note, money in, money out, category) as
ordinary Kas & bank transactions, every one through ``bank.record_cash_transaction`` (so each is a Terima uang or
Kirim uang with its journal).

Columns are found by name (``HEADERS``): Tanggal, Keterangan / Catatan, Masuk / Pemasukan and Keluar / Pengeluaran,
or one Jumlah / Nominal with a Jenis (masuk / keluar) or a sign, Kategori, Rekening, Kontak. Each category is mapped
once to an account (``CashCategory``, remembered per company; ``suggest`` fills a likely one from its words), and a
row's Rekening names the money account (else the one chosen on the page). A row that was imported before (same
account, date, amount, direction and note) is skipped, so an overlapping month can be uploaded again. ``plan`` checks
everything and writes nothing; ``create_all`` makes every transaction or none."""
import hashlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.db import transaction

from apps.shops.tabular import read_rows

from . import bank
from .ledger import CONTROL_ACCOUNTS, chart_of_accounts, is_cash_code
from .models import Account, CashCategory, CashTransaction
from .opening_paste import parse_amount, parse_date

MAX_ROWS = 3000
HEADERS = {
    "date": ("tanggal", "tgl", "date", "tanggal transaksi", "waktu"),
    "note": ("keterangan", "catatan", "deskripsi", "description", "uraian", "transaksi", "note"),
    "in": ("masuk", "pemasukan", "uang masuk", "debit", "debet", "kas masuk", "in", "income"),
    "out": ("keluar", "pengeluaran", "uang keluar", "kredit", "kas keluar", "out", "expense"),
    "amount": ("jumlah", "nominal", "amount", "nilai"),
    "type": ("jenis", "tipe", "type", "arus"),
    "category": ("kategori", "category", "akun", "pos"),
    "account": ("rekening", "dompet", "akun kas", "kas/bank", "sumber dana", "wallet"),
    "contact": ("kontak", "pelanggan", "supplier", "nama", "pihak", "contact"),
}
OUT_WORDS = ("keluar", "pengeluaran", "expense", "out", "debit")   # a Jenis cell meaning money out
# (words in the category or note, account code, direction or "" for both); first match wins
KEYWORDS = [
    (("pph 25", "pph25", "angsuran pph"), "1530", "out"),
    (("pph 29", "pph29"), "2157", "out"),
    (("pph final", "pph umkm", "pajak umkm", "pp 55", "pp 23", "pph 0,5", "pph 0.5"), "2155", "out"),
    (("gaji", "upah", "lembur", "thr", "honor"), "6200", "out"),
    (("sewa",), "6300", "out"),
    (("iklan shopee", "shopee ads", "ads shopee", "iklan toko shopee"), "6410", "out"),
    (("iklan tokopedia", "topads", "top ads"), "6420", "out"),
    (("iklan tiktok", "tiktok ads", "ads tiktok", "gmv max"), "6430", "out"),
    (("iklan lazada", "sponsored solutions", "lazada ads"), "6440", "out"),
    (("iklan", "ads", "promosi", "endorse", "marketing"), "6400", "out"),
    (("kemasan", "packing", "plastik", "kardus", "lakban", "perlengkapan", "atk"), "6500", "out"),
    (("listrik", "pln", "air", "pdam", "internet", "wifi", "pulsa", "telepon"), "6600", "out"),
    (("ongkir", "ongkos kirim", "ekspedisi", "kurir", "bensin", "bbm", "parkir", "tol", "transport"), "6700", "out"),
    (("langganan", "aplikasi", "software", "subscription"), "6800", "out"),
    (("admin bank", "biaya bank", "biaya admin", "biaya transfer"), "8100", "out"),
    (("bunga",), "8200", "out"),
    (("bunga", "jasa giro"), "7100", "in"),
    (("modal", "setoran pemilik", "tambahan modal"), "3100", "in"),
    (("prive", "ambil pribadi", "pengambilan pemilik", "keperluan pribadi"), "3200", "out"),
    (("utang supplier", "hutang supplier", "bayar supplier", "utang dagang", "hutang dagang", "utang usaha",
      "hutang usaha", "pelunasan pembelian"), "2300", "out"),
    (("piutang", "pelunasan pelanggan", "bayar utang pelanggan", "tagihan pelanggan"), "1250", "in"),
    (("pinjaman", "cicilan", "angsuran", "utang bank"), "2500", ""),
    (("penjualan", "jualan", "omzet", "omset", "pendapatan usaha"), "4100", "in"),
    (("pendapatan lain", "lain-lain masuk"), "7100", "in"),
]


class CashImportError(ValueError):
    pass


@dataclass
class Row:
    number: int
    on: date | None
    note: str
    direction: str            # "in" | "out"
    amount: Decimal | None
    category: str
    account_text: str
    contact: str
    bank_account: object = None
    code: str = ""
    fingerprint: str = ""
    duplicate: bool = False
    transfer_with: object = None     # the other money account when the category means a transfer
    other_side: bool = False         # the second row of a transfer written on both accounts
    errors: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.errors


def _find(headers, key):
    return next((name for name in HEADERS[key] if name in headers), None)


def rows_from_file(upload):
    headers, rows = read_rows(upload, max_rows=MAX_ROWS)
    cols = {key: _find(headers, key) for key in HEADERS}
    if not cols["date"] or not (cols["in"] or cols["out"] or cols["amount"]):
        raise CashImportError("Kolom wajib: Tanggal dan Masuk / Keluar (atau Jumlah dengan Jenis).")
    out = []
    for number, row in enumerate(rows, 2):
        def get(key, row=row):
            return (row.get(cols[key]) or "").strip() if cols[key] else ""
        money_in, money_out = get("in"), get("out")
        if not money_in and not money_out and get("amount"):
            value = get("amount")
            negative = value.startswith(("-", "("))
            if negative or any(word in get("type").lower() for word in OUT_WORDS):
                money_out = value.lstrip("-(").rstrip(")")
            else:
                money_in = value
        out.append((number, get("date"), get("note"), money_in, money_out, get("category"), get("account"),
                    get("contact")))
    return out


def rows_from_text(text):
    """Pasted rows ``tanggal; keterangan; masuk; keluar; kategori; rekening; kontak``."""
    out = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))] + [""] * 7
        if number == 1 and cells[0].lower() in HEADERS["date"]:
            continue
        out.append((number, *cells[:7]))
    return out


def suggest(category, note, direction, accounts):
    """An account code for a category: its own code or name, else the first ``KEYWORDS`` match. "" when unsure."""
    text = (category or "").strip().lower()
    if text in accounts and not is_cash_code(text):
        return text
    by_name = {account.name.lower(): code for code, account in accounts.items()}
    if text in by_name and not is_cash_code(by_name[text]):
        return by_name[text]
    words = f"{text} {(note or '').lower()}"
    for keys, code, way in KEYWORDS:
        if way in ("", direction) and any(key in words for key in keys):
            return code
    return ""


def _key(category, direction):
    return f"{direction}:{(category or '').strip().lower()}"


def _fingerprint(store, bank_account, row):
    raw = f"{store.pk}|{bank_account.pk}|{row.on}|{row.direction}|{row.amount}|{row.note.lower()}|{row.contact.lower()}"
    return "bk-" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def plan(store, raw_rows, *, default_account=None):
    """``[Row]`` ready to show: each row's money account, target account (from the saved mapping, else blank) and
    errors; rows imported before are marked ``duplicate``."""
    if len(raw_rows) > MAX_ROWS:
        raise CashImportError(f"Paling banyak {MAX_ROWS} baris sekali impor; bagi filenya.")
    chart_of_accounts(store)
    banks = list(bank.bank_accounts(store))
    saved = {c.key: c.account.code for c in CashCategory.objects.filter(store=store).select_related("account")}
    out = []
    for number, day, note, money_in, money_out, category, account_text, contact in raw_rows:
        value_in = parse_amount(money_in) if money_in else None
        value_out = parse_amount(money_out) if money_out else None
        direction = "out" if value_out else "in"
        amount = value_out if value_out else value_in
        row = Row(number, parse_date(day) if day else None, (note or category or "")[:200], direction, amount,
                  (category or "").strip()[:80], (account_text or "").strip(), (contact or "").strip()[:160])
        if not day or row.on is None:
            row.errors.append(f"tanggal “{day}” tidak terbaca")
        if (money_in and value_in is None) or (money_out and value_out is None):
            row.errors.append("jumlah tidak terbaca")
        elif value_in and value_out:
            row.errors.append("isi Masuk atau Keluar, bukan keduanya")
        elif not amount or amount <= 0:
            row.errors.append("jumlah kosong")
        if row.account_text:
            low = row.account_text.lower()
            row.bank_account = next((b for b in banks if low in {b.name.lower(), b.account.code,
                (b.account_number or "").lower()}), None)
            if row.bank_account is None:
                row.errors.append(f"rekening “{row.account_text}” tidak ada di Kas & bank")
        else:
            row.bank_account = default_account
            if default_account is None:
                row.errors.append("pilih rekening")
        row.code = saved.get(_key(row.category, direction), "")
        if row.code and is_cash_code(row.code):
            row.transfer_with = next((b for b in banks if b.account.code == row.code), None)
            if row.transfer_with is None:
                row.errors.append("rekening tujuan transfer tidak ada di Kas & bank")
            elif row.bank_account is not None and row.transfer_with.pk == row.bank_account.pk:
                row.errors.append("transfer ke rekening yang sama")
        if row.bank_account is not None and row.amount and row.on:
            row.fingerprint = (_transfer_fingerprint(store, row) if row.transfer_with is not None
                else _fingerprint(store, row.bank_account, row))
        out.append(row)
    found = set(CashTransaction.objects.filter(store=store, voided=False, reference__in=[r.fingerprint for r in out
        if r.fingerprint]).values_list("reference", flat=True))
    seen = set()
    for row in out:
        if row.fingerprint and (row.fingerprint in found or row.fingerprint in seen):
            row.duplicate = row.fingerprint in found
            if row.fingerprint in seen and not row.duplicate:
                if row.transfer_with is not None:
                    row.duplicate = row.other_side = True    # the same transfer written on the other account
                else:
                    row.fingerprint = f"{row.fingerprint}-{row.number}"   # the same line twice in one file: both stand
        seen.add(row.fingerprint)
    return out


def _transfer_fingerprint(store, row):
    """The same for both rows of one transfer (out of A on one line, into B on another)."""
    pair = sorted([row.bank_account.pk, row.transfer_with.pk])
    raw = f"{store.pk}|transfer|{pair[0]}|{pair[1]}|{row.on}|{row.amount}"
    return "bk-" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def categories(store, rows):
    """The distinct (direction, category) of the rows with their saved or suggested account:
    ``[{"key", "direction", "category", "rows", "total", "code", "suggested"}]``."""
    accounts = chart_of_accounts(store)
    found = {}
    for row in rows:
        if not row.amount:
            continue
        key = _key(row.category, row.direction)
        item = found.setdefault(key, {"key": key, "direction": row.direction, "category": row.category or "(kosong)",
            "rows": 0, "total": Decimal(0), "code": row.code, "note": row.note, "own": set()})
        item["rows"] += 1
        if row.bank_account is not None:
            item["own"].add(row.bank_account.pk)
        item["total"] += row.amount
    for item in found.values():
        item["suggested"] = (item["code"] or _transfer_suggestion(store, item["category"], item["note"], item["own"])
            or suggest(item["category"], item["note"], item["direction"], accounts))
    return sorted(found.values(), key=lambda i: (i["direction"], -i["total"]))


@transaction.atomic
def save_categories(store, choices):
    """``choices`` maps a category key to an account code; an empty code is skipped. Cash accounts are refused."""
    accounts = chart_of_accounts(store)
    for key, code in choices.items():
        if not code:
            continue
        if code not in accounts or (is_cash_code(code) and not any(b.account.code == code
                for b in bank.bank_accounts(store))):
            raise CashImportError("Pilih akun lawan untuk setiap kategori.")
        direction, _sep, category = key.partition(":")
        CashCategory.objects.update_or_create(store=store, key=key, defaults={"account": accounts[code],
            "direction": direction, "category": category[:80]})


def problems(rows):
    """Rows that stop the import: their own errors, or a category without an account."""
    out = [r for r in rows if not r.duplicate and (r.errors or not r.code)]
    return out


@transaction.atomic
def create_all(store, rows, *, actor=None):
    """Every new row as a Terima uang / Kirim uang, or none. Rows imported before are left out."""
    stop = problems(rows)
    if stop:
        row = stop[0]
        raise CashImportError(f"Baris {row.number}: " + ("; ".join(row.errors) if row.errors
            else f"kategori “{row.category or '(kosong)'}” belum punya akun"))
    made = []
    for row in rows:
        if row.duplicate:
            continue
        try:
            if row.transfer_with is not None:
                source, target = ((row.bank_account, row.transfer_with) if row.direction == "out"
                    else (row.transfer_with, row.bank_account))
                made.append(bank.record_cash_transaction(store, kind=CashTransaction.TRANSFER, bank_account=source,
                    to_bank_account=target, amount=row.amount, date=row.on, reference=row.fingerprint,
                    description=(row.note or row.category)[:300], actor=actor))
                continue
            made.append(bank.record_cash_transaction(store, kind=CashTransaction.RECEIVE if row.direction == "in"
                else CashTransaction.SPEND, bank_account=row.bank_account, date=row.on,
                lines=[(row.code, row.note or row.category, row.amount)], contact=row.contact,
                reference=row.fingerprint, description=(row.note or row.category)[:300], actor=actor))
        except bank.BankError as error:
            raise CashImportError(f"Baris {row.number}: {error}") from error
    return made


def sales_warning(rows):
    """Money in booked as sales (4100) without an invoice: no stock leaves and no customer is billed."""
    total = sum((r.amount for r in rows if not r.duplicate and r.code == "4100" and r.amount), Decimal(0))
    return total


def account_choices(store):
    """``[(code, label)]`` a category may go to: a transfer with another money account, or any other account."""
    transfers = [(b.account.code, f"Transfer ↔ {b.name}") for b in bank.bank_accounts(store)]
    return transfers + [(a.code, f"{a.code} {a.name}") for a in Account.objects.filter(store=store).order_by("code")
            if not is_cash_code(a.code) and a.code not in CONTROL_ACCOUNTS]


TRANSFER_WORDS = ("transfer", "tarik tunai", "setor tunai", "setor ke", "pindah dana", "pindah saldo", "top up",
                  "topup", "isi saldo")


def _transfer_suggestion(store, category, note, own=()):
    """A transfer category points at another money account: the one its words name ("Setor ke BCA"), else for
    "tarik tunai" the only cash account and for "setor" the only bank account. Never the rows' own account."""
    text = f"{category} {note}".lower()
    if not any(word in text for word in TRANSFER_WORDS):
        return ""
    others = [b for b in bank.bank_accounts(store) if b.pk not in own]
    named = [b for b in others if b.name.lower() in text]
    if len(named) == 1:
        return named[0].account.code
    kind = "cash" if "tarik" in text else "bank" if "setor" in text else ""
    fitting = [b for b in others if b.kind == kind]
    if kind and len(fitting) == 1:
        return fitting[0].account.code
    return others[0].account.code if len(others) == 1 else ""     # only one other money account: that one


