"""Which marketplace API connector a shop uses: Shopee (``shopee_api``) or TikTok Shop, which also serves
Tokopedia (``tiktok_api``). Each module offers ``configured``, ``disconnect``, ``match_items`` and an adapter;
connecting differs (Shopee signs a redirect, TikTok returns to the app's fixed redirect with our ``state``)."""
from dataclasses import dataclass

CONNECTED_PLATFORMS = {"shopee": "shopee", "tiktok_shop": "tiktok", "tokopedia": "tiktok"}


@dataclass(frozen=True)
class Connector:
    key: str          # "shopee" or "tiktok"
    label: str        # what the buttons say: "Shopee", "TikTok Shop"
    module: object

    @property
    def ready(self):
        return self.module.configured()


def for_platform(platform):
    key = CONNECTED_PLATFORMS.get(platform)
    if key == "shopee":
        from . import shopee_api
        return Connector("shopee", "Shopee", shopee_api)
    if key == "tiktok":
        from . import tiktok_api
        return Connector("tiktok", "TikTok Shop", tiktok_api)
    return None


def for_channel(channel):
    return for_platform(channel.platform)
