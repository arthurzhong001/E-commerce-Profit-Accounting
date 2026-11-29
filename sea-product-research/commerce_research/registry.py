"""Explicit plugin registry for marketplace platforms and page adapters."""
from .platforms.shopee import ShopeeItemAdapter, ShopeePdpAdapter, ShopeePlatform
from .platforms.tiktok import TikTokPdpAdapter, TikTokPlatform
from .platforms.tiktok_seo import TikTokSeoPdpAdapter


class Registry:
    def __init__(self):
        self.platforms = {"shopee": ShopeePlatform, "tiktok": TikTokPlatform}
        self.adapters = {
            "shopee-item-v1": ShopeeItemAdapter,
            "shopee-pdp-v1": ShopeePdpAdapter,
            "tiktok-pdp-v1": TikTokPdpAdapter,
            "tiktok-seo-pdp-v2": TikTokSeoPdpAdapter,
        }

    def register(self, kind, name, factory):
        if kind not in ("platforms", "adapters"):
            raise ValueError("Unknown plugin kind")
        table = getattr(self, kind)
        if name in table:
            raise ValueError("Plugin already registered: " + name)
        table[name] = factory
