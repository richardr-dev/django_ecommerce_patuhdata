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
    from apps.kitchen.services import ingredient_only
    no_price = (Product.objects.filter(store=store, is_active=True, price__lte=0).exclude(pk__in=ingredient_only(store)).count()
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
    """The books checks (run on request: they read the whole ledger): ``{"ok": n, "problems": [...], "info": [...]}``,
    problems worst first."""
    from apps.accounting.controls import run_checks
    order = {"fail": 0, "error": 0, "warn": 1}
    found = run_checks(store, today)
    problems = sorted((c for c in found if c.status in order), key=lambda c: order[c.status])
    return {"ok": sum(1 for c in found if c.status == "ok"), "problems": problems,
        "info": [c for c in found if c.status == "info"]}


def build(store):
    from apps.orders.onboarding import books_setup_steps
    steps = books_setup_steps(store)
    return {"steps": steps, "steps_done": sum(1 for s in steps if s.done), "products": _products(store),
        "invoices": _invoices(store)}


def overview(stores, partner=None):
    """One row per company for the partner's dashboard and company list, in a fixed number of queries per company
    (the setup steps) plus grouped counts: ``{store id: {...}}``. ``partner`` marks where their access is open."""
    from apps.catalog.models import Product
    from apps.catalog.variant_dupes import duplicate_sizes
    from apps.orders.onboarding import books_setup_steps
    from apps.tax.models import Invoice

    from .models import AuditLog, StoreStaff

    ids = [s.pk for s in stores]
    products = {r["store_id"]: r for r in Product.objects.filter(store_id__in=ids, is_active=True).values(
        "store_id").annotate(n=Count("pk"), no_cost=Count("pk", filter=Q(cost_price__isnull=True, is_digital=False)))}
    invoices = {r["store_id"]: r for r in Invoice.objects.filter(store_id__in=ids).exclude(
        status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening").values(
        "store_id").annotate(n=Count("pk"), total=Sum("total"), last=Max("issued_on"))}
    activity = dict(AuditLog.objects.filter(store_id__in=ids).values("store_id").annotate(
        last=Max("created_at")).values_list("store_id", "last"))
    opened = set()
    if partner is not None:
        opened = set(StoreStaff.objects.filter(store_id__in=ids, user=partner).values_list("store_id", flat=True))
    rows = {}
    for store in stores:
        steps = books_setup_steps(store)
        done = sum(1 for s in steps if s.done)
        product = products.get(store.pk, {})
        invoice = invoices.get(store.pk, {})
        dupes = duplicate_sizes(store)
        todo = next((s for s in steps if not s.done), None)
        rows[store.pk] = {"done": done, "steps": len(steps), "pct": round(done * 100 / max(len(steps), 1)),
            "next": todo.title if todo else "", "products": product.get("n", 0), "no_cost": product.get("no_cost", 0),
            "invoices": invoice.get("n", 0), "sales": invoice.get("total") or Decimal(0), "last_invoice": invoice.get("last"),
            "duplicates": len(dupes), "last_activity": activity.get(store.pk), "access": store.pk in opened,
            "issues": len(dupes) + (1 if product.get("no_cost") else 0)}
    return rows
