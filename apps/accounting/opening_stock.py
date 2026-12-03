"""Saldo awal › Stok per gudang: the stock the old system held on the cut-off date, per item and location.

Rows are ``SKU; gudang; jumlah; harga pokok`` (tab or ``;``, or an Excel file with those headers; Accurate's
"Kuantitas barang per gudang" columns are read too). A SKU may be a product, a size (variant) or an alias saved on
Buat banyak invoice; a parent that has sizes is refused. The warehouse is found by name or code and made when new.
Each row sets that location's quantity through ``stock_adjustments.set_quantity``: before the books start it is a
movement only (Saldo awal or the Accurate trial balance books its value), afterwards a Penyesuaian "Stok lama belum
tercatat". A harga pokok sets the item's cost before the books start (afterwards cost comes from documents, so a
different one is refused). ``plan`` checks everything and writes nothing; ``apply`` does every row or none."""
import re
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.shops.tabular import read_rows

from .opening_paste import parse_amount
from .stock_adjustments import AdjustmentError, books_started, set_quantity

HEADERS = {"sku": ("sku", "kode barang", "no. barang", "item no", "kode", "sku varian"),
           "warehouse": ("gudang", "nama gudang", "warehouse", "lokasi", "kode gudang"),
           "quantity": ("jumlah", "kuantitas", "qty", "stok", "quantity", "saldo kuantitas"),
           "cost": ("harga pokok", "biaya rata-rata", "cost", "harga beli rata-rata", "hpp per unit", "cost price")}


class OpeningStockError(ValueError):
    pass


@dataclass
class Row:
    number: int
    sku: str
    warehouse_text: str
    quantity: int | None
    cost: Decimal | None
    item: object = None
    warehouse: object = None
    current: int = 0
    error: str = ""


def rows_from_text(text):
    out = []
    for number, raw in enumerate((text or "").splitlines(), start=1):
        if not raw.strip():
            continue
        cells = [c.strip() for c in (raw.split("\t") if "\t" in raw else raw.split(";"))] + [""] * 4
        if number == 1 and cells[0].lower() in HEADERS["sku"]:
            continue
        out.append((number, *cells[:4]))
    return out


def rows_from_file(upload):
    headers, rows = read_rows(upload)
    found = {field: next((h for h in names if h in headers), None) for field, names in HEADERS.items()}
    if not found["sku"] or not found["quantity"]:
        raise OpeningStockError("Kolom wajib: SKU (Kode barang) dan Jumlah. Gudang dan Harga pokok opsional.")
    return [(number, row.get(found["sku"], ""), row.get(found["warehouse"], "") if found["warehouse"] else "",
             row.get(found["quantity"], ""), row.get(found["cost"], "") if found["cost"] else "")
            for number, row in enumerate(rows, 2)]


def _warehouse(store, text, made):
    text = (text or "").strip()
    if not text:
        return Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id").first()
    found = Warehouse.objects.filter(store=store).filter(name__iexact=text).first() or Warehouse.objects.filter(
        store=store, code__iexact=text).first()
    return found or made.get(text.lower())


def plan(store, raw_rows):
    """``[Row]`` with each row's item, location, current quantity and error. A new warehouse name is noted, made by
    ``apply``."""
    from apps.tax.invoice_batch import _products
    products = _products(store)
    started = books_started(store)
    out, seen = [], {}
    for number, sku, where, quantity, cost in raw_rows:
        sku = (sku or "").strip()
        qty = parse_amount(quantity) if (quantity or "").strip() else None
        cost_v = parse_amount(cost) if (cost or "").strip() else None
        row = Row(number, sku, (where or "").strip(), int(qty) if qty is not None and qty == int(qty) else None, cost_v)
        item = products.get(sku.lower())
        row.item = item
        if not sku:
            row.error = "SKU kosong"
        elif item is None:
            row.error = f"SKU {sku} tidak ada di katalog"
        elif isinstance(item, Product) and item.variants.filter(is_active=True).exists():
            row.error = f"{item.sku} punya varian; tulis SKU ukurannya"
        elif row.quantity is None or row.quantity < 0:
            row.error = f"jumlah “{quantity}” harus bilangan bulat nol atau lebih"
        elif cost and (cost_v is None or cost_v < 0):
            row.error = f"harga pokok “{cost}” tidak terbaca"
        elif started and cost_v is not None and cost_v != _cost(item):
            row.error = "pembukuan sudah berjalan: harga pokok tidak bisa diubah dari sini"
        warehouse = _warehouse(store, row.warehouse_text, {})
        row.warehouse = warehouse
        key = (sku.lower(), warehouse.pk if warehouse else (row.warehouse_text or "").lower())
        if not row.error and key in seen:
            row.error = f"SKU dan gudang yang sama sudah ada di baris {seen[key]}"
        if not row.error:
            seen.setdefault(key, number)
        if not row.error and warehouse is not None:
            row.current = _at(item, warehouse)
        out.append(row)
    return out


def _cost(item):
    return item.cost_price if item.cost_price is not None else (item.product.cost_price if isinstance(
        item, ProductVariant) else None)


def _at(item, warehouse):
    from apps.orders.variant_stock import at
    if isinstance(item, ProductVariant):
        return at(item, warehouse)
    level = InventoryLevel.objects.filter(warehouse=warehouse, product=item).first()
    return level.on_hand if level else 0


def _code(store, name):
    base = re.sub(r"[^A-Z0-9]", "", name.upper())[:8] or "GDG"
    code, n = base, 1
    while Warehouse.objects.filter(store=store, code=code).exists():
        n += 1
        code = f"{base[:6]}{n}"
    return code


@transaction.atomic
def apply(store, rows, *, actor=None):
    """Set every row's quantity (and cost) or none. Returns ``(rows changed, warehouses made)``."""
    bad = next((row for row in rows if row.error), None)
    if bad:
        raise OpeningStockError(f"Baris {bad.number}: {bad.error}.")
    made, changed = {}, 0
    for row in rows:
        warehouse = row.warehouse
        if warehouse is None:
            key = row.warehouse_text.lower()
            warehouse = made.get(key) or _warehouse(store, row.warehouse_text, made)
            if warehouse is None:
                warehouse = Warehouse.objects.create(store=store, name=row.warehouse_text[:120],
                    code=_code(store, row.warehouse_text))
                made[key] = warehouse
        item = row.item
        if row.cost is not None and row.cost != _cost(item):
            type(item).objects.filter(pk=item.pk).update(cost_price=row.cost)
            item.cost_price = row.cost
        try:
            if isinstance(item, ProductVariant):
                result = set_quantity(store, new_quantity=row.quantity, variant=ProductVariant.objects.get(pk=item.pk),
                    warehouse=warehouse, reason="opening", notes="Stok awal per gudang", actor=actor)
            else:
                level, _ = InventoryLevel.objects.get_or_create(warehouse=warehouse, product=item,
                    defaults={"on_hand": 0})
                result = set_quantity(store, new_quantity=row.quantity, level=level, reason="opening",
                    notes="Stok awal per gudang", actor=actor)
        except AdjustmentError as error:
            raise OpeningStockError(f"Baris {row.number}: {error}") from error
        if result is not None or row.quantity != row.current:
            changed += 1
    return changed, list(made.values())


def total_value(rows):
    return sum((Decimal(row.quantity or 0) * (row.cost if row.cost is not None else (_cost(row.item) or 0))
        for row in rows if not row.error), Decimal(0))
