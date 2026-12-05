"""Make, revoke and check API keys. A key reads one company's data and never writes."""
import hashlib
import secrets

from django.utils import timezone

from apps.shops import audit

from .models import ApiKey

PREFIX = "pdk_"
MAX_ACTIVE = 10
TOUCH_EVERY = 60   # seconds between last_used_at writes, so a busy integration does not write on every call


class ApiKeyError(Exception):
    pass


def _hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def create_key(store, name, actor=None):
    """Return ``(key, raw)``; ``raw`` is shown once and never stored."""
    name = (name or "").strip()[:80]
    if not name:
        raise ApiKeyError("Beri nama kunci, mis. nama sistem yang memakainya.")
    if ApiKey.objects.filter(store=store, revoked_at__isnull=True).count() >= MAX_ACTIVE:
        raise ApiKeyError(f"Maksimal {MAX_ACTIVE} kunci aktif. Cabut yang tidak dipakai dulu.")
    raw = PREFIX + secrets.token_urlsafe(32)
    key = ApiKey.objects.create(store=store, name=name, prefix=raw[:12], key_hash=_hash(raw), created_by=actor)
    audit.log(store, actor, "api_key.created", key, name=name, prefix=key.prefix)
    return key, raw


def revoke(key, actor=None):
    if key.revoked_at is None:
        key.revoked_at, key.revoked_by = timezone.now(), actor
        key.save(update_fields=["revoked_at", "revoked_by"])
        audit.log(key.store, actor, "api_key.revoked", key, name=key.name, prefix=key.prefix)
    return key


def authenticate(raw):
    """The live key for ``raw``, or None."""
    if not raw or not raw.startswith(PREFIX):
        return None
    key = ApiKey.objects.select_related("store").filter(key_hash=_hash(raw), revoked_at__isnull=True).first()
    if key is None:
        return None
    now = timezone.now()
    if key.last_used_at is None or (now - key.last_used_at).total_seconds() > TOUCH_EVERY:
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)
        key.last_used_at = now
    return key
