"""Crawler-trap avoidance.

Static checks (before any request):
- very long URLs, very deep paths, too many query parameters;
- repeating path segments (/a/b/a/b/a/b, from relative-link bugs);
- calendar dates far from today (endless "next month" links).
Session IDs are already stripped by URL normalisation, and redirect loops are caught
by the engine, which remembers every hop of a redirect chain.

Dynamic check (after fetching):
- per URL template, keep the "skeleton" hash (visible text with digits removed) of the
  last N pages. If most of them are identical, the template is generating pages with
  no new content (calendar, empty pagination, faceted filters) and further URLs of that
  template are skipped. URLs the site lists in its sitemap are trusted and never
  skipped by this heuristic.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
from collections import Counter, deque
from urllib.parse import parse_qsl, urlsplit

from .config import Config

_YEAR_CTX = re.compile(
    r"(?:(?:^|[/=_-])((?:19|20|21)\d{2})[/-](0?[1-9]|1[0-2])(?:[/-]|$|&))|"
    r"(?:(?:year|yr|y)=((?:19|20|21)\d{2}))|(?:(?:date|day|month|from|to|start|end)=((?:19|20|21)\d{2}))",
    re.I)


class TrapGuard:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.this_year = dt.date.today().year
        self.recent: dict[str, deque] = {}
        self.trapped: dict[str, str] = {}
        self.counts: Counter = Counter()
        self._lock = threading.Lock()

    def static_reason(self, url: str) -> str | None:
        cfg = self.cfg
        if len(url) > cfg.max_url_length:
            return "url_too_long"
        parts = urlsplit(url)
        segs = [s for s in parts.path.split("/") if s]
        if len(segs) > cfg.max_path_depth:
            return "path_too_deep"
        if segs:
            seg, n = Counter(segs).most_common(1)[0]
            if n >= 3 and not seg.isdigit():
                return "repeating_path"
        if len(parse_qsl(parts.query, keep_blank_values=True)) > cfg.max_query_params:
            return "too_many_params"
        target = parts.path + "?" + parts.query
        for m in _YEAR_CTX.finditer(target):
            year = next((int(g) for g in (m.group(1), m.group(3), m.group(4)) if g), None)
            if year and abs(year - self.this_year) > cfg.calendar_years_window:
                return "calendar_out_of_range"
        return None

    def template_reason(self, tpl: str, trusted: bool) -> str | None:
        with self._lock:
            if self.counts[tpl] >= self.cfg.max_pages_per_template:
                return "template_page_cap"
            if not trusted and tpl in self.trapped:
                return self.trapped[tpl]
        return None

    def observe(self, tpl: str, skeleton: str, trusted: bool) -> None:
        with self._lock:
            self.counts[tpl] += 1
            if trusted:
                return
            window = self.recent.setdefault(tpl, deque(maxlen=self.cfg.trap_window))
            window.append(skeleton)
            if len(window) == window.maxlen:
                _, same = Counter(window).most_common(1)[0]
                if same / len(window) >= self.cfg.trap_same_ratio:
                    self.trapped[tpl] = "no_new_content"

    def to_dict(self) -> dict:
        return {"trapped_templates": dict(self.trapped)}

    def load(self, data: dict) -> None:
        self.trapped.update(data.get("trapped_templates", {}))
