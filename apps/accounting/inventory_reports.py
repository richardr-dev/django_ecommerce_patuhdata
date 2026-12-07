"""Inventory reports that read straight from the movement ledger and the books: the stock card of an
item, slow-moving stock, and the inventory close picture (everything that must be settled before the
books of a month are locked)."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Case, F, IntegerField, Max, Q, Value, When

from apps.catalog.models import InventoryLevel
from apps.orders.models import InventoryMovement

ZERO = Decimal(0)
OUT_KINDS = ("commit", "deficit", "purchase_return", "consign_out")

# What a movement does to the count the stock card and Mutasi persediaan show. The shelf never goes below zero, but
# a sale beyond it is still a sale: "deficit" takes its units off the count on the invoice date (so the count can go
# negative), "deficit_release" puts them back when that sale is voided or edited, and "deficit_cover" (a receipt's
# units settling the minus) changes nothing, because the receipt itself already added them. Every other movement
# counts what it did to the shelf.
LEDGER_DELTA = Case(
    When(kind="deficit", then=-F("quantity")),
    When(kind="deficit_release", then=F("quantity")),
    When(kind="deficit_cover", then=Value(0)),
    default=F("new_on_hand") - F("previous_on_hand"), output_field=IntegerField())


def ledger_moves(queryset):
    """The movements that change the counted stock (see ``LEDGER_DELTA``), annotated with ``ledger_delta``."""
    return (queryset.filter(~Q(new_on_hand=F("previous_on_hand")) | Q(kind__in=("deficit", "deficit_release")))
        .exclude(kind="deficit_cover").annotate(ledger_delta=LEDGER_DELTA))


def stock_card(store, product, *, start=None, end=None, variant=None, warehouse=None):
    """Every movement that changed the count of ``product`` (reservations do not), oldest first, with the signed
    quantity and the running total across all warehouses (``LEDGER_DELTA``: a sale beyond the shelf counts on its
    invoice date, so the balance can go below zero). ``opening`` is the stock before ``start``. ``variant`` narrows it
    to that one SKU, ``warehouse`` to one location."""
    scope = Q(variant=variant) if variant is not None else (
        Q(inventory_level__product=product) | Q(variant__product=product))
    moves = InventoryMovement.objects.filter(store=store).filter(scope)
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(warehouse=warehouse))
    moves = (ledger_moves(moves)
        .select_related("inventory_level__warehouse", "warehouse", "actor", "order_item__order__invoice")
        .order_by("created_at", "id"))
    rows, running, opening = [], 0, 0
    for move in moves:
        delta = move.ledger_delta
        day = move.created_at.date()
        if start and day < start:
            running += delta
            opening = running
            continue
        if end and day > end:
            continue
        running += delta
        rows.append({"move": move, "date": day, "url": document_url(move), "in": max(0, delta), "out": -delta if delta < 0 else 0,
            "balance": running, "warehouse": move.inventory_level.warehouse.name if move.inventory_level_id else (
                move.warehouse.name if move.warehouse_id else "varian")})
    return {"rows": rows, "opening": opening, "closing": running,
        "total_in": sum(r["in"] for r in rows), "total_out": sum(r["out"] for r in rows)}


# Movements that only hold or free units for an order: they change no count, so the stock log leaves them out.
RESERVATION_KINDS = ("reserve", "release")


def movement_log(store, *, query="", warehouse=None, direction="", kind="", start=None, end=None, source=None):
    """Every stock movement of the company, newest first: the masuk / keluar log of Riwayat stok. Each row carries its
    SKU, the signed quantity that changed the count (``LEDGER_DELTA``: a sale beyond the shelf is keluar on its date),
    the location's figure after it, who, why and the document. Reservations are left out (they change no count);
    a return kept off the shelf (rusak / promosi) is listed with nothing in or out. ``direction`` "in" / "out"."""
    moves = InventoryMovement.objects.filter(store=store).exclude(kind__in=RESERVATION_KINDS)
    if query:
        moves = moves.filter(Q(inventory_level__product__sku__icontains=query)
            | Q(inventory_level__product__name__icontains=query) | Q(variant__sku__icontains=query)
            | Q(variant__product__name__icontains=query) | Q(variant__name__icontains=query))
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(warehouse=warehouse))
    if kind:
        moves = moves.filter(kind=kind)
    if start:
        moves = moves.filter(created_at__date__gte=start)
    if end:
        moves = moves.filter(created_at__date__lte=end)
    if source:
        moves = moves.filter(source_type=source[0], source_id=str(source[1]))
    moves = moves.annotate(ledger_delta=LEDGER_DELTA).exclude(Q(ledger_delta=0) & ~Q(kind="return_kept"))
    if direction == "in":
        moves = moves.filter(ledger_delta__gt=0)
    elif direction == "out":
        moves = moves.filter(ledger_delta__lt=0)
    return (moves.select_related("inventory_level__product", "inventory_level__warehouse", "variant__product",
        "warehouse", "actor", "order_item__order__invoice").order_by("-created_at", "-id"))


def log_row(move):
    """One stock log row as the page and the export show it."""
    product = move.variant.product if move.variant_id else (move.inventory_level.product if move.inventory_level_id
        else None)
    place = move.inventory_level.warehouse if move.inventory_level_id else move.warehouse
    delta = move.ledger_delta
    return {"move": move, "sku": move.variant.sku if move.variant_id else (product.sku if product else ""),
        "name": (f"{product.name} · {move.variant.name}" if move.variant_id else (product.name if product else "")),
        "product": product, "warehouse": place.name if place else "", "in": max(0, delta),
        "out": -delta if delta < 0 else 0, "after": move.new_on_hand, "url": document_url(move),
        "kept": move.kind == "return_kept", "short": move.kind == "deficit"}


DOCUMENT_URLS = {"stock_adjustment": "merchant-stock-adjustment", "stock_count": "merchant-stock-count",
    "goods_receipt": "merchant-goods-receipt", "bill": "merchant-bill-detail", "credit_note": "merchant-credit-note-detail",
    "delivery": "merchant-delivery-detail", "debit_note": "merchant-debit-note", "stock_request": "merchant-stock-request",
    "ic_transfer": "merchant-intercompany-detail"}


def document_url(move):
    """The page of the document behind a movement (a sale opens its invoice), or "" when there is none to open."""
    from django.urls import NoReverseMatch, reverse
    try:
        if move.order_item_id:
            invoice = getattr(move.order_item.order, "invoice", None)
            return reverse("merchant-invoice", args=[invoice.pk]) if invoice else ""
        name = DOCUMENT_URLS.get(move.source_type)
        return reverse(name, args=[move.source_id]) if name and move.source_id else ""
    except (NoReverseMatch, ValueError):
        return ""


def slow_moving(store, *, days=90, today):
    """Products on the shelf that have not left it for ``days`` days (or never): the cash tied up in them."""
    cutoff = today - timedelta(days=days)
    # Only movements that took units off (a voided debit note puts its units back under the same kind).
    last = dict(InventoryMovement.objects.filter(store=store, kind__in=OUT_KINDS, inventory_level__isnull=False)
        .filter(Q(new_on_hand__lt=F("previous_on_hand")) | Q(kind="deficit"))
        .values("inventory_level__product_id").annotate(last=Max("created_at")).values_list("inventory_level__product_id", "last"))
    held = {}
    for level in InventoryLevel.objects.filter(warehouse__store=store, on_hand__gt=0).select_related("product"):
        held.setdefault(level.product_id, [level.product, 0])[1] += level.on_hand
    rows = []
    for product_id, (product, units) in held.items():
        when = last.get(product_id)
        if when is None or when.date() <= cutoff:
            cost = product.cost_price or ZERO
            rows.append({"product": product, "units": units, "cost": cost, "value": units * cost,
                "last_out": when.date() if when else None, "idle_days": (today - when.date()).days if when else None,
                "no_cost": product.cost_price is None})
    rows.sort(key=lambda r: -r["value"])
    return {"rows": rows, "value": sum((r["value"] for r in rows), ZERO), "days": days}


def close_picture(store, today):
    """What stands between today's books and a clean inventory close. Each item is
    ``{"title", "figure", "ok", "detail", "url_name"}``; ``ready`` is true when every item is ok."""
    from apps.orders import deficits
    from apps.orders.models import StockRequest

    from . import inventory, purchasing, receipts
    from .models import StockCount
    data = inventory.reconciliation(store)
    minus = deficits.summary(store)
    unbilled = receipts.unbilled(store).prefetch_related("lines")
    unbilled_value = sum((r.value for r in unbilled), ZERO)
    counts = StockCount.objects.filter(store=store, status=StockCount.DRAFT).count()
    sent = StockRequest.objects.filter(store=store, status=StockRequest.SENT).count()
    late = purchasing.overdue(store, today).count()
    items = [
        {"title": "Nilai persediaan di buku", "figure": data["book"], "kind": "money", "ok": True,
            "detail": "Saldo akun Persediaan barang.", "url_name": "merchant-inventory-value"},
        {"title": "Selisih buku dan stok", "figure": data["difference"], "kind": "money", "ok": data["difference"] == 0,
            "detail": "Buku dikurangi nilai stok, barang dalam perjalanan, dan stok minus. Harus nol.", "url_name": "merchant-inventory-value"},
        {"title": "Stok minus (nilai sementara)", "figure": minus["units"], "kind": "units", "ok": minus["units"] == 0,
            "detail": f"{minus['items']} barang, nilai sementara Rp{minus['value']:,.0f}".replace(",", "."), "url_name": "merchant-stock-minus"},
        {"title": "Penerimaan belum ditagih (GRNI)", "figure": unbilled_value, "kind": "money", "ok": True,
            "detail": f"{len(unbilled)} penerimaan menunggu tagihan supplier. Normal, tapi tinjau yang lama.", "url_name": "merchant-goods-receipts"},
        {"title": "Stok opname belum disetujui", "figure": counts, "kind": "units", "ok": counts == 0,
            "detail": "Hitungan yang masih berjalan menahan selisih yang belum dibukukan.", "url_name": "merchant-stock-counts"},
        {"title": "Kiriman antar gudang dalam perjalanan", "figure": sent, "kind": "units", "ok": sent == 0,
            "detail": "Sudah keluar dari satu gudang, belum diterima gudang tujuan.", "url_name": "merchant-stock-requests"},
        {"title": "Pesanan pembelian terlambat", "figure": late, "kind": "units", "ok": late == 0,
            "detail": "Barang diperkirakan sudah tiba tetapi belum diterima semua.", "url_name": "merchant-purchase-orders"},
    ]
    return {"items": items, "ready": all(item["ok"] for item in items), "reconciliation": data}


# Mutasi persediaan: which kinds of movement fall in which column, for the units part.
MUTATION_COLUMNS = [
    ("purchases", "Pembelian", ("receipt",)),
    ("returns", "Retur & batal jual", ("return", "deficit_release")),
    ("sales", "Penjualan", ("commit", "issue", "deficit")),
    ("supplier_returns", "Retur ke supplier", ("purchase_return",)),
    ("mitra", "Mitra (konsinyasi)", ("consign_out", "consign_in")),
    ("transfers", "Pindah gudang", ("transfer_in", "transfer_out")),
    ("adjustments", "Penyesuaian & opname", ("adjust", "opname")),
]
_COLUMN_OF = {kind: key for key, _label, kinds in MUTATION_COLUMNS for kind in kinds}

# The documents that move Persediaan (1400), for the rupiah part.
LEDGER_SOURCES = {
    "opening": "Saldo awal pembukuan", "bill": "Tagihan supplier", "goods_receipt": "Penerimaan barang (GRNI)",
    "invoice": "Penjualan (HPP)", "delivery": "Surat jalan", "delivery_cancel": "Surat jalan dibatalkan",
    "credit_note": "Nota kredit / retur penjualan", "return_exchange": "Tukar barang", "debit_note": "Nota debit / retur ke supplier",
    "stock_count": "Stok opname", "stock_adjustment": "Penyesuaian stok", "stock_revalue": "Koreksi HPP stok minus",
    "landed_cost": "Biaya perolehan (ongkos angkut, bea masuk)",
    "deficit": "Stok minus", "consignment": "Konsinyasi mitra", "consignment_move": "Kirim ke / kembali dari mitra",
    "ic_out": "Transfer antar brand (keluar)", "ic_in": "Transfer antar brand (masuk)", "ic_transfer": "Transfer antar brand",
    "stock_request": "Barang hilang dalam kiriman", "journal": "Jurnal manual", "jtemplate": "Jurnal berulang",
    "": "Jurnal tanpa dokumen",
}


def mutation(store, start, end, *, warehouse=None):
    """Mutasi persediaan for ``start``..``end``. Units per item (product, or variant) from the movement ledger:
    ``opening`` + one signed figure per column of ``MUTATION_COLUMNS`` = ``closing``. Rupiah from the books: the
    Persediaan (1400) balance at the start, what each kind of document added and took off, and the balance at the
    end. The two halves are separate on purpose: units come from the shelf, value from the ledger, and the inventory
    controls tie them. With ``warehouse`` only that location's units count (a variant's by the movement's warehouse;
    variant movements from before variants were stocked per warehouse have none and are left out)."""
    from django.db.models import Sum

    from .ledger import INVENTORY
    from .models import JournalLine

    delta = F("ledger_delta")
    moves = ledger_moves(InventoryMovement.objects.filter(store=store))
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(variant__isnull=False, warehouse=warehouse))
    names = ("inventory_level__product_id", "variant_id", "variant__product_id")
    items = {}

    def item(row):
        product_id = row["inventory_level__product_id"] or row["variant__product_id"]
        key = (product_id, row["variant_id"])
        if key not in items:
            items[key] = {"key": key, "opening": 0, "closing": 0, **{c: 0 for c, _l, _k in MUTATION_COLUMNS}}
        return items[key]

    for row in moves.filter(created_at__date__lt=start).values(*names).annotate(total=Sum(delta)):
        item(row)["opening"] += row["total"] or 0
    for row in moves.filter(created_at__date__range=(start, end)).values(*names, "kind").annotate(total=Sum(delta)):
        item(row)[_COLUMN_OF.get(row["kind"], "adjustments")] += row["total"] or 0
    from apps.catalog.models import Product, ProductVariant
    products = Product.objects.in_bulk({key[0] for key in items})
    variants = ProductVariant.objects.in_bulk({key[1] for key in items if key[1]})
    rows = []
    for (product_id, variant_id), row in items.items():
        row["closing"] = row["opening"] + sum(row[c] for c, _l, _k in MUTATION_COLUMNS)
        if not any(row[c] for c in ("opening", "closing", *_COLUMN_OF.values())):
            continue
        product, variant = products[product_id], variants.get(variant_id)
        row["name"] = f"{product.name} · {variant.name}" if variant else product.name
        row["sku"] = (variant.sku if variant and variant.sku else product.sku)
        row["product"] = product
        rows.append(row)
    rows.sort(key=lambda r: (r["name"].lower(), r["sku"]))
    used = [(c, label) for c, label, _k in MUTATION_COLUMNS if any(r[c] for r in rows)]
    unit_totals = {c: sum(r[c] for r in rows) for c in ("opening", "closing", *(c for c, _l, _k in MUTATION_COLUMNS))}
    for row in [*rows, unit_totals]:
        row["cells"] = [row[c] for c, _label in used]  # the columns that hold anything, in order, for the screen

    lines = JournalLine.objects.filter(entry__store=store, account__code=INVENTORY)
    before = lines.filter(entry__date__lt=start).aggregate(d=Sum("debit", default=ZERO), c=Sum("credit", default=ZERO))
    opening_value = before["d"] - before["c"]
    groups = {}
    for line in lines.filter(entry__date__range=(start, end)).values(
            "entry__source_type", "entry__reverses__source_type").annotate(d=Sum("debit"), c=Sum("credit")):
        kind = line["entry__reverses__source_type"] if line["entry__source_type"] == "reversal" else line["entry__source_type"]
        group = groups.setdefault(kind or "", {"label": LEDGER_SOURCES.get(kind or "", (kind or "").replace("_", " ").capitalize()),
            "kind": kind or "", "debit": ZERO, "credit": ZERO})
        group["debit"] += line["d"] or ZERO
        group["credit"] += line["c"] or ZERO
    value_rows = sorted(groups.values(), key=lambda g: -(g["debit"] + g["credit"]))
    debit = sum((g["debit"] for g in value_rows), ZERO)
    credit = sum((g["credit"] for g in value_rows), ZERO)
    return {"start": start, "end": end, "warehouse": warehouse, "rows": rows, "columns": used, "units": unit_totals,
        "value": {"opening": opening_value, "rows": value_rows, "debit": debit, "credit": credit,
            "closing": opening_value + debit - credit}}
