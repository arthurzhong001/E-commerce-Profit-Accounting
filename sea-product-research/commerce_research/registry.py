"""Explicit plugin registry; platform-specific behavior is injected into the core."""
from .platforms.shopee import ShopeePlatform, ShopeeItemAdapter, ShopeePdpAdapter
from .platforms.tiktok import TikTokPlatform, TikTokPdpAdapter
from .platforms.tiktok_seo import TikTokSeoPdpAdapter
from .sources import ReplaySource, BrowserSource
from .cdp_source import PassiveCDPSource
from .selectors import AttributeSelector


class SuppliedTargets:
    def discover(self, job):
        return list(job.targets)


class BrowserLinks:
    def __init__(self, registry):
        self.registry = registry
        self.records = []

    def discover(self, job):
        from urllib.parse import quote
        from pathlib import Path
        from datetime import datetime, timezone
        import hashlib
        import json
        import uuid
        import time
        from dataclasses import replace
        from .io import atomic_text
        from .checkpoint import page_metadata
        from .recovery import CaptureFailure
        if job.source["plugin"] not in ("playwright", "passive-cdp"):
            raise ValueError("browser-links discovery requires playwright or passive-cdp")
        urls = list(job.category.get("listing_urls", []))
        template = job.category.get("search_path_template", "/search?keyword={keyword}")
        start = job.category.get("discovery_page_start", 0)
        urls += [job.market.origin.rstrip("/") + template.format(keyword=quote(k, safe=""), page=page)
                 for k in job.category.get("keywords", [])
                 for page in range(start, start + job.category.get("discovery_pages", 1))]
        if not urls:
            raise ValueError("Supply category.listing_urls or keywords")
        targets = []
        next_page_at = 0
        source_job = job
        selector = getattr(self.registry.platforms[job.platform](), "search_result_selector", None)
        if job.category.get("keywords") and not job.category.get("listing_urls") and selector:
            source_job = replace(job, source={"listing_container_selector": selector, **job.source})
        with self.registry.sources[job.source["plugin"]](source_job) as source:
            for url in dict.fromkeys(urls):
                while time.monotonic() < next_page_at:
                    time.sleep(min(0.1, next_page_at - time.monotonic()))
                next_page_at = time.monotonic() + job.min_interval_seconds
                try:
                    found = source.listing_links(url)
                    targets.extend(found)
                    page = source.last_listing_page
                    directory = job.config_dir / "out" / ("discovery-" + uuid.uuid4().hex[:12])
                    directory.mkdir(parents=True)
                    with atomic_text(directory / "page.html") as handle:
                        handle.write(page.html)
                    page.html_sha256 = hashlib.sha256(page.html.encode("utf-8")).hexdigest()
                    page.evidence_id = hashlib.sha256((page.html_sha256 + ":").encode()).hexdigest()
                    page.evidence_path = "page.html"
                    with atomic_text(directory / "capture.json") as handle:
                        json.dump(page_metadata(page), handle, ensure_ascii=False, indent=2)
                    self.records.extend({"target": target, "listing_url": url, "position_on_page": index,
                                         "collection_scope": source.options.get("listing_container_selector", "all_rendered_product_links"),
                                         "captured_at": page.captured_at, "evidence_id": page.evidence_id,
                                         "evidence_path": str((directory / "page.html").resolve())}
                                        for index, target in enumerate(found, 1))
                    if len(set(targets)) >= job.category.get("discovery_limit", 50):
                        break
                except CaptureFailure as failure:
                    page = failure.page or source._snapshot(url, url, None, "discovery", screenshot=True)
                    directory = job.config_dir / "out" / ("discovery-" + uuid.uuid4().hex[:12])
                    directory.mkdir(parents=True)
                    with atomic_text(directory / "page.html") as handle:
                        handle.write(page.html)
                    page.evidence_path = "page.html"
                    page.evidence_id = hashlib.sha256(page.html.encode()).hexdigest()
                    if page.screenshot:
                        (directory / "page.png").write_bytes(page.screenshot)
                        page.screenshot_path = "page.png"
                    with atomic_text(directory / "failure.json") as handle:
                        json.dump({"kind": failure.kind, "evidence": page_metadata(page)}, handle, ensure_ascii=False)
                    raise ValueError("Discovery paused/failed: " + failure.kind + "; evidence: " + str(directory)) from failure
        return list(dict.fromkeys(targets))[:job.category.get("discovery_limit", 50)]


class Registry:
    def __init__(self):
        self.platforms = {"shopee": ShopeePlatform, "tiktok": TikTokPlatform}
        self.adapters = {"shopee-item-v1": ShopeeItemAdapter, "shopee-pdp-v1": ShopeePdpAdapter,
                         "tiktok-pdp-v1": TikTokPdpAdapter, "tiktok-seo-pdp-v2": TikTokSeoPdpAdapter}
        self.selectors = {"attributes": AttributeSelector}
        self.sources = {
            "replay": lambda job: ReplaySource(job, self.platforms[job.platform]()),
            "playwright": lambda job: BrowserSource(job, self.platforms[job.platform](), self.adapters[job.adapter](job)),
            "passive-cdp": lambda job: PassiveCDPSource(job, self.platforms[job.platform](), self.adapters[job.adapter](job)),
        }
        self.discoverers = {"targets": SuppliedTargets, "browser-links": lambda: BrowserLinks(self)}

    def register(self, kind, name, factory):
        if kind not in ("platforms", "adapters", "selectors", "sources", "discoverers"):
            raise ValueError("Unknown plugin kind")
        table = getattr(self, kind)
        if name in table:
            raise ValueError("Plugin already registered: " + name)
        table[name] = factory

    def validate(self, job):
        for table, key in ((self.platforms, job.platform), (self.adapters, job.adapter),
                           (self.selectors, job.selector), (self.sources, job.source["plugin"]),
                           (self.discoverers, job.discovery)):
            if key not in table:
                raise ValueError("Unknown plugin: " + str(key))
        self.platforms[job.platform]().validate_market(job.market)
