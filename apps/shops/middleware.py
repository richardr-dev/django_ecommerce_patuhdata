from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render

from .availability import (
    ALWAYS_OPEN,
    ORDERING,
    PREVIEW_SESSION_KEY,
    SHOPPING,
    is_previewing,
    read_preview_token,
    store_state,
)
from .models import Store
from .tenancy import (
    custom_domain_allowed,
    opens_on_login,
    platform_host,
    platform_url,
    store_url,
    subdomain_slug,
)


class StoreResolverMiddleware:
    """Resolve the tenant for this request.

    Platform mode (PLATFORM_DOMAIN set): the apex/www host is the platform itself (no store,
    except mobile clients naming one with X-Store-Slug), <slug>.PLATFORM_DOMAIN is that store,
    and any other host must be a store's custom domain. Hosts never fall back to another
    store, so one seller's storefront cannot be shown under another's address.

    Single-host mode: custom domain, then X-Store-Slug or ?store=slug (remembered in the
    session), then the first store on localhost."""
    def __init__(self, get_response): self.get_response = get_response

    def __call__(self, request):
        from . import currency
        currency.reset()  # a worker thread must not carry the previous request's currency
        asked = request.META.get("QUERY_STRING", "")
        if "%00" in asked or "\x00" in asked:       # pasted from a file; PostgreSQL refuses it as an error page
            request.META["QUERY_STRING"] = asked.replace("%00", "").replace("\x00", "")
            request.__dict__.pop("GET", None)
        host = request.get_host().split(":")[0].lower()
        request.is_platform = platform_host(host)
        if settings.PLATFORM_DOMAIN:
            if host == f"www.{settings.PLATFORM_DOMAIN}":
                # One canonical address for the platform (search engines, shared links).
                return redirect(platform_url(request.get_full_path()), permanent=True)
            request.store = self._platform_store(request, host)
            store = request.store
            if store:
                currency.activate(store.currency)
            if not store and not request.is_platform:
                # Custom domains need ALLOWED_HOSTS=*, so this is the host check: an unknown
                # Host header must never reach views that build absolute links from it.
                return render(request, "platform/store_not_found.html", status=404)
            back_office = request.path.startswith("/books/") or request.path.rstrip("/") == "/dashboard"
            if (store and back_office and not request.is_platform
                    and request.method in {"GET", "HEAD"}):
                # The back office lives on the platform host, where the merchant session is;
                # opening it from a store address lands on that store's dashboard.
                query = request.GET.copy()
                query["store"] = store.id
                path = request.path if request.path.startswith("/books/") else "/books/"
                return redirect(platform_url(f"{path}?{query.urlencode()}"))
            if (store and store.domain == host and request.method in {"GET", "HEAD"}
                    and not custom_domain_allowed(store)):
                # The plan lapsed: keep visitors on the store via its platform subdomain.
                return redirect(store_url(store, request.get_full_path(), use_domain=False))
            return self.get_response(request)
        request.store = self._single_host_store(request, host)
        return self.get_response(request)

    @staticmethod
    def _platform_store(request, host):
        active = Store.objects.filter(is_active=True).select_related("subscription__plan")
        if request.is_platform:
            slug = request.headers.get("X-Store-Slug")
            return active.filter(slug=slug).first() if slug else None
        slug = subdomain_slug(host)
        if slug:
            return active.filter(slug=slug).first()
        return active.filter(domain=host).first()

    @staticmethod
    def _single_host_store(request, host):
        slug = request.headers.get("X-Store-Slug") or request.GET.get("store") or request.session.get("store_slug")
        store = Store.objects.filter(domain=host, is_active=True).first()
        if not store and slug:
            store = Store.objects.filter(slug=slug, is_active=True).first()
        if not store and not slug and host in {"localhost", "127.0.0.1", "testserver"}:
            store = Store.objects.filter(is_active=True).first()
        if store: request.session["store_slug"] = store.slug
        return store


class StorefrontGateMiddleware:
    """Shoppers only see a store that is ready, and a store whose subscription lapsed says it is
    temporarily closed instead of taking orders (see apps/shops/availability.py)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        store = getattr(request, "store", None)
        request.store_state, request.store_preview = "open", False
        if not settings.STOREFRONT_ENABLED:
            gone = self._without_storefront(request, store)
            if gone is not None:
                return gone
        if (not settings.STOREFRONT_GATE or store is None or getattr(request, "is_platform", False)
                or request.path.startswith(ALWAYS_OPEN) or opens_on_login(request)):
            return self.get_response(request)
        token = request.GET.get("preview")
        if token and read_preview_token(token) == store.id:
            previews = request.session.get(PREVIEW_SESSION_KEY, [])
            request.session[PREVIEW_SESSION_KEY] = [*previews, store.id][-10:]
            query = request.GET.copy()
            query.pop("preview")
            return redirect(f"{request.path}?{query.urlencode()}" if query else request.path)
        request.store_state = store_state(store)
        if request.store_state == "open":
            return self.get_response(request)
        request.store_preview = is_previewing(request, store)
        if request.store_preview:
            return self.get_response(request)
        if request.store_state == "setup":
            response = render(request, "storefront/coming_soon.html", {"store": store}, status=503)
            response["Retry-After"] = "86400"
            return response
        if request.path.startswith(ORDERING):
            messages.info(request, f"{store.name} sedang tutup sementara dan belum menerima "
                "pesanan baru.")
            return redirect("/")
        return self.get_response(request)

    @staticmethod
    def _without_storefront(request, store):
        """No public online shop (STOREFRONT_ENABLED=0): the home page is the sign-in, the shopper's
        sign-in is the back-office one, and every shopping page says the shop is not here."""
        path = request.path
        own_address = bool(store) and not getattr(request, "is_platform", False) and bool(settings.PLATFORM_DOMAIN)
        if path == "/" and not own_address:
            return redirect("/books/" if request.user.is_authenticated else "/login/")
        if path == "/account/login/":
            return redirect("/login/")
        if path == "/" or path.startswith(SHOPPING):
            return render(request, "storefront/unavailable.html", {"store": store}, status=410)
        return None


class SellerShortcutMiddleware:
    """Remember, in a signed cookie shared with store subdomains, which stores the signed-in
    seller manages, so their own storefront can show a "Kelola toko" link. The cookie only
    lists store ids: it signs no one in, and the back office still asks for the session."""
    def __init__(self, get_response): self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if settings.PLATFORM_DOMAIN and not getattr(request, "is_platform", False):
            return response  # set and cleared only where the seller signs in and out
        from django.core import signing

        from .auth import (
            SELLER_COOKIE,
            SELLER_COOKIE_AGE,
            SELLER_COOKIE_SALT,
            read_seller_cookie,
            seller_store_ids,
        )
        domain = f".{settings.PLATFORM_DOMAIN}" if settings.PLATFORM_DOMAIN else None
        user = getattr(request, "user", None)
        has_cookie = SELLER_COOKIE in request.COOKIES
        if user is not None and user.is_authenticated:
            if not request.path.startswith("/books/") and has_cookie:
                return response
            ids = seller_store_ids(user)
            if ids and set(ids) != read_seller_cookie(request):
                response.set_cookie(SELLER_COOKIE, signing.dumps(ids, salt=SELLER_COOKIE_SALT),
                    max_age=SELLER_COOKIE_AGE, domain=domain, secure=not settings.DEBUG,
                    httponly=True, samesite="Lax")
            elif not ids and has_cookie:
                response.delete_cookie(SELLER_COOKIE, domain=domain)
        elif has_cookie:
            response.delete_cookie(SELLER_COOKIE, domain=domain)
        return response


PRIVATE_PREFIXES = ("/books/", "/account/", "/platform-admin/", "/cart/", "/checkout/",
    "/dashboard", "/kasir/")  # the outlet's POS app (apps/pos): sign-in and sale data, never cached


class PrivatePagesMiddleware:
    """Back office, account, cart and checkout pages carry personal data: the browser must
    not keep them, so after Keluar the Back button cannot show them again."""
    def __init__(self, get_response): self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith(PRIVATE_PREFIXES) and not response.has_header("Cache-Control"):
            from django.utils.cache import add_never_cache_headers
            add_never_cache_headers(response)
        return response


class ContentPolicyMiddleware:
    """Private pages run only our own scripts and send data only to ourselves (2026-12-31). Text that slipped into a
    page, or a hacked outside library, can then not load a script or post the books elsewhere. The pages use inline
    scripts and Tailwind compiles in the browser, so those two stay allowed. The online shop has its own ad pixels
    and is not covered."""
    PREFIXES = PRIVATE_PREFIXES + ("/login/", "/platform/")
    POLICY = ("script-src 'self' 'unsafe-inline' 'unsafe-eval'{more}; connect-src 'self' https://nominatim.openstreetmap.org; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'")

    def __init__(self, get_response): self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Only pages: a PDF opened in the browser needs its own viewer.
        if request.path.startswith(self.PREFIXES) and response.get("Content-Type", "").startswith("text/html") \
                and not response.has_header("Content-Security-Policy"):
            docs = request.path.startswith("/books/api/")          # the API manual draws itself with Swagger's files
            response["Content-Security-Policy"] = self.POLICY.format(more=" https://cdn.jsdelivr.net" if docs else "")
        return response


class CampaignAttributionMiddleware:
    """A store page opened from a seller's campaign link (?lk=<code>) remembers the campaign,
    so the order that follows is counted for it."""
    def __init__(self, get_response): self.get_response = get_response

    def __call__(self, request):
        if request.GET.get("lk") and getattr(request, "store", None):
            from .shortlinks import remember_campaign
            remember_campaign(request)
        return self.get_response(request)
