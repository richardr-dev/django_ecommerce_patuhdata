"""The product page's "Penjualan & stok" panel (2026-12-12, user: "please continue on the product"): what the
product sold lately, its stock and what that stock is worth, so the page answers "is this selling?" without a
trip to the reports. Reads only, a fixed handful of queries."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, F, Max, Sum
from django.utils import timezone

DAYS = 30
NOT_SOLD = ("cancelled", "refunded", "returned", "expired", "payment_failed")


def sold_lines(lines):
    """The order lines that are sales, the one rule for the product page and the product list. An invoice on tempo or
    to a mitra waits for its money as a ``pending`` order and is a sale; a voided invoice and an opening order are not."""
    return lines.exclude(order__status__in=NOT_SOLD).exclude(order__order_type="opening").exclude(
        order__invoice__status="void")


def summary(product):
    """``free`` is the figure the product list shows: free units less stok minus (and safety stock)."""
    from apps.orders.models import OrderItem, StockDeficit
    since = timezone.now() - timedelta(days=DAYS)
    lines = sold_lines(OrderItem.objects.filter(product=product))
    recent = lines.filter(order__created_at__gte=since).aggregate(units=Sum("quantity"), value=Sum("line_total"),
        orders=Count("order", distinct=True))
    last = lines.aggregate(at=Max("order__created_at"))["at"]
    variants = list(product.variants.filter(is_active=True))
    if variants:
        units = sum(v.stock for v in variants)
        short = StockDeficit.objects.filter(variant__in=variants, released_at__isnull=True).aggregate(
            n=Sum(F("quantity") - F("covered")))["n"] or 0
        free = sum(v.stock - v.reserved for v in variants) - short
        value = sum(((v.cost_price if v.cost_price is not None else product.cost_price) or 0) * v.stock
            for v in variants)
        uncosted = sum(1 for v in variants if v.cost_price is None and product.cost_price is None)
    else:
        from .models import InventoryLevel, Product, annotate_stock_shown
        units = InventoryLevel.objects.filter(product=product).aggregate(n=Sum("on_hand"))["n"] or 0
        short, free = annotate_stock_shown(Product.objects.filter(pk=product.pk)).values_list(
            "stock_owed", "stock_shown").get()
        value = (product.cost_price or 0) * units
        uncosted = int(product.cost_price is None and units > 0)
    sold = recent["units"] or 0
    per_day = Decimal(sold) / DAYS
    return {"days": DAYS, "units": sold, "value": recent["value"] or Decimal(0), "orders": recent["orders"] or 0,
        "last": last, "stock": units, "free": free, "short": short, "stock_value": Decimal(value), "uncosted": uncosted,
        "cover": int(free / per_day) if per_day and free > 0 else None,
        "sku": variants[0].sku if variants else product.sku,
        # The parent SKU of a product with sizes is never on a document, so lists are searched by its name.
        "query": product.name if variants else product.sku}
