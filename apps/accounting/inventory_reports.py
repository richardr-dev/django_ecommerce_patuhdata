"""Inventory reports that read straight from the movement ledger and the books: the stock card of an
item, slow-moving stock, and the inventory close picture (everything that must be settled before the
books of a month are locked)."""
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.apps import apps as django_apps
from django.db.models import Case, DecimalField, F, IntegerField, Max, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from apps.catalog.models import InventoryLevel
from apps.orders.models import InventoryMovement
from apps.shops.currency import angka
from apps.shops.dates import local_day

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


# The cost of one unit of a movement: what it carried (a receipt's price, an adjustment's average), else the HPP its
# sale booked (``OrderItem.unit_cost``), else today's cost price of the SKU (then ``cost_known`` is empty: estimated).
MONEY = DecimalField(max_digits=14, decimal_places=2)
MOVE_COST = Coalesce("unit_cost", "order_item__unit_cost", "variant__cost_price", "variant__product__cost_price",
    "inventory_level__product__cost_price", output_field=MONEY)
COST_KNOWN = Coalesce("unit_cost", "order_item__unit_cost", output_field=MONEY)
CENT = Decimal("0.01")


def ledger_moves(queryset):
    """The movements that change the counted stock (see ``LEDGER_DELTA``), annotated with ``ledger_delta``."""
    return (queryset.filter(~Q(new_on_hand=F("previous_on_hand")) | Q(kind__in=("deficit", "deficit_release")))
        .exclude(kind="deficit_cover").annotate(ledger_delta=LEDGER_DELTA))


def _deficit_corrections(store):
    """``{(product id, variant id): Rp}`` the covers of stok minus moved from Persediaan to HPP (units x (receipt cost
    − provisional cost)), for sales still standing (a released one reversed its correction)."""
    from apps.orders.models import StockDeficitCover
    found = {}
    for cover in StockDeficitCover.objects.filter(deficit__store=store, deficit__released_at__isnull=True).select_related(
            "deficit"):
        key = (cover.deficit.product_id, cover.deficit.variant_id)
        found[key] = found.get(key, ZERO) + cover.adjustment
    return found


def value_by_item(store):
    """What every item's movements add up to, in units and rupiah, next to what its count is worth at today's cost:
    ``[{"product", "variant", "units", "moved_value", "count_value", "difference", "estimated"}]``. The moved value is
    the Kartu stok closing value (each movement at ``MOVE_COST``); a difference means the card and the shelf disagree
    about that one item, which the company total (Persediaan against stock value) can hide. ``estimated`` counts the
    movements valued at today's cost because they carry none. Sorted by the size of the difference."""
    from apps.catalog.models import Product, ProductVariant
    moves = (ledger_moves(InventoryMovement.objects.filter(store=store))
        .annotate(move_cost=MOVE_COST, cost_known=COST_KNOWN, product_key=Coalesce("variant__product_id",
            "inventory_level__product_id")))
    rows = moves.order_by().values("product_key", "variant_id").annotate(units=Sum("ledger_delta"),
        moved_value=Sum(F("ledger_delta") * F("move_cost"), output_field=MONEY),
        estimated=Sum(Case(When(cost_known__isnull=True, then=Value(1)), default=Value(0), output_field=IntegerField())))
    products = {p.pk: p for p in Product.objects.filter(store=store)}
    variants = {v.pk: v for v in ProductVariant.objects.filter(product__store=store)}
    revalued = _deficit_corrections(store)
    out = []
    for row in rows:
        product, variant = products.get(row["product_key"]), variants.get(row["variant_id"])
        if product is None:
            continue
        cost = (variant.cost_price if variant is not None and variant.cost_price is not None else product.cost_price) or ZERO
        units = row["units"] or 0
        # A sale beyond the shelf left at its provisional cost; the receipt that covered it moved the difference out of
        # Persediaan into HPP (``stock_revalue``), so the card's value follows it.
        moved = ((row["moved_value"] or ZERO) - revalued.get((row["product_key"], row["variant_id"]), ZERO)).quantize(
            CENT, ROUND_HALF_UP)
        count_value = (units * cost).quantize(CENT, ROUND_HALF_UP)
        out.append({"product": product, "variant": variant, "units": units, "moved_value": moved,
            "count_value": count_value, "difference": moved - count_value, "estimated": row["estimated"] or 0})
    out.sort(key=lambda r: -abs(r["difference"]))
    return out


def stock_card(store, product, *, start=None, end=None, variant=None, warehouse=None):
    """The kartu persediaan of ``product``: every movement that changed its count (reservations do not), oldest
    first, as Masuk / Keluar / Saldo in units and in rupiah. Units follow ``LEDGER_DELTA`` (a sale beyond the shelf
    counts on its invoice date, so the balance can go below zero); each movement is valued at ``MOVE_COST`` (a sale at
    the HPP it booked, a receipt at its price), so the running value is the moving-average book value and ``avg`` the
    average cost after the movement. ``opening`` / ``opening_value`` are the figures before ``start``. ``variant``
    narrows it to that one SKU, ``warehouse`` to one location."""
    scope = Q(variant=variant) if variant is not None else (
        Q(inventory_level__product=product) | Q(variant__product=product))
    moves = InventoryMovement.objects.filter(store=store).filter(scope)
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(warehouse=warehouse))
    moves = (ledger_moves(moves).annotate(move_cost=MOVE_COST, cost_known=COST_KNOWN)
        .select_related("inventory_level__warehouse", "inventory_level__product", "warehouse", "actor", "variant",
            "order_item__order__invoice")
        .order_by("created_at", "id"))
    moves = list(moves)
    # A receipt covering stok minus moves no units on the card, but takes units x (its cost − the provisional cost)
    # out of Persediaan into HPP: shown as a value-only row, so the card's value stays the book value.
    covers = (InventoryMovement.objects.filter(store=store, kind="deficit_cover").filter(scope)
        .select_related("inventory_level__warehouse", "warehouse", "actor", "variant"))
    if warehouse is not None:
        covers = covers.filter(Q(inventory_level__warehouse=warehouse) | Q(warehouse=warehouse))
    covers = list(covers)
    if covers:
        from apps.orders.models import StockDeficit
        open_deficits = {d.pk: d.provisional_cost for d in StockDeficit.objects.filter(
            pk__in=[int(m.source_id) for m in covers if str(m.source_id).isdigit()], released_at__isnull=True)}
        for move in covers:
            provisional = open_deficits.get(int(move.source_id)) if str(move.source_id).isdigit() else None
            if provisional is None or move.unit_cost is None or move.unit_cost == provisional:
                continue
            move.ledger_delta, move.move_cost, move.cost_known = 0, ZERO, move.unit_cost
            move.revalue = -(move.quantity * (move.unit_cost - provisional))
            moves.append(move)
        moves.sort(key=lambda m: (m.created_at, m.id))
    docs = documents(moves)
    rows, running, value, opening, opening_value = [], 0, ZERO, 0, ZERO
    for move in moves:
        delta = move.ledger_delta
        day = local_day(move.created_at)
        cost = move.move_cost if move.move_cost is not None else ZERO
        amount = (cost * delta).quantize(CENT, ROUND_HALF_UP)
        revalue = getattr(move, "revalue", None)
        if revalue is not None:
            amount = revalue.quantize(CENT, ROUND_HALF_UP)
        if end and day > end:
            continue
        running += delta
        value += amount
        if start and day < start:
            opening, opening_value = running, value
            continue
        rows.append({"move": move, "date": day, "url": document_url(move), "document": document_label(move, docs),
            "in": max(0, delta), "out": -delta if delta < 0 else 0, "cost": cost,
            "value_in": amount if delta > 0 or (revalue is not None and amount > 0) else ZERO,
            "value_out": -amount if delta < 0 or (revalue is not None and amount < 0) else ZERO,
            "estimated": move.cost_known is None, "balance": running, "value": value,
            "avg": (value / running).quantize(CENT, ROUND_HALF_UP) if running > 0 else None,
            "sku": move.variant.sku if move.variant_id else product.sku,
            "warehouse": move.inventory_level.warehouse.name if move.inventory_level_id else (
                move.warehouse.name if move.warehouse_id else "Tanpa lokasi")})
    return {"rows": rows, "opening": opening, "opening_value": opening_value, "closing": running, "closing_value": value,
        "total_in": sum(r["in"] for r in rows), "total_out": sum(r["out"] for r in rows),
        "value_in": sum((r["value_in"] for r in rows), ZERO), "value_out": sum((r["value_out"] for r in rows), ZERO),
        "estimated": sum(1 for r in rows if r["estimated"])}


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
    moves = (moves.annotate(ledger_delta=LEDGER_DELTA, move_cost=MOVE_COST, cost_known=COST_KNOWN)
        .exclude(Q(ledger_delta=0) & ~Q(kind="return_kept")))
    if direction == "in":
        moves = moves.filter(ledger_delta__gt=0)
    elif direction == "out":
        moves = moves.filter(ledger_delta__lt=0)
    return (moves.select_related("inventory_level__product", "inventory_level__warehouse", "variant__product",
        "warehouse", "actor", "order_item__order__invoice").order_by("-created_at", "-id"))


def log_totals(moves):
    """Units and value in and out over a filtered ``movement_log``: the summary above Riwayat stok."""
    signed = F("ledger_delta") * F("move_cost")
    data = moves.order_by().aggregate(
        units_in=Sum("ledger_delta", filter=Q(ledger_delta__gt=0)), units_out=Sum("ledger_delta", filter=Q(ledger_delta__lt=0)),
        value_in=Sum(signed, filter=Q(ledger_delta__gt=0), output_field=MONEY),
        value_out=Sum(signed, filter=Q(ledger_delta__lt=0), output_field=MONEY))
    return {"units_in": data["units_in"] or 0, "units_out": -(data["units_out"] or 0),
        "value_in": data["value_in"] or ZERO, "value_out": -(data["value_out"] or ZERO),
        "net_units": (data["units_in"] or 0) + (data["units_out"] or 0),
        "net_value": (data["value_in"] or ZERO) + (data["value_out"] or ZERO)}


def log_row(move, docs=None):
    """One stock log row as the page and the export show it: SKU, location, document, units and value."""
    product = move.variant.product if move.variant_id else (move.inventory_level.product if move.inventory_level_id
        else None)
    place = move.inventory_level.warehouse if move.inventory_level_id else move.warehouse
    delta = move.ledger_delta
    cost = getattr(move, "move_cost", None)
    amount = (cost * delta).quantize(CENT, ROUND_HALF_UP) if cost is not None else None
    return {"move": move, "sku": move.variant.sku if move.variant_id else (product.sku if product else ""),
        "name": (f"{product.name} · {move.variant.name}" if move.variant_id else (product.name if product else "")),
        "product": product, "warehouse": place.name if place else "", "in": max(0, delta),
        "out": -delta if delta < 0 else 0, "after": move.new_on_hand, "url": document_url(move),
        "document": document_label(move, docs or {}), "cost": cost, "value": amount,
        "estimated": getattr(move, "cost_known", None) is None,
        "kept": move.kind == "return_kept", "short": move.kind == "deficit"}


# The documents behind movements that no sale caused: how they are named on a stock line, and where their number is.
SOURCE_LABELS = {"goods_receipt": "Penerimaan barang", "bill": "Tagihan pembelian", "stock_adjustment": "Penyesuaian stok",
    "stock_count": "Stok opname", "credit_note": "Nota kredit", "delivery": "Surat jalan", "debit_note": "Nota debit",
    "debit_note_void": "Batal nota debit", "stock_request": "Permintaan stok", "ic_transfer": "Transfer antar perusahaan",
    "ic_in": "Transfer antar perusahaan", "ic_out": "Transfer antar perusahaan", "setup": "Stok awal",
    "product_import": "Impor produk", "variant_merge": "Gabung varian", "transfer": "Pindah gudang",
    "sales_order": "Pesanan penjualan", "marketplace_hold": "Pesanan marketplace", "consignment": "Konsinyasi mitra",
    "deficit": "Stok minus", "return": "Retur pelanggan", "opname": "Stok opname",
    "delivery_return": "Retur surat jalan", "delivery_return_void": "Batal retur surat jalan",
    "delivery_cancel": "Batal surat jalan", "return_exchange": "Tukar barang", "cooking": "Masak"}
DOC_MODELS = {"stock_adjustment": "accounting.StockAdjustment", "stock_count": "accounting.StockCount",
    "goods_receipt": "accounting.GoodsReceipt", "bill": "accounting.Bill", "credit_note": "tax.CreditNote",
    "delivery": "tax.Delivery", "debit_note": "accounting.DebitNote", "debit_note_void": "accounting.DebitNote",
    "stock_request": "orders.StockRequest", "ic_transfer": "accounting.IntercompanyTransfer",
    "delivery_return": "tax.DeliveryReturn", "delivery_return_void": "tax.DeliveryReturn"}


def documents(moves):
    """``{(source_type, source_id): number}`` for the documents behind ``moves``: one query per document type."""
    wanted = defaultdict(set)
    for move in moves:
        if move.source_type in DOC_MODELS and str(move.source_id).isdigit():
            wanted[move.source_type].add(int(move.source_id))
    found = {}
    for source_type, ids in wanted.items():
        model = django_apps.get_model(DOC_MODELS[source_type])
        for pk, number in model.objects.filter(pk__in=ids).values_list("pk", "number"):
            found[(source_type, str(pk))] = number or f"#{pk}"
    return found


def document_label(move, docs):
    """What a stock line names as its document: "Invoice INV/2026/0012", "Penyesuaian stok PS/2026/0003"..."""
    if move.order_item_id:
        order = move.order_item.order
        invoice = getattr(order, "invoice", None)
        return f"Invoice {invoice.number}" if invoice else f"Pesanan #{order.pk}"
    if not move.source_type:
        return ""
    label = SOURCE_LABELS.get(move.source_type, move.source_type.replace("_", " ").capitalize())
    number = docs.get((move.source_type, str(move.source_id)))
    return f"{label} {number}" if number else label


def stock_position(store, on, *, warehouse=None, outlet=None, query="", show_zero=False):
    """Posisi stok per tanggal: units per SKU and location at the end of day ``on``, summed from the movement ledger
    (``LEDGER_DELTA``, so open stok minus shows as a negative figure). Each row is valued at **what its movements were
    worth** (``MOVE_COST`` per movement, the Kartu stok figure), so the value is the book value of that date, not
    today's cost price; ``cost`` is that value over the units, the average cost on the date. A movement that carries
    no cost (older than the cost-on-every-movement rule) falls back to the cost price now and counts in ``estimated``.
    Movements of a variant stocked before locations existed fall under "Tanpa lokasi". ``outlet`` keeps only the toko (True) or only the gudang (False)."""
    from apps.catalog.models import Product, ProductVariant, Warehouse
    moves = ledger_moves(InventoryMovement.objects.filter(store=store, created_at__date__lte=on))
    if warehouse is not None:
        moves = moves.filter(Q(inventory_level__warehouse=warehouse) | Q(warehouse=warehouse))
    if outlet is not None:
        moves = moves.filter(Q(inventory_level__warehouse__is_outlet=outlet) | Q(warehouse__is_outlet=outlet))
    if query:
        moves = moves.filter(Q(inventory_level__product__sku__icontains=query)
            | Q(inventory_level__product__name__icontains=query) | Q(variant__sku__icontains=query)
            | Q(variant__product__name__icontains=query) | Q(variant__name__icontains=query))
    grouped = (moves.annotate(item=Coalesce("variant__product_id", "inventory_level__product_id"),
            place=Coalesce("inventory_level__warehouse_id", "warehouse_id"), move_cost=MOVE_COST, cost_known=COST_KNOWN)
        .values("item", "variant_id", "place")
        .annotate(units=Sum("ledger_delta"), moved=Sum(F("ledger_delta") * F("move_cost"), output_field=MONEY),
            estimated=Sum(Case(When(cost_known__isnull=True, then=Value(1)), default=Value(0),
                output_field=IntegerField())))
        .order_by())
    grouped = [g for g in grouped if show_zero or g["units"]]
    products = Product.objects.in_bulk({g["item"] for g in grouped})
    variants = ProductVariant.objects.in_bulk({g["variant_id"] for g in grouped if g["variant_id"]})
    places = Warehouse.objects.in_bulk({g["place"] for g in grouped if g["place"]})
    rows = []
    for g in grouped:
        product, variant = products.get(g["item"]), variants.get(g["variant_id"])
        if product is None:
            continue
        known = (variant.cost_price if variant and variant.cost_price is not None else product.cost_price) is not None
        place = places.get(g["place"])
        units = g["units"] or 0
        value = (g["moved"] or ZERO).quantize(CENT, ROUND_HALF_UP) if (known or g["moved"]) else None
        rows.append({"sku": variant.sku if variant else product.sku, "product": product, "variant": variant,
            "name": f"{product.name} · {variant.name}" if variant else product.name,
            "warehouse": place.name if place else "Tanpa lokasi",
            "side": ("Toko" if place.is_outlet else "Gudang") if place else "", "units": units,
            "cost": (value / units).quantize(CENT, ROUND_HALF_UP) if value is not None and units else (
                None if value is None else ZERO),
            "value": value, "estimated": g["estimated"] or 0})
    rows.sort(key=lambda r: (r["sku"].lower(), r["warehouse"]))
    return {"rows": rows, "on": on, "units": sum(r["units"] for r in rows),
        "gudang": sum(r["units"] for r in rows if r["side"] == "Gudang"),
        "toko": sum(r["units"] for r in rows if r["side"] == "Toko"),
        "value": sum((r["value"] for r in rows if r["value"] is not None), ZERO),
        "no_cost": sum(1 for r in rows if r["value"] is None), "minus": sum(1 for r in rows if r["units"] < 0),
        "estimated": sum(r["estimated"] for r in rows)}


DOCUMENT_URLS = {"stock_adjustment": "merchant-stock-adjustment", "stock_count": "merchant-stock-count",
    "goods_receipt": "merchant-goods-receipt", "bill": "merchant-bill-detail", "credit_note": "merchant-credit-note-detail",
    "delivery": "merchant-delivery-detail", "debit_note": "merchant-debit-note", "stock_request": "merchant-stock-request",
    "ic_transfer": "merchant-intercompany-detail",
    "debit_note_void": "merchant-debit-note", "delivery_return": "merchant-delivery-return",
    "delivery_return_void": "merchant-delivery-return"}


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
        if when is None or local_day(when) <= cutoff:
            cost = product.cost_price or ZERO
            rows.append({"product": product, "units": units, "cost": cost, "value": units * cost,
                "last_out": local_day(when) if when else None, "idle_days": (today - local_day(when)).days if when else None,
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
            "detail": f"{minus['items']} barang, nilai sementara Rp{angka(minus['value'])}", "url_name": "merchant-stock-minus"},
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
    ("cooking", "Dimasak (resep)", ("cook_out", "cook_in")),
    ("adjustments", "Penyesuaian & opname", ("adjust", "opname")),
]
_COLUMN_OF = {kind: key for key, _label, kinds in MUTATION_COLUMNS for kind in kinds}

# The documents that move Persediaan (1400), for the rupiah part.
LEDGER_SOURCES = {
    "opening": "Saldo awal pembukuan", "bill": "Tagihan supplier", "goods_receipt": "Penerimaan barang (GRNI)",
    "invoice": "Penjualan (HPP)", "delivery": "Surat jalan", "delivery_cancel": "Surat jalan dibatalkan",
    "delivery_return": "Retur surat jalan",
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
