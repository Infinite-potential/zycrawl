"""Targeted mode: download one kind of page (e.g. --only products) as cheaply as possible.

A target kind is two regexes over the URL path:
- target: the pages to save (product detail pages);
- hub:    pages worth fetching only because they link to targets (listings, categories).

How the crawl stays cheap:
1. Sitemaps first. They list target URLs for the price of one request per sitemap file.
2. Sitemap pruning. In a sitemap index, children that share a name pattern
   (sitemap-1.xml, sitemap-2.xml ...) are sampled: after `SITEMAP_PROBE` children of a
   pattern yield zero targets, the rest of that pattern is skipped. A child whose name
   mentions the target kind is never skipped.
3. Free links. Target pages are fetched anyway, so links from them (related products)
   cost nothing extra.
4. Hub pruning. Hubs are fetched only to find targets the sitemap missed. After
   `HUB_PATIENCE` pages of one hub template add no new targets, the template stops.
5. Everything else (variants, reviews, login, cart, ...) is never requested. Target
   URLs must have no query string, so ?variant= duplicates are skipped.
"""
from __future__ import annotations

import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .urlnorm import query_keys

SITEMAP_PROBE = 2
HUB_PATIENCE = 2

PRESETS = {
    "products": {
        "target": r"(/(product|products|item|items|p|dp)/[^/]+/?$)|(/catalogue/(?!category/)[^/]+_\d+/index\.html$)",
        "hub": r"(^/$)|(^/index\.html?$)|(/(products|shop|store|catalog|catalogue|collections?|categor(y|ies))(/|$))|"
               r"(/page[-/]\d+(\.html)?$)",
        "keyword": "product",
    },
}


@dataclass
class Target:
    name: str
    target_re: re.Pattern
    hub_re: re.Pattern
    keyword: str = ""
    hub_stats: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))   # tpl -> [pages, dry streak]
    sitemap_stats: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))  # tpl -> [fetched, targets]
    pruned_hubs: set = field(default_factory=set)
    skipped_sitemaps: list = field(default_factory=list)
    hub_pages: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def is_target(self, url: str) -> bool:
        parts = urlsplit(url)
        return not parts.query and bool(self.target_re.search(parts.path))

    def is_hub(self, url: str) -> bool:
        # Only plain pagination is followed on hubs; sort/filter/facet params just
        # reshuffle the same targets.
        parts = urlsplit(url)
        if query_keys(url) - {"page", "p"}:
            return False
        return bool(self.hub_re.search(parts.path or "/"))

    # ---- sitemaps -------------------------------------------------------------
    def should_fetch_sitemap(self, url: str, tpl: str) -> bool:
        if self.keyword and self.keyword in url.lower():
            return True
        with self._lock:
            fetched, targets = self.sitemap_stats[tpl]
            if fetched >= SITEMAP_PROBE and targets == 0:
                self.skipped_sitemaps.append(url)
                return False
        return True

    def sitemap_result(self, tpl: str, n_targets: int) -> None:
        with self._lock:
            row = self.sitemap_stats[tpl]
            row[0] += 1
            row[1] += n_targets

    # ---- hubs -----------------------------------------------------------------
    def hub_allowed(self, tpl: str) -> bool:
        with self._lock:
            return tpl not in self.pruned_hubs

    def hub_result(self, url: str, tpl: str, new_targets: int) -> None:
        with self._lock:
            self.hub_pages.append(url)
            row = self.hub_stats[tpl]
            row[0] += 1
            row[1] = 0 if new_targets else row[1] + 1
            if row[1] >= HUB_PATIENCE:
                self.pruned_hubs.add(tpl)

    def summary(self) -> dict:
        return {
            "target": self.name,
            "hub_pages_fetched": len(self.hub_pages),
            "hub_pages": self.hub_pages,
            "pruned_hub_templates": sorted(self.pruned_hubs),
            "sitemaps_skipped": len(self.skipped_sitemaps),
        }


def make_target(name: str, target_pattern: str | None = None, hub_pattern: str | None = None) -> Target:
    preset = PRESETS.get(name, {})
    tp = target_pattern or preset.get("target")
    hp = hub_pattern or preset.get("hub") or r"^/$"
    if not tp:
        raise SystemExit(f"unknown --only kind {name!r}; give --only-pattern REGEX (known: {', '.join(PRESETS)})")
    return Target(name, re.compile(tp, re.I), re.compile(hp, re.I), preset.get("keyword", name.rstrip("s")))
