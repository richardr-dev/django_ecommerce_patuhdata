"""Menu pribadi: the owner picks which sidebar menus one staff member sees.

Roles (``permissions.MATRIX``) say *what* a person may do and sites (``shops/sites.py``) say *where*; the menu says
*which pages* they open, so a warehouse hand can be given only "Stok gudang" and "Penerimaan barang".

* ``StoreStaff.menu`` holds sidebar link keys (``merchant_nav.link_key``) plus ``HOME`` for Beranda. Empty means every
  menu the role already has (the default, so nobody lost anything when this was added).
* The choices are the links that person's role, the plan and the company's switches already show (``choices``):
  a menu never widens a role, it only narrows it.
* A page is open when the sidebar link that claims it (the most specific, as the plan lock judges it) is chosen;
  detail and form pages follow their list. A page no link claims (sign-out, search, the small JSON helpers forms
  call, generic pages that check the role themselves) stays open, except Beranda, which then sends the person to
  their first menu.
* ``MenuScopeMiddleware`` answers 403 with ``merchant/menu_locked.html``; the sidebar, Buat baru and the search
  leave out what is closed (``page_visible``).

The owner and a superuser are never limited; nobody limits their own account.
"""
from django.http import Http404
from django.urls import Resolver404, resolve

HOME = "merchant-dashboard"
# Who opens which page is decided only by a person who opens every page: otherwise a limited admin would widen themselves.
MANAGE = frozenset({"merchant-staff", "merchant-access"})
# Pages under no sidebar link of their own: they follow the menu they belong to (their address does not show it).
FOLLOWS = {"merchant-orders-csv": "merchant-orders", "merchant-invoice": "merchant-sales-invoices",
    "merchant-subscribers-csv": "merchant-customers", "merchant-store-toggle": "merchant-online-store"}


class MenuError(ValueError):
    pass


def _member(user, store):
    from apps.shops import sites
    return sites._member(user, store)[0]


def allowed(user, store):
    """``None`` when ``user`` sees every menu of their role in ``store``; else the frozenset of chosen keys."""
    if user is None or not user.is_authenticated or user.is_superuser or store.owner_id == user.id:
        return None
    member = _member(user, store)
    if member is None or not member.menu:
        return None
    return frozenset(member.menu)


def limited(user, store):
    return allowed(user, store) is not None


def choices(store, role):
    """Sidebar groups a person with ``role`` could see in ``store``: ``[{"label", "links": [(key, label)]}]``.
    A group shown as one entry (Analisis) is one choice holding every key of its tabs, joined by a space."""
    from django.conf import settings

    from apps.billing.modules import full_books, link_open
    from apps.orders.nav_access import REFUSED
    from apps.orders.templatetags.merchant_nav import NAV, _url, link_key
    from apps.shops.permissions import screen_role
    screen = screen_role(role)
    refused = REFUSED.get(role, frozenset())
    everything = full_books(store)
    flags = {"storefront": settings.STOREFRONT_ENABLED}
    out = [{"label": "Beranda", "links": [(HOME, "Beranda")]}]
    for _title, groups in NAV:
        for group in groups:
            if group.when and not flags.get(group.when, True):
                continue
            links = []
            for link in group.links:
                key = link_key(link)
                if link.roles and screen not in link.roles or key in refused:
                    continue
                if not everything and not link_open(group.label, link):
                    continue
                if link.when and not flags.get(link.when, True):
                    continue
                if _url(link.url, link.args) is None:
                    continue
                links.append((key, link.label))
            if not links:
                continue
            if group.single:
                links = [(" ".join(key for key, _label in links), group.label)]
            out.append({"label": group.label, "links": links})
    return out


def _keys(store, role):
    return {key for group in choices(store, role) for joined, _label in group["links"] for key in joined.split()}


def set_menu(store, member, keys, *, actor):
    """Limit ``member`` to the menus ``keys`` (empty: every menu of the role). Returns the keys kept."""
    from apps.shops.audit import log as audit_log
    if member.user_id == actor.id:
        raise MenuError("Anda tidak bisa mengatur menu Anda sendiri.")
    if member.user_id == store.owner_id:
        raise MenuError("Menu pemilik tidak bisa dibatasi.")
    wanted = {part for key in keys for part in str(key).split() if part}
    possible = _keys(store, member.role)
    if wanted - possible:
        raise MenuError("Ada menu yang tidak termasuk peran orang ini.")
    if wanted == possible:
        wanted = set()          # everything ticked = no limit, so a menu added later is not missed
    wanted -= MANAGE
    order = [key for group in choices(store, member.role) for joined, _label in group["links"]
        for key in joined.split()]
    kept = [key for key in order if key in wanted]
    member.menu = kept
    member.save(update_fields=["menu"])
    member.user.__dict__.pop("_site_members", None)
    labels = [label for group in choices(store, member.role) for joined, label in group["links"]
        if set(joined.split()) & set(kept)]
    audit_log(store, actor, "staff.menu_changed", member.user, menu=labels or "semua menu perannya")
    return labels


def label(store, member):
    """"Semua halaman perannya" or "3 halaman" for the Staf table."""
    if not member.menu:
        return "Semua halaman perannya"
    count = sum(1 for group in choices(store, member.role) for joined, _label in group["links"]
        if set(joined.split()) & set(member.menu))
    return f"{count} halaman"


def keep_within_role(store, member):
    """After a role change: drop the chosen pages the new role does not have. True when none was left, so the person
    now has every page of the new role and the choice must be made again."""
    if not member.menu:
        return False
    possible = _keys(store, member.role)
    member.menu = [key for key in member.menu if key in possible]
    member.save(update_fields=["menu"])
    return not member.menu


def open_pages(user, store):
    """What ``user`` can open in ``store``, for their own profile: ``[{"label", "links": [label]}]``."""
    from apps.shops import sites
    keys, member = allowed(user, store), _member(user, store)
    everyone = store.owner_id == user.id or user.is_superuser
    role = "admin" if everyone or member is None else member.role
    by_site = not everyone and sites.limited(user, store)
    out = []
    for group in choices(store, role):
        links = [label for joined, label in group["links"] if (keys is None or set(joined.split()) & keys)
            and (not by_site or set(joined.split()) & sites.SITE_LINKS)]
        if links:
            out.append({"label": group["label"], "links": links})
    return out


def _claiming(path):
    from apps.shops.sites import _claiming_link
    return _claiming_link(path)


def page_open(keys, path, url_name):
    """Whether a person limited to the menus ``keys`` may open ``path``."""
    if url_name == HOME:
        return HOME in keys
    claimed = FOLLOWS.get(url_name) or _claiming(path)
    if claimed is None and path.startswith("/books/setup/"):
        return False            # a list without a menu of its own (pelanggan newsletter)
    return claimed is None or claimed in keys


def first_page(store, keys):
    """Where a person limited to ``keys`` lands instead of Beranda."""
    from apps.orders.templatetags.merchant_nav import NAV, _url, link_key
    for _title, groups in NAV:
        for group in groups:
            for link in group.links:
                if link_key(link) in keys and (href := _url(link.url, link.args)):
                    return href + (f"?{link.query}" if link.query else "")
    return None


def page_visible(request, store, path):
    """Whether a link to ``path`` should be shown to this person: their menu, their sites and their role's refused
    links all agree. Used by the search, so it never lists what the page would refuse."""
    user = request.user
    if user.is_superuser or store.owner_id == user.id:
        return True
    try:
        match = resolve(path.split("?", 1)[0])
    except Resolver404:
        return False
    keys = allowed(user, store)
    if keys is not None and not page_open(keys, path, match.url_name):
        return False
    from apps.shops import sites
    if sites.limited(user, store) and not sites.page_open(path, match.url_name):
        return False
    member = _member(user, store)
    if member is not None:
        from apps.orders.nav_access import REFUSED
        claimed = _claiming(path)
        if claimed and claimed in REFUSED.get(member.role, frozenset()):
            return False
    return True


class MenuScopeMiddleware:
    """A person with a personal menu opening a page outside it gets ``merchant/menu_locked.html`` (403); Beranda
    sends them to their first menu when Beranda is not one of theirs."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        user = getattr(request, "user", None)
        if path.startswith("/books/") and user is not None and user.is_authenticated and not user.is_superuser:
            from apps.shops.trial import _store_of
            store = _store_of(request)
            keys = allowed(user, store) if store is not None else None
            if keys is not None:
                try:
                    match = resolve(path)
                except Resolver404:
                    return self.get_response(request)
                if not page_open(keys, path, match.url_name):
                    if match.url_name == HOME:
                        target = first_page(store, keys)
                        if target is None:
                            raise Http404
                        from django.shortcuts import redirect
                        return redirect(target)
                    from django.shortcuts import render
                    return render(request, "merchant/menu_locked.html", {"store": store,
                        "home": first_page(store, keys) if HOME not in keys else "/books/"}, status=403)
        return self.get_response(request)
