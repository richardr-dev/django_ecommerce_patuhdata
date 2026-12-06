"""API keys: one company's integration (ERP, Power BI, its own website) reading its books over /books/api/v1/.

Three gates, all checked on every call: the platform partner has switched API access on for the company
(``ApiAccess``), the key is live (not revoked, not expired, called from an allowed address), and the key was given
the data group the endpoint belongs to (``ApiKey.scopes``)."""
from django.conf import settings
from django.db import models


class ApiKey(models.Model):
    """A read-only key. Only its SHA-256 is stored; the key itself is shown once, when it is made."""
    store = models.ForeignKey("shops.Store", on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=80)
    prefix = models.CharField(max_length=16, db_index=True)        # the first characters, to recognise a key
    key_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    scopes = models.JSONField(default=list, blank=True)            # data groups, keys of keys.SCOPES
    expires_at = models.DateTimeField(null=True, blank=True)       # empty: no end date
    allowed_ips = models.TextField(blank=True)                     # addresses or networks, one per line; empty: any

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @property
    def expired(self):
        from django.utils import timezone
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def active(self):
        return self.revoked_at is None and not self.expired

    @property
    def ip_list(self):
        return [line for line in self.allowed_ips.split() if line]


class ApiAccess(models.Model):
    """Whether the platform partner lets this company use the API at all. No row = off."""
    store = models.OneToOneField("shops.Store", on_delete=models.CASCADE, related_name="api_access")
    enabled = models.BooleanField(default=False)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    changed_at = models.DateTimeField(auto_now=True)
    note = models.CharField(max_length=200, blank=True)

    def __str__(self):
        return f"API {self.store} {'aktif' if self.enabled else 'mati'}"
