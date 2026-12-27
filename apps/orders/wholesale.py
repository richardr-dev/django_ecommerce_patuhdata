"""Harga grosir: quantity price tiers a seller sets per product (e.g. 10+ pcs Rp45.000).

The tier is picked from the total quantity of the product in one order, all variants counted
together. A variant with its own price drops by the same percentage as the product price, so
an XL that costs more than an S stays more expensive at every tier.

The invoice, quotes, sales orders, the register and the sales Excel use ``quantity_prices``: the buyer pays the lower of
the quantity price and the price the line would have had (price list or retail). An agreed mitra price never changes, and
neither does a price typed by hand."""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

MAX_TIERS = 5


def tiers(product):
    """The product's tiers, lowest quantity first (uses a prefetch when there is one)."""
    return sorted(product.wholesale_prices.all(), key=lambda tier: tier.min_quantity)


def tier_for(product, quantity):
    """The tier that applies to ``quantity`` units of ``product``, or None."""
    chosen = None
    for tier in tiers(product):
        if quantity >= tier.min_quantity:
            chosen = tier
    return chosen


def tier_unit_price(product, variant, tier):
    """The unit price of this product/variant at ``tier`` (never above its regular price)."""
    regular = variant.effective_price if variant else product.price
    if tier is None:
        return regular
    if variant is None or variant.price is None or variant.price == product.price or not product.price:
        return min(regular, tier.price)
    scaled = (regular * tier.price / product.price).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return min(regular, scaled)


def form_tiers(product, variant=None):
    """``[[from units, price per unit], ...]`` for a form that prices lines in the browser."""
    return [[tier.min_quantity, float(tier_unit_price(product, variant, tier))] for tier in tiers(product)]


def quantity_prices(lines, follows, units=None):
    """Lower ``unit_price`` (per base unit) of the lines ``follows(line)`` accepts to their quantity price; returns the
    lines that changed. Every line counts towards the quantity, also one with a typed price. ``units``
    (``{product id: count}``) is a larger quantity bought before: a size swapped later keeps the price of its receipt."""
    counted = defaultdict(int)
    for line in lines:
        if line.get("product"):
            counted[line["product"].pk] += int(line["qty"]) * int(line.get("unit_factor") or 1)
    changed, chosen = [], {}
    for line in lines:
        product = line.get("product")
        if not product or not follows(line):
            continue
        if product.pk not in chosen:
            chosen[product.pk] = tier_for(product, max(counted[product.pk], int((units or {}).get(product.pk, 0))))
        tier = chosen[product.pk]
        price = tier_unit_price(product, line.get("variant"), tier)
        if tier and price < line["unit_price"]:
            line["unit_price"] = price
            changed.append(line)
    return changed


def product_quantities(lines):
    """Total quantity per product id over cart/order lines."""
    totals = defaultdict(int)
    for line in lines:
        totals[line["product"].id] += line["quantity"]
    return totals
