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
        if key.expired:
            raise exceptions.AuthenticationFailed("Kunci API ini sudah kedaluwarsa. Buat kunci baru di Pengaturan › API.")
        return ApiClient(key), key

    def authenticate_header(self, request):
        return "Bearer"


class Locked(exceptions.APIException):
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    default_detail = "Masa uji coba atau langganan perusahaan ini sudah berakhir."
    default_code = "locked"


class HasCompanyKey(BasePermission):
    """A live key of an active, unlocked company whose API the platform partner switched on, called from an
    address the key allows, for a data group the key was given (the view's ``scope``; none for the company
    endpoints). Views that read the books (``needs_full_books``) also need a package with Akuntansi lengkap."""
    message = "Perlu kunci API."

    def has_permission(self, request, view):
        client = request.user
        if not isinstance(client, ApiClient):
            return False
        store, key = client.store, client.key
        from apps.shops import rls
        rls.narrow(store)
        if not store.is_active:
            raise exceptions.PermissionDenied("Perusahaan ini dinonaktifkan oleh pengelola platform.")
        if not keys.access_enabled(store):
            raise exceptions.PermissionDenied("Akses API perusahaan ini belum diaktifkan atau sedang dimatikan "
                "oleh pengelola platform.")
        from config.ratelimit import client_ip
        address = client_ip(request)
        if not keys.ip_allowed(key, address):
            raise exceptions.PermissionDenied(f"Kunci ini tidak boleh dipakai dari alamat {address or 'ini'}.")
        scope = getattr(view, "scope", "")
        if scope and scope not in (key.scopes or []):
            raise exceptions.PermissionDenied(f"Kunci ini tidak diberi akses ke data {keys.SCOPE_SHORT[scope]}. "
                "Ubah kunci di Pengaturan › API.")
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
