"""DRF authentication, permission and throttle for API keys."""
from rest_framework import exceptions, status
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import BasePermission
from rest_framework.throttling import SimpleRateThrottle

from . import keys


class ApiClient:
    """Who calls: an integration of one company, not a person. Not "authenticated" in Django's sense, so the
    session middlewares (seller cookie, plan and trial pages) leave it alone; HasCompanyKey decides access."""
    is_authenticated = False
    is_anonymous = True
    is_superuser = False
    is_staff = False

    def __init__(self, key):
        self.key, self.store = key, key.store
        self.pk = self.id = None

    def __str__(self):
        return f"API {self.key.name}"


class ApiKeyAuthentication(BaseAuthentication):
    """``Authorization: Bearer pdk_…`` (or ``X-Api-Key: pdk_…``)."""
    def authenticate(self, request):
        header = request.headers.get("Authorization", "")
        raw = header[7:].strip() if header.lower().startswith("bearer ") else request.headers.get("X-Api-Key", "")
        if not raw:
            return None
        key = keys.authenticate(raw.strip())
        if key is None:
            raise exceptions.AuthenticationFailed("Kunci API tidak dikenal atau sudah dicabut.")
        return ApiClient(key), key

    def authenticate_header(self, request):
        return "Bearer"


class Locked(exceptions.APIException):
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    default_detail = "Masa uji coba atau langganan perusahaan ini sudah berakhir."
    default_code = "locked"


class HasCompanyKey(BasePermission):
    """A live key of an active, unlocked company. Views that read the books (``needs_full_books``) also need a
    package with Akuntansi lengkap."""
    message = "Perlu kunci API."

    def has_permission(self, request, view):
        client = request.user
        if not isinstance(client, ApiClient):
            return False
        store = client.store
        if not store.is_active:
            raise exceptions.PermissionDenied("Perusahaan ini dinonaktifkan oleh pengelola platform.")
        from apps.shops.trial import is_expired
        if is_expired(store):
            raise Locked()
        if getattr(view, "needs_full_books", False):
            from apps.billing.modules import full_books
            if not full_books(store):
                raise exceptions.PermissionDenied("Paket perusahaan ini tidak memuat Akuntansi lengkap.")
        return True


class KeyRateThrottle(SimpleRateThrottle):
    scope = "api_key"

    def get_cache_key(self, request, view):
        client = request.user
        ident = client.key.pk if isinstance(client, ApiClient) else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}
