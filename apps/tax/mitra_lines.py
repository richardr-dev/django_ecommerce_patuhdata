"""Harga jual beside harga mitra on a mitra's invoice (display only, nothing is booked).

A sale to a mitra is charged at the harga mitra (``settlements.pricing.partner_price``). The prices that applied when the
sale was recorded are kept on its OrderItem (``list_price``, ``agreed_price``, ``agreed_from``) and are what an invoice
is compared with. A sale from before 2026-12-28 kept none: it is compared with today's prices, and says so."""
from collections import defaultdict
from decimal import Decimal

ZERO = Decimal(0)
SAME = Decimal("0.5")      # a price per dus divided to pieces may leave a fraction


def kept_prices(items):
    """``{invoice item id: OrderItem}`` for the goods lines whose sale kept its prices. ``items`` come with ``invoice``.
    Lines of the same product are paired in order: an order's items follow the invoice's lines."""
    from apps.orders.models import OrderItem
    waiting = defaultdict(list)
    for row in OrderItem.objects.filter(order__in={i.invoice.order_id for i in items if i.invoice.order_id},
            list_price__isnull=False).order_by("id"):
        waiting[row.order_id, row.product_id, row.variant_id].append(row)
    found = {}
    for item in sorted(items, key=lambda i: i.pk):
        rows = waiting.get((item.invoice.order_id, item.product_id, item.variant_id))
        if rows:
            found[item.pk] = rows.pop(0)
    return found


def annotate(invoice, items):
    """Set on each goods line of a mitra's invoice, per the line's unit: ``retail`` (harga jual), ``agreed`` (harga
    mitra or None) and ``agreed_from``, ``mitra_missing`` (no harga mitra, so it fell to the selling price), ``typed``
    (charged something else than the harga mitra), ``kept`` (the prices are those of the sale, not today's) and
    ``gap`` ((retail - charged) x qty). Returns ``(items, total gap)``; ``(items, None)`` when it is not a mitra's."""
    items = list(items)
    partner = getattr(invoice.order, "consignment_partner", None) if invoice.order_id else None
    if partner is None:
        return items, None
    from apps.settlements.pricing import on_the_day
    kept = kept_prices(items)
    total = ZERO
    for item in items:
        item.retail, item.mitra_missing, item.gap = None, False, None
        if item.product_id is None:
            continue
        factor, row = Decimal(item.unit_factor or 1), kept.get(item.pk)
        item.kept = row is not None
        price = {"list_price": row.list_price, "agreed_price": row.agreed_price, "agreed_from": row.agreed_from
            } if row else on_the_day(partner, item.product, item.variant)
        item.retail = Decimal(price["list_price"] or 0) * factor
        item.agreed_from, item.agreed = price["agreed_from"], None
        item.mitra_missing = price["agreed_price"] is None
        if not item.mitra_missing:
            item.agreed = Decimal(price["agreed_price"]) * factor
        item.typed = item.agreed is not None and abs(Decimal(item.unit_price) - item.agreed) > SAME * factor
        item.gap = (item.retail - Decimal(item.unit_price)) * Decimal(item.quantity)
        total += item.gap
    return items, total
