"""What a partner sees of a client's data before helping it onboard: the setup steps, the products it entered
and the sales invoices it made, each figure with the back-office page that fixes it. Reads only."""
from decimal import Decimal

from django.db.models import Count, Max, Q, Sum
from django.urls import reverse


def _products(store):
    from apps.accounting.stock_adjustments import books_started
    from apps.catalog import product_list
    from apps.catalog.models import Product, ProductVariant
    from apps.catalog.variant_dupes import duplicate_sizes

    tiles = product_list.counts(store)
    no_category = Product.objects.filter(store=store, is_active=True, category__isnull=True).count()
    sizes = ProductVariant.objects.filter(product__store=store, is_active=True)
    no_price = (Product.objects.filter(store=store, is_active=True, price__lte=0).count()
        + sizes.filter(price__isnull=False, price__lte=0).count())
    units = (Product.objects.filter(store=store, is_digital=False, variants__isnull=True).aggregate(
        n=Sum("inventory_levels__on_hand"))["n"] or 0) + (sizes.aggregate(n=Sum("stock"))["n"] or 0)
    from apps.accounting.inventory import stock_valuation
    value = stock_valuation(store)["shelf_value"]
    dupes = duplicate_sizes(store)
    base = reverse("merchant-entity-list", args=["products"])
    return {"active": tiles["active"] or 0, "inactive": tiles["inactive"] or 0, "sizes": sizes.count(),
        "no_cost": tiles["tanpa_hpp"] or 0, "no_photo": tiles["tanpa_foto"] or 0, "no_category": no_category,
        "no_price": no_price, "units": units, "value": value, "duplicates": dupes,
        "duplicate_units": sum(v.stock for r in dupes for v in r["variants"][:-1]),
        "books_started": books_started(store), "url": base,
        "url_no_cost": f"{base}?data=tanpa_hpp", "url_no_category": f"{base}?data=tanpa_kategori",
        "url_no_photo": f"{base}?data=tanpa_foto"}


def _invoices(store):
    from apps.tax.models import Invoice, InvoiceDraft
    rows = Invoice.objects.filter(store=store)
    live = rows.exclude(status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening")
    figures = live.aggregate(n=Count("pk"), total=Sum("total"), last=Max("issued_on"),
        open=Count("pk", filter=Q(status__in=[Invoice.STATUS_ISSUED, Invoice.STATUS_PARTIAL, Invoice.STATUS_OVERDUE])),
        overdue=Count("pk", filter=Q(status=Invoice.STATUS_OVERDUE)))
    return {"count": figures["n"] or 0, "total": figures["total"] or Decimal(0), "last": figures["last"],
        "open": figures["open"] or 0, "overdue": figures["overdue"] or 0,
        "void": rows.filter(status=Invoice.STATUS_VOID).count(),
        "opening": rows.filter(order__order_type="opening").count(),
        "drafts": InvoiceDraft.objects.filter(store=store).count(),
        "url": reverse("merchant-sales-invoices"), "url_drafts": reverse("merchant-invoice-drafts")}


def checks(store, today):
    """The books checks that are not OK, worst first (run on request: it reads the whole ledger)."""
    from apps.accounting.controls import run_checks
    order = {"fail": 0, "error": 0, "warn": 1, "info": 2}
    found = [c for c in run_checks(store, today) if c.status != "ok"]
    return sorted(found, key=lambda c: order.get(c.status, 3))


def build(store):
    from apps.orders.onboarding import books_setup_steps
    steps = books_setup_steps(store)
    return {"steps": steps, "steps_done": sum(1 for s in steps if s.done), "products": _products(store),
        "invoices": _invoices(store)}
