"""One sales report for every channel, built from the same orders the stock and the ledger use.

Per channel it shows what was sold, what was cancelled or returned, the cost of the goods, the
fees the marketplace kept (when its income report was imported), and the margin that is left.
A mitra's sales are valued at the price the mitra is billed, as in its settlement."""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Case, Count, DecimalField, ExpressionWrapper, F, Sum, Value, When
from django.db.models.functions import Coalesce

from apps.orders.models import Order, OrderItem

from .models import ChannelOrderIncome

CANCELLED = {"cancelled"}
RETURNED = {"returned", "refunded"}
UNPAID = {"pending", "payment_failed"}
MITRA = "reseller_sell_through"
ZERO = Decimal(0)
MONEY = DecimalField(max_digits=18, decimal_places=2)


def _money(value):
    return value or ZERO


def _cost(prefix=""):
    """Unit cost of an item: the cost copied at sale time, else the item's current cost."""
    return Coalesce(F(f"{prefix}unit_cost"), F(f"{prefix}variant__cost_price"),
        F(f"{prefix}product__cost_price"), Value(ZERO), output_field=MONEY)


def _mitra_price(prefix=""):
    return Coalesce(F(f"{prefix}ab_shop_price"), F(f"{prefix}variant__ab_shop_price"),
        F(f"{prefix}product__ab_shop_price"), F(f"{prefix}unit_price"), output_field=MONEY)


# Ad spend booked per marketplace (expense categories 6410-6440); 6400 Iklan & promosi is ads not tied to a channel.
ADS_ACCOUNTS = {"shopee": "6410", "tokopedia": "6420", "tiktok_shop": "6430", "lazada": "6440"}
GENERAL_ADS = "6400"


def ad_spend(store, start, end):
    """``({channel: amount}, general amount)`` from the ledger for the period, year-end closing left out."""
    from django.db.models import Sum

    from apps.accounting.ledger import YEAR_CLOSE
    from apps.accounting.models import JournalLine
    lines = JournalLine.objects.filter(entry__store=store, entry__date__range=(start, end),
        account__code__in=[*ADS_ACCOUNTS.values(), GENERAL_ADS]).exclude(entry__source_type=YEAR_CLOSE).exclude(
        entry__reverses__source_type=YEAR_CLOSE).values("account__code").annotate(d=Sum("debit"), c=Sum("credit"))
    by_code = {row["account__code"]: _money(row["d"]) - _money(row["c"]) for row in lines}
    return ({channel: by_code[code] for channel, code in ADS_ACCOUNTS.items() if by_code.get(code)},
        by_code.get(GENERAL_ADS, ZERO))


def _blank(channel):
    return {"channel": channel, "label": dict(Order.CHANNELS).get(channel, channel), "orders": 0,
        "gross": ZERO, "discount": ZERO, "net_sales": ZERO, "shipping": ZERO, "returns": ZERO,
        "return_count": 0, "cancelled_count": 0, "cancelled_value": ZERO, "cogs": ZERO,
        "fees": ZERO, "fee_orders": 0, "ads": ZERO}


def sales_report(store, start, end, *, channel=None, jenis=""):
    orders = Order.objects.filter(store=store, created_at__date__range=(start, end)).exclude(
        status__in=UNPAID).exclude(order_type="opening")
    if channel:
        orders = orders.filter(channel=channel)
    if jenis in ("mitra", "non"):   # Ke mitra / Bukan mitra
        orders = orders.filter(consignment_partner__isnull=(jenis == "non"))
    rows = defaultdict(lambda: None)

    def row(code):
        if rows[code] is None:
            rows[code] = _blank(code)
        return rows[code]

    selling = orders.exclude(status__in=CANCELLED | RETURNED)
    for r in selling.exclude(order_type=MITRA).values("channel").annotate(
            n=Count("id"), subtotal=Sum("subtotal"), discount=Sum("discount"),
            shipping=Sum("shipping_cost")):
        item = row(r["channel"])
        item["orders"] += r["n"]
        item["gross"] += _money(r["subtotal"])
        item["discount"] += _money(r["discount"])
        item["shipping"] += _money(r["shipping"])
    mitra_orders = selling.filter(order_type=MITRA)
    for r in mitra_orders.values("channel").annotate(n=Count("id"), shipping=Sum("shipping_cost")):
        item = row(r["channel"])
        item["orders"] += r["n"]
        item["shipping"] += _money(r["shipping"])
    for r in OrderItem.objects.filter(order__in=mitra_orders).values("order__channel").annotate(
            value=Sum(ExpressionWrapper(_mitra_price() * F("quantity"), output_field=MONEY))):
        row(r["order__channel"])["gross"] += _money(r["value"])
    for r in orders.filter(status__in=RETURNED).values("channel").annotate(
            n=Count("id"), total=Sum("total")):
        item = row(r["channel"])
        item["return_count"] += r["n"]
        item["returns"] += _money(r["total"])
    for r in orders.filter(status__in=CANCELLED).values("channel").annotate(
            n=Count("id"), total=Sum("total")):
        item = row(r["channel"])
        item["cancelled_count"] += r["n"]
        item["cancelled_value"] += _money(r["total"])
    for r in OrderItem.objects.filter(order__in=selling).values("order__channel").annotate(
            cogs=Sum(ExpressionWrapper(_cost() * F("quantity"), output_field=MONEY))):
        row(r["order__channel"])["cogs"] += _money(r["cogs"])
    # Ads taken out of a release are on the ledger's Iklan account and counted in ``ads`` below, not as a fee.
    fees = sum((F(name) for name in ChannelOrderIncome.FEES_WITHOUT_ADS[1:]), F("commission"))
    for r in ChannelOrderIncome.objects.filter(channel_order__order__in=selling).values(
            "channel_order__order__channel").annotate(
            fees=Sum(ExpressionWrapper(fees, output_field=MONEY)), n=Count("id")):
        item = row(r["channel_order__order__channel"])
        item["fees"] += _money(r["fees"])
        item["fee_orders"] += r["n"]
    # A sale entered from a sales sheet carries what the marketplace kept as a MarketplaceSaleCost instead.
    from apps.tax.models import MarketplaceSaleCost
    for r in MarketplaceSaleCost.objects.filter(invoice__order__in=selling).exclude(invoice__status="void").exclude(
            invoice__order__channel_order__income__isnull=False).values("invoice__order__channel").annotate(
            fees=Sum(F("fee") + F("shipping")), n=Count("invoice__order", distinct=True)):
        item = row(r["invoice__order__channel"])
        item["fees"] += _money(r["fees"])
        item["fee_orders"] += r["n"]
    ads, general_ads = ad_spend(store, start, end)
    for code, amount in ads.items():
        if jenis != "mitra" and (not channel or channel == code):   # own ads are not a mitra's sale
            row(code)["ads"] += amount
    table = sorted(rows.values(), key=lambda item: -item["gross"])
    for item in table:
        item["net_sales"] = item["gross"] - item["discount"]
        item["margin"] = item["net_sales"] - item["cogs"] - item["fees"]
        item["margin_pct"] = (item["margin"] * 100 / item["net_sales"]).quantize(Decimal("0.1")
            , rounding=ROUND_HALF_UP) if item["net_sales"] else ZERO
        item["after_ads"] = item["margin"] - item["ads"]
        item["after_ads_pct"] = (item["after_ads"] * 100 / item["net_sales"]).quantize(Decimal("0.1")
            , rounding=ROUND_HALF_UP) if item["net_sales"] else ZERO
        seen = item["orders"] + item["return_count"] + item["cancelled_count"]
        item["cancel_pct"] = (Decimal(item["cancelled_count"] + item["return_count"]) * 100
            / seen).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if seen else ZERO
        item["fees_known"] = item["fee_orders"] == item["orders"] and item["orders"] > 0
    totals = {key: sum((item[key] for item in table), ZERO) for key in (
        "orders", "gross", "discount", "net_sales", "shipping", "returns", "return_count",
        "cancelled_count", "cancelled_value", "cogs", "fees", "margin", "ads", "after_ads")}
    totals["margin_pct"] = (totals["margin"] * 100 / totals["net_sales"]).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP) if totals["net_sales"] else ZERO
    totals["general_ads"] = ZERO if channel or jenis == "mitra" else general_ads   # ads not tied to a channel
    totals["after_all_ads"] = totals["after_ads"] - totals["general_ads"]
    return {"channels": table, "totals": totals, "products": _products(selling),
        "customers": _customers(selling), "categories": _categories(store, selling, totals["gross"])}


def _measure():
    return {"units": 0, "revenue": ZERO, "cogs": ZERO, "products": 0, "missing_cost": 0}


def _add(into, row):
    for key in ("units", "products", "missing_cost"):
        into[key] += row[key] or 0
    into["revenue"] += _money(row["revenue"])
    into["cogs"] += _money(row["cogs"])


def _finish(row, gross):
    row["margin"] = row["revenue"] - row["cogs"]
    row["margin_pct"] = (row["margin"] * 100 / row["revenue"]).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if row["revenue"] else ZERO
    row["share"] = (row["revenue"] * 100 / gross).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if gross else ZERO
    return row


def _categories(store, selling, gross):
    """Sales per main category, each with its sub-categories (the product's own category, as a path).

    Revenue is the line value (the mitra price for a mitra's sale), before the order-level discount, so the
    categories add up to the report's ``gross``; HPP adds up to its ``cogs``. Marketplace fees are charged per
    order, not per item, so they are not split here and the margin is before fees. ``missing_cost`` counts the
    products sold without a cost price (their HPP is 0 and the margin looks too high)."""
    from django.db.models import Q

    from apps.catalog.models import Category

    items = OrderItem.objects.filter(order__in=selling).annotate(sold=_revenue(), unit_cost_now=_cost())
    rows = items.values("product__category_id").annotate(units=Sum("quantity"), revenue=Sum("sold"),
        cogs=Sum(ExpressionWrapper(F("unit_cost_now") * F("quantity"), output_field=MONEY)),
        products=Count("product_id", distinct=True),
        missing_cost=Count("product_id", distinct=True, filter=Q(unit_cost_now=0)))
    categories = {c.pk: c for c in Category.objects.filter(store=store).select_related("parent__parent")}
    groups = {}
    for row in rows:
        category = categories.get(row["product__category_id"])
        root = category.root if category else None
        key = root.pk if root else None
        group = groups.setdefault(key, dict(_measure(), id=key, name=root.name if root else "Tanpa kategori",
            children={}))
        _add(group, row)
        if category and category != root:
            label = Category.SEPARATOR.join(node.name for node in category.lineage[1:])
            child = group["children"].setdefault(category.pk, dict(_measure(), id=category.pk, name=label))
            _add(child, row)
        elif category:
            group["direct"] = True
            child = group["children"].setdefault(f"direct-{root.pk}", dict(_measure(), id=root.pk,
                name=f"Langsung di {root.name}"))
            _add(child, row)
    table = []
    for group in groups.values():
        children = [_finish(c, gross) for c in group.pop("children").values()]
        # A main category sold only directly (no sub-categories used) needs no breakdown row.
        group["children"] = sorted(children, key=lambda c: -c["revenue"]) if len(children) > 1 or not group.get(
            "direct") else []
        table.append(_finish(group, gross))
    table.sort(key=lambda g: (g["id"] is None, -g["revenue"]))
    return {"rows": table, "revenue": sum((g["revenue"] for g in table), ZERO),
        "cogs": sum((g["cogs"] for g in table), ZERO),
        "missing_cost": sum(g["missing_cost"] for g in table)}


def _products(selling, limit=15):
    items = OrderItem.objects.filter(order__in=selling).annotate(
        sold_value=_revenue(), unit_cost_now=_cost())
    rows = items.values("product_id", "product__name", "product__sku").annotate(
        units=Sum("quantity"), revenue=Sum("sold_value"),
        cogs=Sum(ExpressionWrapper(F("unit_cost_now") * F("quantity"), output_field=MONEY))
    ).order_by("-revenue")[:limit]
    return [{"name": r["product__name"], "sku": r["product__sku"], "quantity": r["units"],
        "revenue": _money(r["revenue"]), "cogs": _money(r["cogs"]),
        "margin": _money(r["revenue"]) - _money(r["cogs"])} for r in rows]


def _revenue():
    """What an item brought in: its line total, or the mitra price for a mitra's sale."""
    return Case(When(order__order_type=MITRA,
        then=ExpressionWrapper(_mitra_price() * F("quantity"), output_field=MONEY)),
        default=F("line_total"), output_field=MONEY)


def _customers(selling, limit=10):
    rows = selling.exclude(customer__isnull=True).values("customer_id", "customer__name").annotate(
        orders=Count("id"), total=Sum("total")).order_by("-total")[:limit]
    return [{"id": r["customer_id"], "name": r["customer__name"], "orders": r["orders"],
        "total": _money(r["total"])} for r in rows]


__all__ = ["sales_report"]
