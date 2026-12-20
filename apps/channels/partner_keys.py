"""The marketplace partner apps' keys: one app per platform serves every company.

The platform partner types them on /platform/integrasi/ (stored on ``PlatformSettings``, secrets
encrypted). A platform with nothing typed there falls back to the server settings (``SHOPEE_PARTNER_ID``,
``SHOPEE_PARTNER_KEY``, ``SHOPEE_API_HOST``), so an existing .env keeps working. ID and key always come
from the same place, never one from each.
"""
from dataclasses import dataclass

from django.conf import settings

SHOPEE_SANDBOX = "https://partner.test-stable.shopeemobile.com"
SHOPEE_LIVE = "https://partner.shopeemobile.com"


@dataclass(frozen=True)
class ShopeeKeys:
    partner_id: str
    partner_key: str
    host: str
    source: str  # "dashboard", "server" or ""

    @property
    def ready(self):
        return bool(self.partner_id and self.partner_key)

    @property
    def live(self):
        return self.host.rstrip("/") == SHOPEE_LIVE


@dataclass(frozen=True)
class TikTokKeys:
    app_key: str
    app_secret: str
    service_id: str
    source: str

    @property
    def ready(self):
        return bool(self.app_key and self.app_secret)


def _conf():
    from apps.shops.models import PlatformSettings
    return PlatformSettings.objects.filter(pk=1).first()


def shopee():
    conf = _conf()
    if conf and conf.shopee_partner_id and conf.encrypted_shopee_partner_key:
        key = conf.shopee_partner_key
        if key:  # empty when the encryption key changed: fall back rather than sign with nothing
            return ShopeeKeys(conf.shopee_partner_id, key, SHOPEE_LIVE if conf.shopee_live else SHOPEE_SANDBOX,
                "dashboard")
    partner_id, key = settings.SHOPEE_PARTNER_ID, settings.SHOPEE_PARTNER_KEY
    host = (settings.SHOPEE_API_HOST or SHOPEE_SANDBOX).rstrip("/")
    return ShopeeKeys(str(partner_id or ""), key or "", host, "server" if partner_id and key else "")


def tiktok():
    conf = _conf()
    if conf and conf.tiktok_app_key and conf.encrypted_tiktok_app_secret and conf.tiktok_app_secret:
        return TikTokKeys(conf.tiktok_app_key, conf.tiktok_app_secret, conf.tiktok_service_id, "dashboard")
    key = getattr(settings, "TIKTOK_APP_KEY", "")
    secret = getattr(settings, "TIKTOK_APP_SECRET", "")
    return TikTokKeys(key, secret, getattr(settings, "TIKTOK_SERVICE_ID", ""), "server" if key and secret else "")


BRICK_SANDBOX = "https://sandbox.onebrick.io"
BRICK_LIVE = "https://api.onebrick.io"


@dataclass(frozen=True)
class BrickKeys:
    client_id: str
    client_secret: str
    host: str
    source: str

    @property
    def ready(self):
        return bool(self.client_id and self.client_secret)

    @property
    def live(self):
        return self.host.rstrip("/") == BRICK_LIVE

    @property
    def widget(self):
        return "https://cdn.onebrick.io/widget/v1/" if self.live else "https://cdn.onebrick.io/sandbox-widget/v1/"


def brick():
    """Brick (bank data) keys: the dashboard's, else ``BRICK_CLIENT_ID`` / ``BRICK_CLIENT_SECRET`` / ``BRICK_LIVE``."""
    conf = _conf()
    if conf and conf.brick_client_id and conf.encrypted_brick_client_secret and conf.brick_client_secret:
        return BrickKeys(conf.brick_client_id, conf.brick_client_secret, BRICK_LIVE if conf.brick_live
            else BRICK_SANDBOX, "dashboard")
    client_id = getattr(settings, "BRICK_CLIENT_ID", "")
    secret = getattr(settings, "BRICK_CLIENT_SECRET", "")
    live = bool(getattr(settings, "BRICK_LIVE", False))
    return BrickKeys(client_id, secret, BRICK_LIVE if live else BRICK_SANDBOX,
        "server" if client_id and secret else "")


TEXTRACT_REGION = "ap-southeast-1"  # Textract is not offered in Jakarta (ap-southeast-3)


@dataclass(frozen=True)
class TextractKeys:
    region: str
    access_key: str
    secret: str
    source: str  # "dashboard" (keys typed on the Konsol) or "server" (instance role / environment)


def textract():
    """AWS Textract: keys typed on Konsol partner › Integrasi, else the server's own AWS credentials."""
    conf = _conf()
    region = (conf.textract_region if conf and conf.textract_region else "") or \
        getattr(settings, "TEXTRACT_REGION", "") or TEXTRACT_REGION
    if conf and conf.textract_access_key and conf.encrypted_textract_secret and conf.textract_secret:
        return TextractKeys(region, conf.textract_access_key, conf.textract_secret, "dashboard")
    return TextractKeys(region, "", "", "server")
