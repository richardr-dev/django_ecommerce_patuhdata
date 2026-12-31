"""Akses per lokasi (site): a staff member may be limited to some of the company's locations.

A *site* is a ``catalog.Warehouse``: a warehouse, a branch or an outlet (``is_outlet``). Roles (``permissions.MATRIX``)
still say *what* a person may do; sites say *where*:

* The owner, and every staff member whose ``StoreStaff.sites`` is empty, works on **every site** (the default, so
  nobody lost access when this was added). A cashier pinned to an outlet (``StoreStaff.outlet``) counts as limited to
  that outlet.
* A person **limited to sites** sees and changes only documents of those sites, and only the pages that are
  site-aware (``SITE_LINKS``: invoices, the register, stock and its documents, purchase orders and goods receipts,
  products). Company-wide pages (ledger, reports, cash and bank, tax, closing, settings, marketplace, customers'
  balances) are closed to them (``SiteScopeMiddleware``, status 403) and hidden from the sidebar, because their
  figures add up every site.
* A document of another site answers 404 wherever it is opened (``DOCUMENTS``: the URL's document id is looked up
  once, centrally), and a document with no site (company level) is not theirs either.
* Lists filter with ``scope(queryset, user, store, "warehouse")`` and location pickers with ``warehouses(...)``.
  New code: a site-aware page filters its list and pickers here; a page left out of ``SITE_LINKS`` stays closed to
  limited people, which is the safe default.

Only a person who works on every site manages staff and their sites (Pengaturan is company-wide).
"""
from django.http import Http404
from django.urls import Resolver404, resolve

# Sidebar links (``merchant_nav.link_key``) a person limited to sites may open; their detail pages follow them.
SITE_LINKS = frozenset({
    "merchant-sales-invoices", "merchant-pos",
    "merchant-purchase-orders", "merchant-goods-receipts",
    "merchant-stock", "merchant-stock-counts", "merchant-stock-adjustments", "merchant-stock-requests",
    "merchant-pack-check",
    "merchant-entity-list/products",
})
# Pages no sidebar link claims that a limited person may still open.
SITE_PAGES = frozenset({
    "merchant-invoice-new", "merchant-invoice-edit", "merchant-invoice-duplicate", "merchant-invoice-detail",
    "merchant-invoice", "merchant-customer-search", "merchant-customer-quick-add",
    "merchant-goods-receipt-new", "merchant-purchase-order-new", "merchant-stock-adjustment-new",
    "merchant-stock-request-new", "merchant-pos-register-new", "merchant-help",
    "merchant-setup-widget", "merchant-profile", "merchant-account-security",
})
# Pages under a site-aware link that act on many sites at once or on documents without a site.
SITE_CLOSED = frozenset({
    "merchant-invoice-batch", "merchant-invoice-batch-job", "merchant-invoice-batch-template",
    "merchant-invoice-drafts", "merchant-invoice-draft-autosave", "merchant-invoice-returnable",
    "merchant-invoices-combined", "merchant-invoice-exchange", "merchant-pos-settings", "merchant-invoice-audit",
    "merchant-product-import", "merchant-product-import-marketplace", "merchant-product-import-template",
})

# URL keyword → (model path, site fields). A document is the person's when any field names one of their sites.
DOCUMENTS = {
    "invoice_id": ("tax.Invoice", ("warehouse",)),
    "po_id": ("accounting.PurchaseOrder", ("warehouse",)),
    "count_id": ("accounting.StockCount", ("warehouse",)),
    "adjustment_id": ("accounting.StockAdjustment", ("warehouse",)),
    "register_id": ("pos.PosRegister", ("outlet",)),
    "shift_id": ("pos.PosShift", ("register__outlet",)),
    "sale_id": ("pos.PosSale", ("register__outlet",)),
    "outlet_id": ("catalog.Warehouse", ("pk",)),
}
# Keywords whose meaning depends on the page.
NAMED_DOCUMENTS = {
    "merchant-goods-receipt": ("receipt_id", "accounting.GoodsReceipt", ("warehouse",)),
    "merchant-stock-request": ("request_id", "orders.StockRequest", ("from_warehouse", "to_warehouse")),
}


def _member(user, store):
    cache = getattr(user, "_site_members", None)
    if cache is None:
        cache = user._site_members = {}
    if store.pk not in cache:
        member = store.staff_members.filter(user=user).first()
        cache[store.pk] = (member, frozenset(member.sites.values_list("pk", flat=True)) if member else frozenset())
    return cache[store.pk]


def allowed(user, store):
    """``None`` when ``user`` works on every site of ``store``; else the frozenset of warehouse ids they may use
    (empty for someone who is not staff at all)."""
    if user is None or not user.is_authenticated:
        return frozenset()
    if store.owner_id == user.id or user.is_superuser:
        return None
    member, sites = _member(user, store)
    if member is None:
        return frozenset()
    if sites:
        return sites
    if member.role == "cashier" and member.outlet_id:
        return frozenset({member.outlet_id})
    return None


def limited(user, store):
    return allowed(user, store) is not None


def may(user, store, warehouse):
    """Whether ``user`` may work on ``warehouse`` (a Warehouse, an id or ``None`` for a company-level document)."""
    sites = allowed(user, store)
    if sites is None:
        return True
    pk = getattr(warehouse, "pk", warehouse)
    return pk is not None and int(pk) in sites


def require(user, store, warehouse):
    if not may(user, store, warehouse):
        raise Http404


def warehouses(user, store, queryset=None):
    """The locations ``user`` may pick, from ``queryset`` (default: the company's warehouses)."""
    if queryset is None:
        from apps.catalog.models import Warehouse
        queryset = Warehouse.objects.filter(store=store)
    sites = allowed(user, store)
    return queryset if sites is None else queryset.filter(pk__in=sites)


def scope(queryset, user, store, *fields):
    """Keep the rows of ``queryset`` whose site (any of ``fields``) is one of the person's sites."""
    sites = allowed(user, store)
    if sites is None:
        return queryset
    from django.db.models import Q
    condition = Q(pk__in=[])
    for field in fields or ("warehouse",):
        condition |= Q(**{f"{field}__in": sites})
    return queryset.filter(condition)


def default_site(user, store):
    """The one site a limited person works on when a form leaves the location empty, else ``None``."""
    sites = allowed(user, store)
    if sites and len(sites) == 1:
        return next(iter(sites))
    return None


# Pages -------------------------------------------------------------------------------------------------------

def _claiming_link(path):
    from apps.billing.modules import _rules
    from apps.orders.templatetags.merchant_nav import _score, link_key
    best, found = 0, None
    for link, href, _open in _rules():
        if link.query:
            continue
        score = _score(link, path, href, {})
        if score > best:
            best, found = score, link_key(link)
    return found


def page_open(path, url_name):
    """Whether a person limited to sites may open ``path``."""
    if url_name in SITE_CLOSED:
        return False
    if url_name in SITE_PAGES:
        return True
    return _claiming_link(path) in SITE_LINKS


def _document_site_ok(user, store, match):
    from django.apps import apps
    checks = []
    named = NAMED_DOCUMENTS.get(match.url_name)
    if named and named[0] in match.kwargs:
        checks.append((match.kwargs[named[0]], named[1], named[2]))
    for key, (model, fields) in DOCUMENTS.items():
        if key in match.kwargs:
            checks.append((match.kwargs[key], model, fields))
    sites = allowed(user, store)
    for pk, model_path, fields in checks:
        model = apps.get_model(model_path)
        rows = model.objects.filter(pk=pk)
        if hasattr(model, "store_id"):
            rows = rows.filter(store=store)
        values = rows.values_list(*fields)
        row = values.first()
        if row is None:
            continue            # not found: the view answers 404 itself
        if not any(value in sites for value in row if value is not None):
            return False
    return True


class SiteScopeMiddleware:
    """A person limited to sites opening a company-wide page gets ``company/site_locked.html`` (403); a document of
    another site answers 404 before its view runs."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        user = getattr(request, "user", None)
        if path.startswith("/books/") and user is not None and user.is_authenticated and not user.is_superuser:
            from apps.shops.trial import _store_of
            store = _store_of(request)
            if store is not None and limited(user, store):
                try:
                    match = resolve(path)
                except Resolver404:
                    return self.get_response(request)
                member, _sites = _member(user, store)
                cashier = member is not None and member.role == "cashier"
                # A cashier never uses the back office: their role already answers 404 there and Beranda sends them
                # to the register, so only another outlet's documents are checked for them here.
                if match.url_name == "merchant-dashboard" and not cashier:
                    from django.shortcuts import redirect
                    return redirect("merchant-sales-invoices")   # Beranda adds up every site
                if not cashier and not page_open(path, match.url_name):
                    from django.shortcuts import render
                    return render(request, "merchant/site_locked.html", {"store": store}, status=403)
                if not _document_site_ok(user, store, match):
                    raise Http404
        return self.get_response(request)


class SiteError(ValueError):
    pass


def resolve_site(user, store, chosen):
    """The location a new document gets. For a person limited to sites it must be one of theirs; left empty it is
    their only one (with several, they must choose). Everyone else keeps what they chose, empty included."""
    sites = allowed(user, store)
    if sites is None:
        return chosen
    if chosen is None:
        pk = default_site(user, store)
        if pk is None:
            raise SiteError("Pilih lokasi (gudang atau outlet) Anda.")
        from apps.catalog.models import Warehouse
        return Warehouse.objects.get(pk=pk)
    if chosen.pk not in sites:
        raise SiteError("Lokasi itu di luar akses Anda.")
    return chosen


def set_sites(store, member, ids, *, actor):
    """Limit ``member`` to the warehouses ``ids`` (empty: every site). Only someone who works on every site may do
    this, so a branch admin can never widen anyone's access, their own included."""
    from apps.catalog.models import Warehouse
    from apps.shops.audit import log as audit_log
    if limited(actor, store):
        raise SiteError("Hanya pemilik atau staf dengan akses semua lokasi yang bisa mengatur lokasi.")
    wanted = {int(pk) for pk in ids if str(pk).isdigit()}
    found = list(Warehouse.objects.filter(store=store, pk__in=wanted))
    if len(found) != len(wanted):
        raise SiteError("Lokasi tidak ditemukan.")
    member.sites.set(found)
    for user in (member.user,):
        user.__dict__.pop("_site_members", None)
    audit_log(store, actor, "staff.sites_changed", member.user, sites=[w.name for w in found] or "semua")
    return found


def label(member):
    names = [w.name for w in member.sites.all()]
    return ", ".join(names) if names else "Semua lokasi"
