"""Periksa dulu: what an order file will do before anything is written.

Reads the parsed orders with the same rule as ``services.import_orders`` (``decide``) and reports: how many orders
become sales, are brought up to date, wait, or are left out; the value of the new sales; units that came back on
orders that stand (credited); SKUs that match nothing in the catalog, each with a suggested catalog SKU that the
person can confirm (saved as a ``SkuAlias``, read by every later import); and the items the new sales take beyond
the shelf. Nothing is written."""
from collections import OrderedDict
from decimal import Decimal

from apps.catalog.models import Bundle, InventoryLevel, Product, ProductVariant

from .adapters import PLATFORMS
from .lifecycle import REVERSING
from .mapping import find_mapping
from .models import SalesChannel
from .services import _catalog_item, decide, import_rule, known_orders

NO_SKU = "[Tanpa SKU:"


def channel_for(store, platform):
    """The shop an import of ``platform`` lands in, or None when it has never been imported (nothing mapped)."""
    return SalesChannel.objects.filter(store=store, platform=platform, is_active=True).first()


def _match(store, channel, sku):
    """``(product, variant, bundle)`` for a marketplace SKU, without the review queue an import writes to."""
    if channel is not None:
        product, variant, bundle = find_mapping(channel, sku)
        if product or bundle:
            return product, variant, bundle
    else:
        code = (sku or "").strip()
        bundles = Bundle.objects.filter(store=store, is_active=True)
        bundle = bundles.filter(sku=code).first() or bundles.filter(sku__iexact=code).first()
        if bundle:
            return None, None, bundle
    found = _catalog_item(store, sku)
    if not found:
        return None, None, None
    return found[0], found[1], None


def _available(product, variant):
    """Free units on the shelf, or None for an untracked product (no inventory level: never short)."""
    if variant is not None:
        return variant.available_stock
    levels = InventoryLevel.objects.filter(product=product, warehouse__is_active=True)
    if not levels.exists():
        return None
    return sum(level.available for level in levels)


def check(store, platform, orders, *, states=None, status_map=None, soft=False, skipped=0):
    """The report the page shows (a dict)."""
    channel = channel_for(store, platform)
    finished_only, include_cancelled, wanted = import_rule(states, finished_only=platform != "manual")
    known = known_orders(channel, (o.external_id for o in orders)) if channel else set()
    counts = {"new": 0, "update": 0, "cancelled": 0, "not_finished": 0, "cancelled_skipped": 0,
        "status_skipped": 0, "unpaid": skipped}
    value = Decimal(0)
    returned_units, returned_orders = 0, 0
    unknown = OrderedDict()      # code -> {"code", "name", "orders"}
    has_sizes = OrderedDict()    # code of a parent with sizes -> name
    needs = OrderedDict()        # (product id, variant id) -> [product, variant, units, code]
    from apps.tax.models import Invoice
    numbers = [o.external_id for o in orders if o.external_id not in known]
    from_sheet = set()
    for start in range(0, len(numbers), 500):
        from_sheet |= set(Invoice.objects.filter(store=store, order__channel_order__isnull=True,
            order__external_order_id__in=numbers[start:start + 500]).exclude(status=Invoice.STATUS_VOID)
            .values_list("order__external_order_id", flat=True))
    sheet_orders = 0
    for data in orders:
        data, skip = decide(data, known, wanted=wanted, finished_only=finished_only,
            include_cancelled=include_cancelled, status_map=status_map)
        if skip:
            counts[skip] += 1
            continue
        if data.external_id in from_sheet:
            sheet_orders += 1
        if data.external_id in known:
            counts["update"] += 1
        elif data.state in REVERSING:
            counts["cancelled"] += 1
            continue
        else:
            counts["new"] += 1
            value += data.total
        units = sum(line.returned for line in data.lines)
        if units and data.state not in REVERSING:
            returned_units += units
            returned_orders += 1
        if data.external_id in known:
            continue
        for line in data.lines:
            product, variant, bundle = _match(store, channel, line.sku)
            if bundle is not None:
                parts = [(item.product, item.variant, item.quantity * line.quantity) for item in
                    bundle.items.select_related("product", "variant")]
            elif product is None:
                row = unknown.setdefault(line.sku, {"code": line.sku, "name": line.name, "orders": 0})
                row["orders"] += 1
                continue
            elif variant is None and product.variants.filter(is_active=True).exists():
                has_sizes.setdefault(line.sku, product.name)
                continue
            else:
                parts = [(product, variant, line.quantity)]
            for part_product, part_variant, quantity in parts:
                key = (part_product.pk, part_variant.pk if part_variant else None)
                need = needs.setdefault(key, [part_product, part_variant, 0, line.sku])
                need[2] += quantity
    short = []
    if not soft:
        for product, variant, units, code in needs.values():
            available = _available(product, variant)
            if available is not None and units > available:
                short.append({"name": f"{product.name}{' · ' + variant.name if variant else ''}",
                    "sku": (variant.sku if variant else product.sku) or code, "wanted": units,
                    "available": available,
                    "no_cost": (variant.cost_price if variant else None) is None and product.cost_price is None})
    return {"platform_label": PLATFORMS[platform].label if platform in PLATFORMS else "file",
        "orders": len(orders), "counts": counts, "value": value, "from_sheet": sheet_orders,
        "returned_units": returned_units, "returned_orders": returned_orders,
        "unknown": _with_suggestions(store, list(unknown.values())),
        "has_sizes": [{"code": code, "name": name} for code, name in has_sizes.items()],
        "short": short, "allow_minus": store.allow_negative_stock, "soft": soft,
        "states_chosen": states is not None}


def _with_suggestions(store, rows):
    """Each unknown code with the catalog SKU it most likely means: the same letters and digits, a SKU it starts
    with, or (for a line without a SKU) the one product whose name the line carries."""
    if not rows:
        return rows
    from apps.tax.invoice_batch import catalog_codes, suggest_sku
    codes = catalog_codes(store)
    shown = {sku.lower(): sku for sku, _label in codes}
    for row in rows:
        code = row["code"]
        suggested = "" if code.startswith(NO_SKU) else shown.get(suggest_sku(code, list(shown)), "")
        if not suggested and row["name"]:
            suggested = _by_name(store, row["name"])
        row["suggested"] = suggested
        row["no_sku"] = code.startswith(NO_SKU)
    return rows


def _by_name(store, name):
    """The SKU of the only active product (without sizes) whose name equals the line's product name."""
    found = list(Product.objects.filter(store=store, is_active=True, name__iexact=name.strip()).exclude(sku="")[:2])
    if len(found) != 1 or ProductVariant.objects.filter(product=found[0], is_active=True).exists():
        return ""
    return found[0].sku

