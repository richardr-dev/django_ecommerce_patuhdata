"""Make, change, revoke and check API keys. A key reads one company's data and never writes.

Who may use the API is decided in three places: the platform partner switches it on per company (``set_access``),
a company admin makes keys (permission ``api.manage``), and each key carries what it may read (``scopes``), until
when (``expires_at``) and from where (``allowed_ips``)."""
import hashlib
import ipaddress
import secrets
from datetime import timedelta

from django.utils import timezone

from apps.shops import audit
from apps.shops.dates import local_day

from .models import ApiAccess, ApiKey

PREFIX = "pdk_"
MAX_ACTIVE = 10
MAX_IPS = 20
TOUCH_EVERY = 60   # seconds between last_used_at writes, so a busy integration does not write on every call

# Data groups a key may be given. "Perusahaan" (the company's own name and the endpoint list) needs none.
SCOPES = {
    "katalog": "Produk & stok (gudang, kategori, produk, stok)",
    "penjualan": "Penjualan (pelanggan, invoice, nota kredit)",
    "pembelian": "Pembelian (supplier, tagihan)",
    "akuntansi": "Akuntansi & laporan (jurnal, bagan akun, laba rugi, neraca)",
    "dokumen": "Baca dokumen otomatis (OCR tagihan/nota; memakai kredit)",
}
SCOPE_SHORT = {"katalog": "Produk & stok", "penjualan": "Penjualan", "pembelian": "Pembelian",
    "akuntansi": "Akuntansi", "dokumen": "Baca dokumen"}
LIFETIMES = [("30", "30 hari"), ("90", "90 hari"), ("180", "180 hari"), ("365", "1 tahun"), ("", "Tanpa batas")]
DEFAULT_LIFETIME = "365"


class ApiKeyError(Exception):
    pass


def _hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


# --- company switch (platform partner) -------------------------------------------------------------------------

def access_enabled(store):
    return ApiAccess.objects.filter(store=store, enabled=True).exists()


def set_access(store, enabled, actor=None, note=""):
    """Switch the API on or off for a company. Off refuses every key at once; nothing is deleted."""
    access, _ = ApiAccess.objects.get_or_create(store=store)
    if access.enabled == bool(enabled) and not note:
        return access
    access.enabled, access.changed_by, access.note = bool(enabled), actor, (note or "")[:200]
    access.save()
    action = "api_access.enabled" if enabled else "api_access.disabled"
    audit.log(store, actor, action, store, note=access.note)
    from apps.shops import platform_log
    platform_log.log(actor, action, "Store", store.name,
        {"API": ["mati" if enabled else "aktif", "aktif" if enabled else "mati"]}, store=store)
    return access


# --- parsing what a person typed --------------------------------------------------------------------------------

def clean_scopes(values):
    chosen = [value for value in SCOPES if value in set(values or [])]
    if not chosen:
        raise ApiKeyError("Pilih paling sedikit satu jenis data yang boleh dibaca kunci ini.")
    return chosen


def clean_ips(text):
    """One address or network (CIDR) per line, comma or space; returns the normalised text."""
    parts = [part for part in (text or "").replace(",", " ").split() if part]
    if len(parts) > MAX_IPS:
        raise ApiKeyError(f"Maksimal {MAX_IPS} alamat IP per kunci.")
    clean = []
    for part in parts:
        try:
            clean.append(str(ipaddress.ip_network(part, strict=False)))
        except ValueError:
            raise ApiKeyError(f"“{part}” bukan alamat IP atau jaringan yang benar (contoh 203.0.113.10 atau "
                "203.0.113.0/24).") from None
    return "\n".join(dict.fromkeys(clean))


def expiry_for(days, now=None):
    days = (days or "").strip()
    if not days:
        return None
    if days not in {value for value, _ in LIFETIMES if value}:
        raise ApiKeyError("Pilih masa berlaku kunci.")
    return (now or timezone.now()) + timedelta(days=int(days))


def ip_allowed(key, address):
    networks = key.ip_list
    if not networks:
        return True
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(net, strict=False) for net in networks)


# --- keys -------------------------------------------------------------------------------------------------------

def create_key(store, name, actor=None, *, scopes=None, days=DEFAULT_LIFETIME, allowed_ips=""):
    """Return ``(key, raw)``; ``raw`` is shown once and never stored. ``scopes=None`` gives every data group
    (for callers that predate the groups, such as tests)."""
    name = (name or "").strip()[:80]
    if not name:
        raise ApiKeyError("Beri nama kunci, mis. nama sistem yang memakainya.")
    if not access_enabled(store):
        raise ApiKeyError("Akses API untuk perusahaan ini belum diaktifkan oleh pengelola platform.")
    scopes = list(SCOPES) if scopes is None else clean_scopes(scopes)
    allowed = clean_ips(allowed_ips)
    expires = expiry_for(days)
    live = [k for k in ApiKey.objects.filter(store=store, revoked_at__isnull=True) if not k.expired]
    if len(live) >= MAX_ACTIVE:
        raise ApiKeyError(f"Maksimal {MAX_ACTIVE} kunci aktif. Cabut yang tidak dipakai dulu.")
    raw = PREFIX + secrets.token_urlsafe(32)
    key = ApiKey.objects.create(store=store, name=name, prefix=raw[:12], key_hash=_hash(raw), created_by=actor,
        scopes=scopes, expires_at=expires, allowed_ips=allowed)
    audit.log(store, actor, "api_key.created", key, name=name, prefix=key.prefix, scopes=scopes,
        expires=expires.date().isoformat() if expires else "", ips=allowed.split())
    return key, raw


def update_key(key, actor=None, *, name, scopes, allowed_ips, days=None):
    """Change a live key's name, data groups and addresses; ``days`` (when given) restarts its validity from
    today ("" = no end date). The secret itself never changes: to replace it, revoke and make a new key."""
    if key.revoked_at is not None:
        raise ApiKeyError("Kunci yang sudah dicabut tidak bisa diubah.")
    name = (name or "").strip()[:80]
    if not name:
        raise ApiKeyError("Beri nama kunci.")
    before = {"nama": key.name, "data": key.scopes, "ip": key.ip_list,
        "berlaku": local_day(key.expires_at).isoformat() if key.expires_at else ""}
    key.name, key.scopes, key.allowed_ips = name, clean_scopes(scopes), clean_ips(allowed_ips)
    if days is not None:
        key.expires_at = expiry_for(days)
    key.save(update_fields=["name", "scopes", "allowed_ips", "expires_at"])
    after = {"nama": key.name, "data": key.scopes, "ip": key.ip_list,
        "berlaku": local_day(key.expires_at).isoformat() if key.expires_at else ""}
    audit.log(key.store, actor, "api_key.updated", key, prefix=key.prefix,
        changes={field: [before[field], after[field]] for field in after if before[field] != after[field]})
    return key


def revoke(key, actor=None):
    if key.revoked_at is None:
        key.revoked_at, key.revoked_by = timezone.now(), actor
        key.save(update_fields=["revoked_at", "revoked_by"])
        audit.log(key.store, actor, "api_key.revoked", key, name=key.name, prefix=key.prefix)
    return key


def authenticate(raw):
    """The unrevoked key for ``raw`` (expired ones too: the caller says why it is refused), or None."""
    if not raw or not raw.startswith(PREFIX):
        return None
    key = ApiKey.objects.select_related("store").filter(key_hash=_hash(raw), revoked_at__isnull=True).first()
    if key is None:
        return None
    now = timezone.now()
    if not key.expired and (key.last_used_at is None or (now - key.last_used_at).total_seconds() > TOUCH_EVERY):
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)
        key.last_used_at = now
    return key


def state(key, now=None):
    """(code, label) for the keys table."""
    now = now or timezone.now()
    if key.revoked_at:
        return "revoked", f"Dicabut {timezone.localtime(key.revoked_at):%d/%m/%Y}"
    if key.expired:
        return "expired", "Kedaluwarsa"
    if key.expires_at and key.expires_at - now <= timedelta(days=14):
        days = max((key.expires_at - now).days, 0)
        return "soon", f"Berakhir {'hari ini' if days == 0 else f'dalam {days} hari'}"
    return "active", "Aktif"
