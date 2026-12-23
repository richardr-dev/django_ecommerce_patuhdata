"""Stock that moves for reasons other than a customer order: goods received from a supplier,
transfers, counts (stok opname), and goods sent to or taken back from a consignment mitra.

Every change goes through here and leaves an ``InventoryMovement``, so the stock of an item is
always explained by its movements (see ``stock_audit``). Order-driven movements live in
``inventory.py``."""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import F, Sum

from apps.catalog.models import InventoryLevel, Product, ProductVariant

from .inventory import record_movement
from .models import InventoryMovement


class StockError(ValueError):
    pass


def _levels(product, *, lock=True, warehouse=None):
    """The product's levels in priority order; only the one in ``warehouse`` when given."""
    queryset = InventoryLevel.objects.filter(product=product, warehouse__store=product.store,
        warehouse__is_active=True).order_by("warehouse__priority", "warehouse_id")
    if warehouse is not None:
        queryset = queryset.filter(warehouse=warehouse)
    return list(queryset.select_for_update() if lock else queryset)


def check_warehouse(store, warehouse):
    """``warehouse`` must be one of the store's own active locations (None passes)."""
    if warehouse is not None and (warehouse.store_id != store.id or not warehouse.is_active):
        raise StockError(f"Gudang {warehouse.name} bukan gudang aktif perusahaan ini.")
    return warehouse


def default_warehouse(store):
    warehouse = store.warehouses.filter(is_active=True).order_by("priority", "id").first()
    if not warehouse:
        raise StockError("Belum ada gudang aktif. Buat gudang terlebih dahulu.")
    return warehouse


def on_shelf(product, variant=None):
    """Units physically in the store's own warehouses (reserved ones included)."""
    if variant:
        return variant.stock
    return sum(level.on_hand for level in _levels(product, lock=False))


def with_mitra(product, variant=None):
    from apps.settlements.models import ConsignmentStock
    rows = ConsignmentStock.objects.filter(product=product, variant=variant)
    return rows.aggregate(total=Sum("quantity", default=0))["total"]


@transaction.atomic
def stock_out(*, store, product, variant=None, quantity, kind, reason, source=("", ""),
        unit_cost=None, actor=None, warehouse=None):
    """Take ``quantity`` units off the shelf (never reserved ones). Returns the units taken per
    location as ``[(level or variant, quantity)]``. Without ``warehouse`` the units come from the
    store's locations in priority order; with it, from that location only (an outlet sells what is
    on its own shelf, never what another branch holds). Variants too: their per-warehouse rows
    (``variant_stock``) follow, and reservations stay store-wide."""
    if quantity <= 0:
        raise StockError("Jumlah harus lebih dari nol.")
    check_warehouse(store, warehouse)
    taken = []
    if variant:
        variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        free = variant.stock - variant.reserved
        if warehouse is not None:
            from .variant_stock import at
            free = min(free, at(variant, warehouse))
        if free < quantity:
            where = f" di {warehouse.name}" if warehouse is not None else ""
            raise StockError(f"Stok {variant.sku or variant.name}{where} kurang: butuh {quantity}, "
                f"tersedia {free}.")
        before = variant.stock
        variant.stock -= quantity
        variant.save(update_fields=["stock"])
        record_movement(store=store, kind=kind, quantity=quantity, reason=reason, variant=variant,
            previous_on_hand=before, new_on_hand=variant.stock, previous_reserved=variant.reserved,
            new_reserved=variant.reserved, actor=actor, source_type=source[0],
            source_id=source[1], unit_cost=unit_cost, warehouse=warehouse)
        return [(variant, quantity)]
    levels = _levels(product, warehouse=warehouse)
    free = sum(level.on_hand - level.reserved for level in levels)
    if free < quantity:
        where = f" di {warehouse.name}" if warehouse is not None else ""
        raise StockError(f"Stok {product.sku or product.name}{where} kurang: butuh {quantity}, "
            f"tersedia {free}.")
    remaining = quantity
    for level in levels:
        amount = min(remaining, level.on_hand - level.reserved)
        if amount <= 0:
            continue
        before = level.on_hand
        level.on_hand -= amount
        level.save(update_fields=["on_hand", "updated_at"])
        record_movement(store=store, kind=kind, quantity=amount, reason=reason,
            inventory_level=level, previous_on_hand=before, new_on_hand=level.on_hand,
            previous_reserved=level.reserved, new_reserved=level.reserved, actor=actor,
            source_type=source[0], source_id=source[1], unit_cost=unit_cost)
        taken.append((level, amount))
        remaining -= amount
        if not remaining:
            break
    return taken


@transaction.atomic
def stock_in(*, store, product, variant=None, quantity, kind, reason, source=("", ""),
        warehouse=None, unit_cost=None, actor=None):
    """Put ``quantity`` units on the shelf: of the variant, or of the product in ``warehouse``
    (the first active warehouse when not given)."""
    if quantity <= 0:
        raise StockError("Jumlah harus lebih dari nol.")
    if variant:
        variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        before = variant.stock
        variant.stock += quantity
        variant.save(update_fields=["stock"])
        return record_movement(store=store, kind=kind, quantity=quantity, reason=reason,
            variant=variant, previous_on_hand=before, new_on_hand=variant.stock,
            previous_reserved=variant.reserved, new_reserved=variant.reserved, actor=actor,
            source_type=source[0], source_id=source[1], unit_cost=unit_cost,
            warehouse=check_warehouse(store, warehouse))
    warehouse = warehouse or default_warehouse(store)
    level, _ = InventoryLevel.objects.select_for_update().get_or_create(
        warehouse=warehouse, product=product)
    before = level.on_hand
    level.on_hand += quantity
    level.save(update_fields=["on_hand", "updated_at"])
    return record_movement(store=store, kind=kind, quantity=quantity, reason=reason,
        inventory_level=level, previous_on_hand=before, new_on_hand=level.on_hand,
        previous_reserved=level.reserved, new_reserved=level.reserved, actor=actor,
        source_type=source[0], source_id=source[1], unit_cost=unit_cost)


@transaction.atomic
def follow_cost(product, variant, change, unit_cost):
    """Keep the cost price the average of what is held after units came back (``change`` > 0) or left
    (``change`` < 0) at a cost of their own rather than today's: a sale voided or returned brings its units back
    at what they were sold at, a return to the supplier takes them out at the bill's price. Without this the
    shelf (units x cost price) and Persediaan drift apart once the cost changed in between. Call it after the
    stock moved. A size without a cost of its own (it follows the product's) is left alone."""
    if not change or unit_cost is None:
        return
    if variant is not None:
        holder = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        if holder.cost_price is None:
            return
    else:
        holder = Product.objects.select_for_update().get(pk=product.pk)
    held = on_shelf(product, holder if variant is not None else None) + with_mitra(product, variant)
    before = held - change
    cost = Decimal(holder.cost_price) if holder.cost_price is not None else None
    if held <= 0:
        if cost is None and change > 0:
            holder.cost_price = Decimal(unit_cost)
            holder.save(update_fields=["cost_price"])
        return
    if cost is None or before <= 0:
        new = Decimal(unit_cost) if change > 0 else cost
    else:
        new = (Decimal(before) * cost + Decimal(change) * Decimal(unit_cost)) / Decimal(held)
    new = new.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if new != holder.cost_price and new >= 0:
        holder.cost_price = new
        holder.save(update_fields=["cost_price"])


def moving_average(old_quantity, old_cost, new_quantity, new_cost):
    """Weighted-average unit cost after receiving ``new_quantity`` at ``new_cost``."""
    if old_cost is None or old_quantity <= 0:
        return Decimal(new_cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = old_quantity * Decimal(old_cost) + new_quantity * Decimal(new_cost)
    return (total / (old_quantity + new_quantity)).quantize(Decimal("0.01"), ROUND_HALF_UP)


@transaction.atomic
def receive_goods(*, store, product, variant=None, quantity, unit_cost, warehouse=None,
        reason="Barang masuk dari supplier", source=("", ""), actor=None):
    """Goods received from a supplier: stock goes up and the item's cost price becomes the
    moving average of what is held (shelf and mitra) and what just arrived."""
    holder = variant or product
    held = on_shelf(product, variant) + with_mitra(product, variant)
    movement = stock_in(store=store, product=product, variant=variant, quantity=quantity,
        kind="receipt", reason=reason, source=source, warehouse=warehouse, unit_cost=unit_cost,
        actor=actor)
    # Open stok minus is served first, at this receipt's real cost; only the rest joins the average.
    from .deficits import cover
    used = cover(store=store, product=product, quantity=quantity, unit_cost=unit_cost, actor=actor,
        variant=variant, warehouse=warehouse)
    if quantity - used > 0:
        holder.cost_price = moving_average(max(held, 0), holder.cost_price, quantity - used, unit_cost)
    elif held <= 0:
        holder.cost_price = Decimal(unit_cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)  # the last known cost
    holder.save(update_fields=["cost_price"])
    return movement


@transaction.atomic
def transfer_stock(*, store, product, quantity, source, target, reason="Transfer gudang",
        actor=None, variant=None):
    """Move product (or variant) stock between two of the store's warehouses. The store's total is
    unchanged: one ``transfer_out`` at the source and one ``transfer_in`` at the target."""
    if source.pk == target.pk:
        raise StockError("Gudang asal dan tujuan sama.")
    if source.store_id != store.id or target.store_id != store.id:
        raise StockError("Gudang bukan milik perusahaan ini.")
    if variant is not None:
        from .variant_stock import at
        variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        if quantity <= 0 or at(variant, source) < quantity:
            raise StockError(f"Stok {variant.sku or variant.name} di {source.name} kurang untuk transfer "
                f"{quantity} unit.")
        total = variant.stock
        for kind, location, step, other in (("transfer_out", source, -quantity, target),
                ("transfer_in", target, quantity, source)):
            record_movement(store=store, kind=kind, quantity=quantity, reason=reason, variant=variant,
                previous_on_hand=total, new_on_hand=total + step, previous_reserved=variant.reserved,
                new_reserved=variant.reserved, actor=actor, source_type="transfer", source_id=other.pk,
                warehouse=location)
            total += step
        return
    level = InventoryLevel.objects.select_for_update().filter(warehouse=source,
        product=product).first()
    if not level or level.on_hand - level.reserved < quantity:
        raise StockError(f"Stok di {source.name} kurang untuk transfer {quantity} unit.")
    before = level.on_hand
    level.on_hand -= quantity
    level.save(update_fields=["on_hand", "updated_at"])
    record_movement(store=store, kind="transfer_out", quantity=quantity, reason=reason,
        inventory_level=level, previous_on_hand=before, new_on_hand=level.on_hand,
        previous_reserved=level.reserved, new_reserved=level.reserved, actor=actor,
        source_type="transfer", source_id=target.pk)
    stock_in(store=store, product=product, quantity=quantity, kind="transfer_in", reason=reason,
        warehouse=target, source=("transfer", source.pk), actor=actor)


@transaction.atomic
def count_stock(*, store, product, variant=None, warehouse=None, counted, reason="Stok opname",
        actor=None):
    """Stok opname: set the real counted quantity. The difference is recorded as a movement
    with the reason, never silently overwritten."""
    if counted < 0:
        raise StockError("Hasil hitung tidak boleh negatif.")
    if variant:
        variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
        current, reserved, target = variant.stock, variant.reserved, variant
    else:
        warehouse = warehouse or default_warehouse(store)
        target, _ = InventoryLevel.objects.select_for_update().get_or_create(
            warehouse=warehouse, product=product)
        current, reserved = target.on_hand, target.reserved
    if counted < reserved:
        raise StockError(f"Hasil hitung {counted} lebih kecil dari stok yang sudah dipesan "
            f"({reserved}).")
    if counted == current:
        return None
    if variant:
        variant.stock = counted
        variant.save(update_fields=["stock"])
    else:
        target.on_hand = counted
        target.save(update_fields=["on_hand", "updated_at"])
    return record_movement(store=store, kind="opname", quantity=abs(counted - current),
        reason=reason, variant=variant, inventory_level=None if variant else target,
        previous_on_hand=current, new_on_hand=counted, previous_reserved=reserved,
        new_reserved=reserved, actor=actor, source_type="opname",
        unit_cost=_cost_of(variant or target))


def _cost_of(item):
    """The unit cost known now for a level or a size (the size's own, else the product's); None when there is none.
    A movement written without a document of its own carries it so the stock card does not have to guess later."""
    if isinstance(item, ProductVariant):
        return item.cost_price if item.cost_price is not None else item.product.cost_price
    return item.product.cost_price


def stock_audit(store):
    """Compare each stock figure with what its movements add up to. Returns
    ``[(item, recorded, explained)]`` for the ones that differ; an empty list means every unit
    is accounted for."""
    drift = []
    delta = Sum(F("new_on_hand") - F("previous_on_hand"))

    def moved(key, **where):
        # One query for every item; order_by() keeps the model's ordering out of the GROUP BY.
        return dict(InventoryMovement.objects.filter(**where).order_by().values(key).annotate(
            total=delta).values_list(key, "total"))

    by_level = moved("inventory_level_id", inventory_level__warehouse__store=store)
    for level in InventoryLevel.objects.filter(warehouse__store=store).select_related("product", "warehouse"):
        explained = by_level.get(level.pk) or 0
        if explained != level.on_hand:
            drift.append((level, level.on_hand, explained))
    by_variant = moved("variant_id", variant__product__store=store)
    for variant in ProductVariant.objects.filter(product__store=store).select_related("product"):
        explained = by_variant.get(variant.pk) or 0
        if explained != variant.stock:
            drift.append((variant, variant.stock, explained))
    return drift


@transaction.atomic
def record_opening_balances(store, *, actor=None):
    """Make every stock figure explainable by adding an opening movement for what its history
    does not account for. Run once when adopting the audit. Returns how many were added."""
    added = 0
    for item, recorded, explained in stock_audit(store):
        gap = recorded - explained
        is_variant = isinstance(item, ProductVariant)
        record_movement(store=store, kind="opname", quantity=abs(gap),
            reason="Saldo awal (stok sebelum pencatatan pergerakan)",
            variant=item if is_variant else None, inventory_level=None if is_variant else item,
            # The movement's change must cover the whole gap. A history that adds up below zero (more out than in)
            # cannot start there (on-hand fields are never negative), so the opening then runs from 0 to the gap.
            previous_on_hand=max(explained, 0), new_on_hand=max(explained, 0) + gap,
            previous_reserved=item.reserved, new_reserved=item.reserved, actor=actor,
            source_type="opening", unit_cost=_cost_of(item))
        added += 1
    return added
