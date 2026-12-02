"""Stock held for marketplace orders still in progress.

A marketplace file only lists an order once it is finished, but the API sees it the moment the buyer pays. A sale
is still booked only when the marketplace calls the order finished (the import rule), yet the units are no longer
free from the moment it is paid: another channel must not sell them. So each paid, unfinished order seen through
the API holds its units (``reserve`` movements, source ``marketplace_hold``), exactly as an open sales order does,
and gives them back the moment the order is finished (its import then takes the stock), cancelled or returned.
Nothing is booked: a hold moves no money and no on-hand quantity."""
from django.db import transaction

from apps.catalog.models import ProductVariant
from apps.orders.inventory import record_movement
from apps.orders.stock import _levels

from .adapters import STATE_ACTIVE, STATE_SHIPPED
from .models import ChannelOrder, MarketplaceHold

IN_PROGRESS = {STATE_ACTIVE, STATE_SHIPPED}
SOURCE = "marketplace_hold"


def _movement(channel, external_id, *, kind, quantity, level=None, variant=None, before, after):
    on_hand = variant.stock if variant is not None else level.on_hand
    record_movement(store=channel.store, kind=kind, quantity=quantity, inventory_level=level, variant=variant,
        reason=f"{'Tahan' if kind == 'reserve' else 'Lepas'} untuk pesanan {channel.get_platform_display()} "
            f"{external_id}"[:200], previous_on_hand=on_hand, new_on_hand=on_hand, previous_reserved=before,
        new_reserved=after, source_type=SOURCE, source_id=f"{channel.id}:{external_id}"[:64])


@transaction.atomic
def hold(channel, data):
    """Hold the free units an in-progress order needs (once per order). Returns the units held. Unknown SKUs and
    untracked products hold nothing; short stock holds what there is."""
    from .services import ChannelImportError, _resolve_sku
    if MarketplaceHold.objects.filter(channel=channel, external_order_id=data.external_id).exists():
        return 0
    held = 0
    for line in data.lines:
        try:
            product, variant = _resolve_sku(channel.store, line.sku)
        except ChannelImportError:
            continue
        need = line.quantity
        if variant is not None:
            variant = ProductVariant.objects.select_for_update().get(pk=variant.pk)
            take = min(need, variant.stock - variant.reserved)
            if take > 0:
                before = variant.reserved
                variant.reserved += take
                variant.save(update_fields=["reserved"])
                _movement(channel, data.external_id, kind="reserve", quantity=take, variant=variant, before=before,
                    after=variant.reserved)
                MarketplaceHold.objects.create(channel=channel, external_order_id=data.external_id, sku=line.sku,
                    variant=variant, quantity=take)
                held += take
            continue
        for level in _levels(product):
            take = min(need, level.on_hand - level.reserved)
            if take <= 0:
                continue
            before = level.reserved
            level.reserved += take
            level.save(update_fields=["reserved", "updated_at"])
            _movement(channel, data.external_id, kind="reserve", quantity=take, level=level, before=before,
                after=level.reserved)
            MarketplaceHold.objects.create(channel=channel, external_order_id=data.external_id, sku=line.sku,
                inventory_level=level, quantity=take)
            held += take
            need -= take
            if not need:
                break
    return held


@transaction.atomic
def release(channel, external_id):
    """Give back everything held for an order. Returns the units released."""
    from apps.catalog.models import InventoryLevel
    freed = 0
    for row in MarketplaceHold.objects.select_for_update().filter(channel=channel, external_order_id=external_id):
        if row.variant_id:
            holder = ProductVariant.objects.select_for_update().get(pk=row.variant_id)
            before = holder.reserved
            holder.reserved = max(0, holder.reserved - row.quantity)
            holder.save(update_fields=["reserved"])
            _movement(channel, external_id, kind="release", quantity=row.quantity, variant=holder, before=before,
                after=holder.reserved)
        else:
            holder = InventoryLevel.objects.select_for_update().get(pk=row.inventory_level_id)
            before = holder.reserved
            holder.reserved = max(0, holder.reserved - row.quantity)
            holder.save(update_fields=["reserved", "updated_at"])
            _movement(channel, external_id, kind="release", quantity=row.quantity, level=holder, before=before,
                after=holder.reserved)
        freed += row.quantity
        row.delete()
    return freed


def follow(channel, orders):
    """Before an API batch is imported: an order still in progress (and not imported) holds its units; any other
    state gives them back first, so the import of a finished order can take them. Returns (held, released)."""
    imported = set(ChannelOrder.objects.filter(channel=channel,
        external_order_id__in=[o.external_id for o in orders]).values_list("external_order_id", flat=True))
    held = released = 0
    for order in orders:
        if order.state in IN_PROGRESS and order.external_id not in imported:
            held += hold(channel, order)
        else:
            released += release(channel, order.external_id)
    return held, released
