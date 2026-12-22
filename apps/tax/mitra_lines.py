"""Harga jual beside harga mitra on a mitra's invoice (display only, nothing is booked).

A sale to a mitra is charged at the harga mitra (``settlements.pricing.partner_price``). The invoice page shows the
catalog selling price next to it so the person sees what the mitra was given. The selling price is today's catalog
price (the invoice does not keep the price of the day of sale)."""
from decimal import Decimal

ZERO = Decimal(0)


def annotate(invoice, items):
    """Set ``retail`` (catalog price per the line's unit), ``mitra_missing`` (no harga mitra anywhere, so the line
    fell to the selling price) and ``gap`` (retail − charged, × qty) on each goods line of a mitra invoice. Returns
    ``(items, total gap)``; ``(items, None)`` when the invoice is not a mitra's."""
    items = list(items)
    partner = getattr(invoice.order, "consignment_partner", None) if invoice.order_id else None
    if partner is None:
        return items, None
    from apps.settlements.pricing import partner_price
    total = ZERO
    for item in items:
        item.retail, item.mitra_missing, item.gap = None, False, None
        if item.product_id is None:
            continue
        factor = Decimal(item.unit_factor or 1)
        base = item.variant.effective_price if item.variant_id else item.product.price
        item.retail = Decimal(base or 0) * factor
        item.mitra_missing = partner_price(partner, item.product, item.variant) is None
        item.gap = (item.retail - Decimal(item.unit_price)) * Decimal(item.quantity)
        total += item.gap
    return items, total
