"""Impor tagihan pembelian: many supplier bills in one go, every one through ``payables.create_bill`` (and
``receive_bill`` for the goods), so each is an ordinary bill with its journal, stock and average cost.

Rows are ``no. tagihan; supplier; tanggal; jatuh tempo; SKU atau keterangan; jumlah; harga; diskon; PPN; catatan``
(tab or ``;``). Rows with the same supplier and bill number are one bill. "SKU atau keterangan" is a product or variant
SKU / barcode (goods: they go on the shelf when received) or else the text of a cost line. A bill with goods books to
Persediaan (1400); a bill without goods books to the account chosen on the page. PPN is per bill (the first filled
cell), or 11% of the lines when the page says so. ``plan`` checks everything and writes nothing; ``create_all`` makes
every bill or none."""
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting.ledger import LedgerError
from apps.accounting.opening_paste import parse_amount, parse_date
from apps.catalog.models import ProductVariant

from .models import BILL_CATEGORIES, Bill, Supplier
from .payables import PayableError, create_bill, receive_bill

ZERO = Decimal(0)
MAX_BILLS = 300
VAT_RATE = Decimal("0.11")
COLUMNS = ["No. tagihan", "Supplier (kode atau nama)", "Tanggal", "Jatuh tempo", "SKU atau keterangan", "Jumlah",
    "Harga", "Diskon", "PPN", "Catatan"]
HEADER_WORDS = {"no. tagihan", "no tagihan", "nomor", "nomor tagihan", "no", "number"}


class BillImportError(ValueError):
    pass


@dataclass
class PlannedBill:
    key: tuple
    supplier: Supplier | None
    supplier_name: str
    number: str
    bill_date: date
    due_date: date | None = None
    lines: list = field(default_factory=list)
    tax: Decimal | None = None
    notes: str = ""
    errors: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    new_supplier: bool = False

    @property
    def ok(self):
        return not self.errors

    @property
    def subtotal(self):
        return sum((line["qty"] * line["unit_price"] for line in self.lines), ZERO)

    @property
    def has_goods(self):
        return any(line.get("sku") for line in self.lines)

    @property
    def total(self):
        return self.subtotal + (self.tax or ZERO)


def find_supplier(store, text):
    text = (text or "").strip()
    if not text:
        return None
    found = Supplier.objects.filter(store=store)
    return found.filter(code__iexact=text).first() or found.filter(name__iexact=text).first()


def _goods(store):
    """``{code: (product, variant)}`` by SKU, variant SKU and barcode."""
    from apps.tax.invoice_batch import _products
    out = {}
    for code, found in _products(store).items():
        out[code] = (found.product, found) if isinstance(found, ProductVariant) else (found, None)
    return out


def plan(store, text, *, add_vat=False):
    goods, plans, order = _goods(store), {}, []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        if not order and cells and cells[0].lower() in HEADER_WORDS:
            continue
        cells += [""] * (10 - len(cells))
        ref, who, day, due, item, qty_text, price_text, disc_text, vat_text, note = cells[:10]
        supplier = find_supplier(store, who)
        key = ((supplier.pk if supplier else who.lower()), ref.lower() or f"baris-{number}")
        planned = plans.get(key)
        if planned is None:
            on = parse_date(day) if day else timezone.localdate()
            planned = PlannedBill(key=key, supplier=supplier, supplier_name=(supplier.name if supplier else who)[:160],
                number=ref[:40], bill_date=on or timezone.localdate(), due_date=parse_date(due) if due else None,
                notes=note[:300], new_supplier=supplier is None and bool(who))
            if not who:
                planned.errors.append(f"baris {number}: supplier wajib diisi")
            if day and on is None:
                planned.errors.append(f"baris {number}: tanggal “{day}” tidak terbaca (pakai 31/12/2026)")
            if due and planned.due_date is None:
                planned.errors.append(f"baris {number}: jatuh tempo “{due}” tidak terbaca")
            if supplier and ref and Bill.objects.filter(store=store, supplier=supplier, number__iexact=ref).exclude(
                    status=Bill.STATUS_VOID).exists():
                planned.errors.append(f"baris {number}: tagihan {ref} dari {supplier.name} sudah ada")
            plans[key] = planned
            order.append(key)
        planned.rows.append(number)
        if vat_text and planned.tax is None:
            tax = parse_amount(vat_text)
            if tax is None or tax < 0:
                planned.errors.append(f"baris {number}: PPN “{vat_text}” tidak terbaca")
            else:
                planned.tax = tax
        if not item:
            if not vat_text:
                planned.errors.append(f"baris {number}: isi SKU barang atau keterangan biaya")
            continue
        qty = parse_amount(qty_text) if qty_text else Decimal(1)
        if qty is None or qty <= 0:
            planned.errors.append(f"baris {number}: jumlah “{qty_text}” tidak terbaca")
            continue
        product, variant = goods.get(item.lower(), (None, None))
        if product is not None and product.variants.filter(is_active=True).exists() and variant is None:
            planned.errors.append(f"baris {number}: {product.sku} punya varian; tulis SKU variannya")
            continue
        if price_text:
            price = parse_amount(price_text)
            if price is None or price < 0:
                planned.errors.append(f"baris {number}: harga “{price_text}” tidak terbaca")
                continue
        elif product is not None and (variant.cost_price if variant and variant.cost_price else product.cost_price):
            price = variant.cost_price if variant and variant.cost_price else product.cost_price
        else:
            planned.errors.append(f"baris {number}: isi harga beli “{item}”")
            continue
        discount = parse_amount(disc_text) if disc_text else ZERO
        if discount is None or discount < 0 or discount > qty * price:
            planned.errors.append(f"baris {number}: diskon “{disc_text}” tidak terbaca atau melebihi harga baris")
            continue
        if product is not None and qty != qty.to_integral_value():
            planned.errors.append(f"baris {number}: jumlah barang harus bilangan bulat")
            continue
        unit = ((qty * price - discount) / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        code = (variant.sku if variant else product.sku) if product is not None else ""
        planned.lines.append({"description": (product.name + (f" {variant.name}" if variant else "")) if product
            else item[:200], "qty": qty, "unit_price": unit, "sku": code})
    found = [plans[key] for key in order]
    for planned in found:
        if not planned.lines and not planned.errors:
            planned.errors.append("tidak ada baris barang atau biaya")
        if planned.tax is None:
            from apps.tax.services import vat_amount  # whole rupiah, rounded down, as a faktur
            planned.tax = vat_amount(planned.subtotal, VAT_RATE * 100) if add_vat else ZERO
        if planned.due_date is None and planned.supplier is not None and planned.supplier.payment_terms_days:
            planned.due_date = planned.bill_date + timedelta(days=planned.supplier.payment_terms_days)
        if planned.due_date and planned.due_date < planned.bill_date:
            planned.errors.append("jatuh tempo sebelum tanggal tagihan")
    return found


def summary(plans):
    good = [p for p in plans if p.ok]
    return {"count": len(plans), "ready": len(good), "bad": len(plans) - len(good),
        "total": sum((p.total for p in good), ZERO), "goods": sum(1 for p in good if p.has_goods),
        "new_suppliers": sorted({p.supplier_name for p in plans if p.new_supplier})}


@transaction.atomic
def create_all(store, plans, *, actor=None, receive=True, warehouse=None, cost_category="6900"):
    """Make every planned bill, or none: ``[Bill]``. A supplier not here yet is added by name. Bills with goods
    book to Persediaan and, with ``receive``, put the goods on the shelf (``warehouse`` or the first one)."""
    if not plans:
        raise BillImportError("Tidak ada tagihan untuk dibuat.")
    if len(plans) > MAX_BILLS:
        raise BillImportError(f"Paling banyak {MAX_BILLS} tagihan sekali impor; bagi daftarnya.")
    bad = next((p for p in plans if not p.ok), None)
    if bad:
        raise BillImportError(f"{_label(bad)}: {bad.errors[0]}.")
    if cost_category not in dict(BILL_CATEGORIES):
        raise BillImportError("Pilih akun untuk tagihan tanpa barang.")
    made, added = [], {}
    for planned in plans:
        supplier = planned.supplier or added.get(planned.supplier_name.lower())
        if supplier is None:
            supplier = Supplier.objects.filter(store=store, name__iexact=planned.supplier_name).first() or \
                Supplier.objects.create(store=store, name=planned.supplier_name)
            added[planned.supplier_name.lower()] = supplier
        try:
            bill = create_bill(store, supplier=supplier, lines=[dict(line) for line in planned.lines],
                bill_date=planned.bill_date, due_date=planned.due_date, number=planned.number, tax=planned.tax,
                category="1400" if planned.has_goods else cost_category, notes=planned.notes or "Impor tagihan",
                actor=actor)
            if receive and planned.has_goods:
                receive_bill(bill, warehouse=warehouse, actor=actor)
        except (PayableError, LedgerError) as error:
            raise BillImportError(f"{_label(planned)}: {error}") from error
        made.append(bill)
    return made


def _label(planned):
    where = f"tagihan {planned.number}" if planned.number else f"baris {planned.rows[0]}" if planned.rows else "tagihan"
    return f"{where} ({planned.supplier_name})"


# File columns → paste columns. Ours (Indonesian), and the names Accurate's purchase invoice file uses.
FILE_ALIASES = {
    "ref": ("no. tagihan", "no tagihan", "nomor tagihan", "no. faktur", "nomor faktur", "number", "invoice no",
            "no. invoice supplier"),
    "supplier": ("supplier", "kode supplier", "nama supplier", "pemasok", "vendor no", "vendor", "kode pemasok",
                 "id pemasok"),
    "date": ("tanggal", "tgl", "date", "invoice date"),
    "due": ("jatuh tempo", "due date"),
    "item": ("sku", "sku atau keterangan", "kode barang", "item:item no", "barang", "keterangan"),
    "qty": ("jumlah", "qty", "kuantitas", "item:quantity"),
    "price": ("harga", "harga beli", "harga satuan", "item:unitprice", "unit price"),
    "discount": ("diskon", "item:item discount (rp)", "discount"),
    "vat": ("ppn", "pajak", "tax", "vat"),
    "note": ("catatan", "description", "keterangan tagihan", "notes"),
}


def rows_from_file(upload):
    """``(text, notes)``: paste rows from an uploaded sheet (our template or Accurate's purchase invoice file, where a
    row without a supplier continues the bill above and an expense row is a cost line under its name)."""
    from apps.shops.tabular import read_rows

    headers, rows = read_rows(upload)
    pick = {ours: next((name for name in names if name in headers), None) for ours, names in FILE_ALIASES.items()}
    if not pick["supplier"] or not (pick["item"] or "expense:expense value" in headers):
        raise ValueError("Kolom wajib: Supplier dan SKU (atau keterangan). Gunakan template yang bisa diunduh di "
                         "halaman ini.")
    accurate = "vendor no" in headers
    out, notes, head = [], [], {}

    def cell(row, key):
        return (row.get(pick[key]) or "").strip() if pick[key] else ""

    for row in rows:
        if not accurate or cell(row, "supplier"):
            head = {key: cell(row, key) for key in ("ref", "supplier", "date", "due", "note")}
        if not head.get("supplier"):
            continue
        item = cell(row, "item")
        if item:
            out.append([head["ref"], head["supplier"], head["date"], head["due"], item, cell(row, "qty"),
                cell(row, "price"), cell(row, "discount"), cell(row, "vat"), head["note"]])
        fee = (row.get("expense:expense value") or "").strip()
        if fee and fee not in {"0", "0.0"}:
            out.append([head["ref"], head["supplier"], head["date"], head["due"],
                (row.get("expense:expense name") or "Biaya lain").strip(), "1", fee, "", "", head["note"]])
    if accurate:
        notes.append("Berkas faktur pembelian dari sistem lama: baris tanpa nomor pemasok melanjutkan tagihan di atasnya; "
                     "biaya lain menjadi baris biaya di tagihan. Periksa PPN, sistem lama menghitungnya per faktur.")
    if not out:
        raise ValueError("Tidak ada baris tagihan yang bisa dibaca di file ini.")
    clean = [[" ".join(str(c).split()) for c in line] for line in out]
    return "\n".join("\t".join(line) for line in clean), notes
