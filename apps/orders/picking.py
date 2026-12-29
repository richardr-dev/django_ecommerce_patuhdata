"""Daftar ambil barang: what the warehouse fetches from the shelf, added up over every order waiting to be packed (or
the ticked ones), or over what sales orders still have to deliver. It only reads: stock moves when the order is packed
or the surat jalan is made, as before.

Where a line's units are follows the records those steps use: a product's own allocation (or a sales order's
reservation), a size's commit when it already left the books, else the locations in the order ``variant_stock.apply``
takes from. Units the shelf does not have are listed apart, so nobody looks for them."""
import re
from dataclasses import dataclass, field

from django.db.models import F, Prefetch

from apps.catalog.models import InventoryLevel, ProductUnit, VariantStock, Warehouse

from .models import InventoryAllocation, InventoryMovement, Order, OrderItem, StockDeficit
from .scope import kept_out, marketplace_orders
from .services import ORDER_GROUPS

WAITING = next(statuses for key, _label, statuses in ORDER_GROUPS if key == "pack")
LIMIT = 300
UNTRACKED, SHORT = "untracked", "short"      # piles that are not a warehouse


@dataclass
class Row:
    product: object
    name: str
    size: str
    sku: str
    quantity: int = 0
    orders: dict = field(default_factory=dict)       # order label → units
    notes: list = field(default_factory=list)
    packs: str = ""                                  # "2 dus + 3 pcs"


@dataclass
class Pick:
    sheets: list            # [(warehouse or None, [Row])]: None is goods whose stock is not counted
    short: list             # [Row]: sold, but not on the shelf
    order_count: int
    left_out: int = 0       # ticked, but packed already or cancelled
    total_waiting: int = 0

    @property
    def units(self):
        return sum(row.quantity for _warehouse, rows in self.sheets for row in rows)


def waiting_orders(store, *, marketplace=False):
    """The orders of the tab "Perlu dikemas": the same ones Pesanan counts there; ``marketplace`` adds the orders
    of the marketplaces, for a seller who fetches those from the same shelf."""
    orders = Order.objects.filter(store=store, status__in=WAITING).exclude(order_type="opening").exclude(
        external_order_id__endswith="~dibersihkan")
    orders = orders.exclude(pk__in=kept_out(orders).values("pk"))
    if not marketplace:
        orders = orders.exclude(pk__in=marketplace_orders(store).values("pk"))
    return orders.order_by(F("delivery_date").asc(nulls_last=True), "created_at")


def order_label(order):
    return order.external_order_id or f"#{str(order.pk)[:8]}"


class _Shelves:
    """Where the sizes of ``variant_ids`` lie, handed out unit by unit so two orders are not sent to the same box."""

    def __init__(self, store, variant_ids):
        self.first = Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id").first()
        self.left = {}
        for row in VariantStock.objects.filter(variant_id__in=variant_ids, on_hand__gt=0).order_by(
                "warehouse__priority", "warehouse_id"):
            self.left.setdefault(row.variant_id, []).append([row.warehouse_id, row.on_hand])

    def take(self, variant_id, quantity):
        for shelf in self.left.get(variant_id, []):
            part = min(quantity, shelf[1])
            if part:
                shelf[1] -= part
                quantity -= part
                yield shelf[0], part
        if quantity:        # units no location holds yet are the first warehouse's (variant_stock.locations)
            yield (self.first.pk if self.first else UNTRACKED), quantity


class _Piles:
    def __init__(self):
        self.piles = {}

    def add(self, where, quantity, *, line, name, size, sku, label, note=""):
        if quantity <= 0:
            return
        rows = self.piles.setdefault(where, {})
        row = rows.setdefault((line.product_id, line.variant_id), Row(line.product, name, size, sku))
        row.quantity += quantity
        row.orders[label] = row.orders.get(label, 0) + quantity
        if note and note not in row.notes:
            row.notes.append(note)

    def result(self, store, **counts):
        products = {product for rows in self.piles.values() for product, _variant in rows}
        units = {}
        for unit in ProductUnit.objects.filter(product_id__in=products, is_active=True).order_by("-factor"):
            units.setdefault(unit.product_id, []).append(unit)
        for rows in self.piles.values():
            for row in rows.values():
                row.packs = _packs(row, units.get(row.product.pk, []))
        sheets = [(warehouse, _sorted(self.piles[warehouse.pk]))
            for warehouse in Warehouse.objects.filter(store=store).order_by("priority", "id")
            if warehouse.pk in self.piles]
        if UNTRACKED in self.piles:
            sheets.append((None, _sorted(self.piles[UNTRACKED])))
        return Pick(sheets=sheets, short=_sorted(self.piles.get(SHORT, {})), **counts)


def _packs(row, units):
    """The quantity in the larger units a shelf is stacked in: 27 pcs of a dus of 12 is "2 dus + 3 pcs"."""
    left, parts = row.quantity, []
    for unit in units:
        whole, left = divmod(left, unit.factor)
        if whole:
            parts.append(f"{whole} {unit.name}")
    if not parts:
        return ""
    if left:
        parts.append(f"{left} {row.product.base_unit or 'pcs'}")
    return " + ".join(parts)


def _sorted(rows):
    def natural(text):
        return [(0, int(part), "") if part.isdecimal() else (1, 0, part)
            for part in re.split(r"(\d+)", text.lower()) if part]
    return sorted(rows.values(), key=lambda row: (row.name.lower(), row.product.pk, natural(row.size), row.sku))


def for_orders(store, *, ids=None, marketplace=False):
    """What to fetch for ``ids`` (those still waiting to be packed), or for the whole tab "Perlu dikemas"."""
    left_out = 0
    if ids:
        orders = Order.objects.filter(store=store, pk__in=ids, status__in=WAITING).order_by("created_at")
        total = orders.count()
        left_out = len(set(ids)) - total
    else:
        orders = waiting_orders(store, marketplace=marketplace)
        total = orders.count()
    orders = list(orders.prefetch_related(
        Prefetch("items", OrderItem.objects.select_related("product", "variant").order_by("pk")))[:LIMIT])
    items = [item for order in orders for item in order.items.all()]
    keys = [item.pk for item in items]
    allocated, committed, short = {}, {}, {}
    for item_id, warehouse_id, quantity in InventoryAllocation.objects.filter(order_item__in=keys).values_list(
            "order_item_id", "inventory_level__warehouse_id", "quantity"):
        allocated.setdefault(item_id, []).append((warehouse_id, quantity))
    for item_id, warehouse_id, quantity in InventoryMovement.objects.filter(order_item__in=keys, kind="commit",
            variant__isnull=False).values_list("order_item_id", "warehouse_id", "quantity"):
        committed.setdefault(item_id, []).append((warehouse_id or UNTRACKED, quantity))
    for deficit in StockDeficit.objects.filter(order_item__in=keys, released_at__isnull=True):
        short[deficit.order_item_id] = short.get(deficit.order_item_id, 0) + deficit.quantity - deficit.covered
    shelves = _Shelves(store, {item.variant_id for item in items if item.variant_id and item.pk not in committed})
    piles = _Piles()
    for order in orders:
        for item in order.items.all():
            line = {"line": item, "name": item.name, "size": item.variant_name, "sku": item.sku,
                "label": order_label(order), "note": item.note}
            missing = min(short.get(item.pk, 0), item.quantity)
            piles.add(SHORT, missing, **line)
            need = item.quantity - missing
            known = allocated.get(item.pk) or committed.get(item.pk) or []
            if not known and item.variant_id and not item.is_preorder:
                known = list(shelves.take(item.variant_id, need))
            for where, quantity in known:
                part = min(need, quantity)
                piles.add(where, part, **line)
                need -= part
            # Services, dishes, pre-orders and goods without a stock record: still to be put in the parcel.
            piles.add(UNTRACKED, need, **line)
    return piles.result(store, order_count=len(orders), left_out=left_out, total_waiting=total)


def for_sales_orders(store, *, order=None):
    """What the open sales orders (or one ``order``) still have to deliver. What they hold on the shelf is fetched;
    the rest has no stock set aside yet."""
    from apps.tax.models import SalesOrder
    orders = SalesOrder.objects.filter(store=store, status__in=[SalesOrder.STATUS_OPEN, SalesOrder.STATUS_PARTIAL])
    if order is not None:
        orders = orders.filter(pk=order.pk)
    total = orders.count()
    orders = list(orders.order_by(F("expected_on").asc(nulls_last=True), "issued_on", "number").prefetch_related(
        "lines__product", "lines__variant", "lines__reservations__inventory_level")[:LIMIT])
    lines = [line for so in orders for line in so.lines.all()]
    shelves = _Shelves(store, {line.variant_id for line in lines if line.variant_id})
    counted = set(InventoryLevel.objects.filter(warehouse__store=store,
        product_id__in={line.product_id for line in lines}).values_list("product_id", flat=True))
    piles = _Piles()
    used = 0
    for so in orders:
        waiting = [line for line in so.lines.all() if line.remaining]
        used += bool(waiting)
        for line in waiting:
            text = {"line": line, "name": line.product.name, "size": line.variant.name if line.variant_id else "",
                "sku": line.sku, "label": so.number}
            need = line.remaining
            for held in line.reservations.all():
                quantity = min(need, held.quantity)
                need -= quantity
                if held.variant_id:
                    for where, part in shelves.take(held.variant_id, quantity):
                        piles.add(where, part, **text)
                else:
                    piles.add(held.inventory_level.warehouse_id, quantity, **text)
            piles.add(SHORT if line.variant_id or line.product_id in counted else UNTRACKED, need, **text)
    return piles.result(store, order_count=used, total_waiting=total)
