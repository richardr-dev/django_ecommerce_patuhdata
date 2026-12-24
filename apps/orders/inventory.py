from django.db import transaction
from django.utils import timezone

from apps.catalog.models import ProductVariant

from .models import InventoryAllocation, InventoryMovement


def record_movement(*, store, kind, quantity, reason, order_item=None, inventory_level=None,
    variant=None, previous_on_hand, new_on_hand, previous_reserved, new_reserved, actor=None,
    source_type="", source_id="", unit_cost=None, warehouse=None):
    """Write the movement. For a variant whose total changes, its per-warehouse rows change with it
    (``variant_stock.apply``): one movement per location touched, each carrying its warehouse, so a sale
    that takes units from two warehouses leaves two movements. Returns the (last) movement."""
    fields = {"store": store, "order_item": order_item, "inventory_level": inventory_level, "variant": variant, "kind": kind,
        "reason": reason, "actor": actor, "previous_reserved": previous_reserved, "new_reserved": new_reserved,
        "source_type": source_type, "source_id": str(source_id), "unit_cost": unit_cost}
    delta = new_on_hand - previous_on_hand
    if variant is None or not delta:
        movement = InventoryMovement.objects.create(quantity=quantity, previous_on_hand=previous_on_hand,
            new_on_hand=new_on_hand, warehouse=warehouse if variant is not None else None, **fields)
        _follow_lots(movement, inventory_level, variant, delta)
        return movement
    from .variant_stock import apply
    running, movement = previous_on_hand, None
    for location, part in apply(variant, store=store, before=previous_on_hand, delta=delta, warehouse=warehouse):
        movement = InventoryMovement.objects.create(quantity=abs(part), previous_on_hand=running,
            new_on_hand=running + part, warehouse=location, **fields)
        _follow_lots(movement, inventory_level, variant, part)
        running += part
    return movement


def _follow_lots(movement, inventory_level, variant, delta):
    """Lots and expiry dates follow the units of a product that tracks them (``orders/lots.py``)."""
    if not delta:
        return
    product = variant.product if variant is not None else (inventory_level.product if inventory_level else None)
    if product is not None and product.tracks_lots:
        from .lots import follow
        follow(movement, product, variant, delta)


def reserve_variant(order_item, variant, quantity):
    previous_reserved = variant.reserved
    if variant.available_stock < quantity:
        raise ValueError("Stok varian tidak mencukupi.")
    variant.reserved += quantity
    variant.save(update_fields=["reserved"])
    record_movement(store=order_item.order.store, order_item=order_item, variant=variant,
        kind="reserve", quantity=quantity, reason="checkout", previous_on_hand=variant.stock,
        new_on_hand=variant.stock, previous_reserved=previous_reserved, new_reserved=variant.reserved)


def reserve_from_levels(order_item, levels, quantity, *, reason="checkout"):
    """Reserve across locked warehouse levels in priority order. Returns the quantity that
    could not be reserved (0 when fully covered)."""
    remaining = quantity
    for level in levels:
        allocated = min(remaining, level.available)
        if not allocated:
            continue
        previous_reserved = level.reserved
        level.reserved += allocated
        level.save(update_fields=["reserved", "updated_at"])
        InventoryAllocation.objects.create(order_item=order_item, inventory_level=level,
            quantity=allocated)
        record_movement(store=order_item.order.store, order_item=order_item, inventory_level=level,
            kind="reserve", quantity=allocated, reason=reason, previous_on_hand=level.on_hand,
            new_on_hand=level.on_hand, previous_reserved=previous_reserved,
            new_reserved=level.reserved)
        remaining -= allocated
        if not remaining:
            break
    return remaining


def _sharing_levels(allocations):
    """The allocations with one ``InventoryLevel`` object per shelf. The query gives each its own copy, so two lines
    of one order selling the same product each wrote the shelf from the same old figure and one was lost."""
    levels = {}
    for allocation in allocations:
        allocation.inventory_level = levels.setdefault(allocation.inventory_level_id, allocation.inventory_level)
        yield allocation


@transaction.atomic
def release_order_inventory(order, *, actor=None, reason="order_cancelled"):
    allocations = InventoryAllocation.objects.select_for_update().filter(
        order_item__order=order, committed_at__isnull=True).select_related("inventory_level", "order_item")
    for allocation in _sharing_levels(allocations):
        if InventoryMovement.objects.filter(order_item=allocation.order_item,
                inventory_level=allocation.inventory_level, kind="release").exists():
            continue
        level = allocation.inventory_level
        previous_reserved = level.reserved
        level.reserved = max(0, level.reserved - allocation.quantity)
        level.save(update_fields=["reserved", "updated_at"])
        record_movement(store=order.store, order_item=allocation.order_item, inventory_level=level,
            kind="release", quantity=allocation.quantity, reason=reason, actor=actor,
            previous_on_hand=level.on_hand, new_on_hand=level.on_hand,
            previous_reserved=previous_reserved, new_reserved=level.reserved)
    # Pre-order items were never reserved: they use a daily quota, not stock. A line sold short (stok minus)
    # committed what the shelf had at once and holds no reservation.
    short = _short_lines(order)
    for item in order.items.select_for_update().exclude(variant_id=None).exclude(is_preorder=True):
        if item.pk in short:
            continue
        variant = ProductVariant.objects.select_for_update().get(id=item.variant_id)
        if InventoryMovement.objects.filter(order_item=item, variant=variant,
                kind__in={"release", "commit"}).exists():
            continue
        previous_reserved = variant.reserved
        variant.reserved = max(0, variant.reserved - item.quantity)
        variant.save(update_fields=["reserved"])
        record_movement(store=order.store, order_item=item, variant=variant, kind="release",
            quantity=item.quantity, reason=reason, actor=actor, previous_on_hand=variant.stock,
            new_on_hand=variant.stock, previous_reserved=previous_reserved,
            new_reserved=variant.reserved)


def frozen_cost(item):
    """The cost a sold line leaves the shelf at, fixed on the line once (the same rule ``ledger.cost_of_goods`` used
    to apply at posting): the size's own cost, else the product's. The movement carries it and the sale's HPP reads
    the same figure, so Kartu stok and the ledger cannot disagree. None when no cost price is known."""
    if item.unit_cost is None:
        cost = item.variant.cost_price if item.variant_id and item.variant.cost_price is not None else None
        cost = cost if cost is not None else item.product.cost_price
        if cost is not None:
            item.unit_cost = cost
            item.save(update_fields=["unit_cost"])
    return item.unit_cost


@transaction.atomic
def commit_order_inventory(order, *, actor=None):
    allocations = InventoryAllocation.objects.select_for_update().filter(
        order_item__order=order, committed_at__isnull=True).select_related("inventory_level", "order_item")
    for allocation in _sharing_levels(allocations):
        level = allocation.inventory_level
        if level.reserved < allocation.quantity or level.on_hand < allocation.quantity:
            raise ValueError("Reservasi inventory tidak konsisten dan tidak dapat dikomit.")
        previous_on_hand, previous_reserved = level.on_hand, level.reserved
        level.on_hand -= allocation.quantity
        level.reserved -= allocation.quantity
        level.save(update_fields=["on_hand", "reserved", "updated_at"])
        allocation.committed_at = timezone.now()
        allocation.save(update_fields=["committed_at"])
        record_movement(store=order.store, order_item=allocation.order_item, inventory_level=level,
            kind="commit", quantity=allocation.quantity, reason="order_packed", actor=actor,
            previous_on_hand=previous_on_hand, new_on_hand=level.on_hand,
            previous_reserved=previous_reserved, new_reserved=level.reserved,
            unit_cost=frozen_cost(allocation.order_item))
    # Pre-order items were never reserved: they use a daily quota, not stock.
    short = _short_lines(order)
    for item in order.items.select_for_update().exclude(variant_id=None).exclude(is_preorder=True):
        if item.pk in short:
            continue
        variant = ProductVariant.objects.select_for_update().get(id=item.variant_id)
        if InventoryMovement.objects.filter(order_item=item, variant=variant, kind="commit").exists():
            continue
        if variant.reserved < item.quantity or variant.stock < item.quantity:
            raise ValueError("Reservasi varian tidak konsisten dan tidak dapat dikomit.")
        previous_on_hand, previous_reserved = variant.stock, variant.reserved
        variant.stock -= item.quantity
        variant.reserved -= item.quantity
        variant.save(update_fields=["stock", "reserved"])
        record_movement(store=order.store, order_item=item, variant=variant, kind="commit",
            quantity=item.quantity, reason="order_packed", actor=actor,
            previous_on_hand=previous_on_hand, new_on_hand=variant.stock,
            previous_reserved=previous_reserved, new_reserved=variant.reserved, unit_cost=frozen_cost(item))


def _short_lines(order):
    """Variant lines of ``order`` sold short: the shelf part was committed at once, the rest is a deficit."""
    from .models import StockDeficit
    return set(StockDeficit.objects.filter(order_item__order=order, variant__isnull=False)
        .values_list("order_item_id", flat=True))


def _commit_variant(store, item, variant, quantity, *, warehouse, actor=None):
    """Take a reserved variant line off one location's shelf now (a sale from a chosen warehouse or outlet);
    ``commit_order_inventory`` then finds the commit and leaves the line alone."""
    variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
    previous_on_hand, previous_reserved = variant.stock, variant.reserved
    variant.stock -= quantity
    variant.reserved -= quantity
    variant.save(update_fields=["stock", "reserved"])
    record_movement(store=store, order_item=item, variant=variant, kind="commit", quantity=quantity,
        reason="order_packed", actor=actor, previous_on_hand=previous_on_hand, new_on_hand=variant.stock,
        previous_reserved=previous_reserved, new_reserved=variant.reserved, warehouse=warehouse,
        unit_cost=frozen_cost(item))


def _tracked_levels(store, product, warehouse=None, *, lock=False):
    """``(tracked, levels)``: whether the product has stock levels anywhere in the store, and the
    levels a sale may take from: all of them in priority order, or only the one in ``warehouse``.
    A tracked product with no row at that warehouse is short there (0 available), not untracked."""
    from apps.catalog.models import InventoryLevel
    rows = InventoryLevel.objects.filter(product=product, warehouse__store=store,
        warehouse__is_active=True).order_by("warehouse__priority", "warehouse_id")
    if lock:
        rows = rows.select_for_update()
    levels = list(rows)
    if warehouse is None or not levels:
        return bool(levels), levels
    return True, [level for level in levels if level.warehouse_id == warehouse.id]


def stock_shortages(store, wants, warehouse=None):
    """``wants`` is ``[(product, quantity)]``. Returns ``[(product, wanted, available)]`` for the
    stock-tracked products (those with an inventory level) the shelf cannot cover. Products with
    no inventory level (services, digital goods) are not tracked and never short. With
    ``warehouse`` only that location's shelf counts."""
    need = {}
    for product, quantity in wants:
        held = need.setdefault(product.pk, [product, 0])
        held[1] += int(quantity)
    short = []
    for product, quantity in need.values():
        tracked, levels = _tracked_levels(store, product, warehouse)
        available = sum(level.available for level in levels)
        if tracked and available < quantity:
            short.append((product, quantity, available))
    return short


def deduct_invoice_stock(order, *, allow_negative=False, actor=None, warehouse=None):
    """Reserve then immediately commit stock for all items on a manual paid invoice.
    Net effect: on_hand decreases by quantity sold.
    Silently skips items without inventory levels (services, digital products).
    Returns list of (sku, wanted, available) shortages for display. With ``allow_negative`` a
    warehouse-tracked product gives what it has and the rest becomes stok minus (``deficits``).
    With ``warehouse`` the units leave that location only (and a deficit is recorded there)."""
    from apps.catalog.models import InventoryLevel
    from apps.catalog.models import ProductVariant as _PV
    shortages = []
    with transaction.atomic():
        for item in order.items.select_related("product").all():
            if not item.product_id:
                continue
            qty = int(item.quantity)
            if item.variant_id:
                try:
                    variant = _PV.objects.select_for_update().get(id=item.variant_id)
                except _PV.DoesNotExist:
                    continue
                available = variant.available_stock
                if warehouse is not None:
                    from .variant_stock import at
                    available = min(available, at(variant, warehouse))
                if available < qty:
                    if not allow_negative or (variant.cost_price is None and item.product.cost_price is None):
                        shortages.append((item.sku, qty, available))
                        continue
                    from .deficits import take_variant_short
                    take_variant_short(item, variant, qty, warehouse=warehouse, actor=actor)
                    continue
                reserve_variant(item, variant, qty)
                if warehouse is not None:
                    _commit_variant(order.store, item, variant, qty, warehouse=warehouse, actor=actor)
            else:
                tracked, levels = _tracked_levels(order.store, item.product, warehouse, lock=True)
                if not tracked:
                    continue  # product not tracked in inventory
                available = sum(level.available for level in levels)
                if available < qty:
                    if not allow_negative or item.product.cost_price is None:
                        shortages.append((item.sku, qty, available))
                        continue
                    from .deficits import sell_short
                    if available > 0:
                        reserve_from_levels(item, levels, available, reason="manual_invoice")
                    if not levels:  # the outlet has no row for this product yet: the minus lives there
                        levels = [InventoryLevel.objects.select_for_update().get_or_create(
                            warehouse=warehouse, product=item.product)[0]]
                    sell_short(item, levels[0], qty - available, actor=actor)
                    continue
                reserve_from_levels(item, levels, qty, reason="manual_invoice")
        if shortages:
            # The caller refuses the invoice: undo what this call reserved or took, and say what was short.
            transaction.set_rollback(True)
            return shortages
        commit_order_inventory(order)
    return shortages


@transaction.atomic
def _back_at_sold_cost(order_item, variant, quantity):
    """Units of a cancelled sale rejoin the average at the cost the sale booked (``OrderItem.unit_cost``), which the
    reversed HPP puts back in Persediaan."""
    from .stock import follow_cost
    if order_item.unit_cost is not None and order_item.product_id:
        follow_cost(order_item.product, variant, quantity, order_item.unit_cost)


@transaction.atomic
def return_order_inventory(order, *, actor=None, reason="pesanan_dibatalkan"):
    """Give an order's stock back: still-reserved stock is released and stock already taken out
    is added back to the shelf. Safe to call again; each item returns once."""
    from .deficits import release as release_deficits
    release_deficits(order, actor=actor, reason=reason)
    release_order_inventory(order, actor=actor, reason=reason)
    allocations = InventoryAllocation.objects.select_for_update().filter(
        order_item__order=order, committed_at__isnull=False).select_related(
        "inventory_level", "order_item")
    for allocation in _sharing_levels(allocations):
        if InventoryMovement.objects.filter(order_item=allocation.order_item,
                inventory_level=allocation.inventory_level, kind="return").exists():
            continue
        level = allocation.inventory_level
        previous_on_hand = level.on_hand
        level.on_hand += allocation.quantity
        level.save(update_fields=["on_hand", "updated_at"])
        record_movement(store=order.store, order_item=allocation.order_item,
            inventory_level=level, kind="return", quantity=allocation.quantity, reason=reason,
            actor=actor, previous_on_hand=previous_on_hand, new_on_hand=level.on_hand,
            previous_reserved=level.reserved, new_reserved=level.reserved)
        _back_at_sold_cost(allocation.order_item, None, allocation.quantity)
    for item in order.items.select_for_update().exclude(variant_id=None).exclude(is_preorder=True):
        variant = ProductVariant.objects.select_for_update().get(id=item.variant_id)
        committed = InventoryMovement.objects.filter(order_item=item, variant=variant,
            kind="commit").exists()
        if not committed or InventoryMovement.objects.filter(order_item=item, variant=variant,
                kind="return").exists():
            continue
        # The units go back where they left from (a sale over two warehouses returns to both).
        taken = {}
        for move in InventoryMovement.objects.filter(order_item=item, variant=variant, kind="commit"):
            taken[move.warehouse] = taken.get(move.warehouse, 0) + move.previous_on_hand - move.new_on_hand
        for location, quantity in taken.items():
            if quantity <= 0:
                continue
            previous_on_hand = variant.stock
            variant.stock += quantity
            variant.save(update_fields=["stock"])
            record_movement(store=order.store, order_item=item, variant=variant, kind="return",
                quantity=quantity, reason=reason, actor=actor, previous_on_hand=previous_on_hand,
                new_on_hand=variant.stock, previous_reserved=variant.reserved,
                new_reserved=variant.reserved, warehouse=location)
            _back_at_sold_cost(item, variant, quantity)
