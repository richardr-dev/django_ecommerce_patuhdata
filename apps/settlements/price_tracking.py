"""One mitra's prices and where they were used: its own price per product, what was sold at it, on which invoice, and
who changed it when. Reads only; a price is changed through ``pricing.set_price``."""
from decimal import Decimal

from django.db.models import Count, Exists, F, Max, OuterRef, Q, Sum

from apps.catalog.models import Product
from apps.orders.models import OrderItem
from apps.shops.models import AuditLog

from .models import PartnerProductPrice
from .pricing import GENERAL, OWN

ZERO = Decimal(0)
NOT_SOLD = ["cancelled", "expired", "payment_failed"]


def sales(store, partner):
    """The goods lines sold to this mitra that still stand: on an invoice that is not void, or reported by the mitra."""
    return OrderItem.objects.filter(order__store=store, order__consignment_partner=partner).exclude(
        order__status__in=NOT_SOLD).exclude(order__invoice__status="void")


def products(store, partner, query=""):
    """The products to list: with a search, whatever matches; without, those with this mitra's own price, a general
    Harga mitra, or already sold to it. Each carries ``own`` and ``sizes``."""
    rows = Product.objects.filter(store=store, is_active=True)
    if query:
        for word in query.split():
            rows = rows.filter(Q(name__icontains=word) | Q(sku__icontains=word) | Exists(
                Product.variants.rel.related_model.objects.filter(product=OuterRef("pk"), sku__icontains=word)))
    else:
        rows = rows.filter(Exists(PartnerProductPrice.objects.filter(partner=partner, product=OuterRef("pk")))
            | Q(ab_shop_price__isnull=False) | Q(variants__ab_shop_price__isnull=False)
            | Exists(sales(store, partner).filter(product=OuterRef("pk")))).distinct()
    return rows.order_by("name", "id")


def fill(store, partner, page):
    """Add to each product of one page: ``own`` (this mitra's price row), ``sizes`` and what was sold to the mitra."""
    ids = [p.pk for p in page]
    own = {row.product_id: row for row in PartnerProductPrice.objects.filter(partner=partner, product__in=ids)}
    sold = {row["product_id"]: row for row in sales(store, partner).filter(product__in=ids).values("product_id").annotate(
        units=Sum("quantity"), value=Sum("line_total"), last=Max("order__created_at"), times=Count("order", distinct=True))}
    sizes = dict(Product.objects.filter(pk__in=ids, variants__is_active=True).annotate(
        n=Count("variants")).values_list("pk", "n"))
    size_prices = set(Product.objects.filter(pk__in=ids, variants__is_active=True,
        variants__ab_shop_price__isnull=False).values_list("pk", flat=True))
    for product in page:
        product.own, product.sold, product.sizes = own.get(product.pk), sold.get(product.pk), sizes.get(product.pk, 0)
        product.sizes_differ = product.pk in size_prices
    return page


def used(store, partner, product_id=None):
    """The sales lines, newest first, for ``explain`` (which adds the prices to one page of them)."""
    rows = sales(store, partner).select_related("order", "order__invoice", "product", "variant")
    if product_id:
        rows = rows.filter(product_id=product_id)
    return rows.annotate(day=F("order__created_at")).order_by("-order__created_at", "-id")


def explain(rows):
    """Per line: ``paid`` (per piece) and ``how``: khusus, umum, none (no harga mitra set), typed (something else than
    the harga mitra was charged) or old (sold before prices were kept, so nothing is claimed)."""
    for row in rows:
        row.invoice = getattr(row.order, "invoice", None)
        row.paid = row.unit_price if row.invoice else row.effective_ab_shop_price
        if row.list_price is None:
            row.how = "old"
        elif row.agreed_price is None:
            row.how = "none"
        elif abs(Decimal(row.paid) - row.agreed_price) > Decimal("0.5"):
            row.how = "typed"
        else:
            row.how = row.agreed_from if row.agreed_from in (OWN, GENERAL) else "umum"
    return rows


def changes(store, partner, limit=30):
    """Who changed which price, newest first: ``[{"when", "who", "product", "sku", "old", "new"}]``."""
    def money(text):
        return Decimal(text) if text else None
    return [{"when": row.created_at, "who": row.actor, "product": row.details.get("product", ""),
        "sku": row.details.get("sku", ""), "old": money(row.details.get("old")), "new": money(row.details.get("new"))}
        for row in AuditLog.objects.filter(store=store, action="settlement.price_changed", object_id=str(partner.pk),
            object_type="ConsignmentPartner").select_related("actor").order_by("-created_at")[:limit]]
