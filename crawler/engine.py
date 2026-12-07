"""The crawl loop: discovery, politeness, escalation, dedupe, traps, resume."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import random
import re
import signal
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import cycle

from .blocks import detect_block, is_block_url
from .config import Config
from .escalation import Escalation
from .fetchers import HTML_TYPES, XML_TYPES, FetchResult, make_fetchers
from .frontier import Frontier, Item
from .html_tools import parse_page
from .politeness import HostPacer, parse_retry_after
from .robots import Robots, robots_from_response
from .sitemaps import parse_sitemap
from .stats import Stats
from .store import Store
from .targeting import Target
from .traps import TrapGuard
from .urlnorm import (host_of, looks_like_file, normalize, query_keys, same_site,
                      strip_params, template)

log = logging.getLogger("crawler")

SAVED, DUPLICATE, BLOCKED, DISALLOWED, TRAP, FAILED = (
    "SAVED", "DUPLICATE", "BLOCKED", "DISALLOWED", "TRAP_SKIPPED", "FAILED")
# FAILED reasons worth another try on the next run; everything else is final.
TRANSIENT = re.compile(r"^(http_5\d\d|rate_limited|stopped|[A-Z]\w*(Error|Timeout|Exception)\w*)$")
PRIO_SITEMAP, PRIO_START, PRIO_TARGET = -20, -10, -5
LEARN_PARAM_AFTER = 3
CHECKPOINT_EVERY_S = 30


@dataclass
class Outcome:
    kind: str                    # ok | blocked | disallowed | trap | failed | deferred | stopped
    result: FetchResult | None = None
    url: str = ""                # last URL requested (after redirects)
    attempts: int = 0
    bytes: int = 0
    rung: int = 0
    reason: str = ""
    delay: float = 0.0
    hops: list[str] = field(default_factory=list)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _is_js_challenge(reason: str, res: FetchResult) -> bool:
    text = reason.lower()
    return (text.startswith("marker") or "just a moment" in text or "checking your browser" in text
            or "header:cf-mitigated" in text or "status_503" in text)


class Crawler:
    def __init__(self, start_url: str, out_dir: str, cfg: Config, target: Target | None = None):
        start = normalize(start_url)
        if not start:
            raise SystemExit(f"not a crawlable URL: {start_url}")
        self.start_url = start
        self.host = host_of(start)
        self.cfg = cfg
        self.target = target
        self.store = Store(out_dir)
        self.stop = threading.Event()
        self.frontier = Frontier()
        self.stats = Stats()
        self.traps = TrapGuard(cfg)
        self.esc = Escalation(cfg.rungs(), cfg.probe_down_every, cfg.host_escalate_after)
        self.fetchers = make_fetchers(cfg)
        if "HEADLESS_BROWSER" not in self.fetchers:
            self.esc.mark_unavailable("HEADLESS_BROWSER")
        self.proxy_cycles = {t: cycle(p.urls) for t, p in cfg.proxies.items() if p.urls}
        self.extra_patterns = [re.compile(p, re.I) for p in cfg.extra_block_patterns]
        self.robots = Robots()
        self.pacer = HostPacer(cfg.min_delay, cfg.max_delay, cfg.concurrency, None, self.stop)
        self.lock = threading.Lock()
        self.seen: set[str] = set()
        self.done_sitemaps: set[str] = set()
        self.saved_canon: dict[str, str] = {}
        self.saved_hash: dict[str, str] = {}
        self.param_evidence: Counter = Counter()
        self.ignore_params: dict[str, set[str]] = {}     # path template -> params to drop
        self.sitemap_urls: set[str] = set()
        self.saved_this_run = 0
        self.t0 = time.monotonic()

    # ------------------------------------------------------------------ setup
    def _load_state(self) -> list[dict]:
        state = self.store.load_state()
        self.stats.load(state.get("stats", {}))
        self.esc.load(state.get("escalation", {}))
        self.traps.load(state.get("traps", {}))
        self.done_sitemaps = set(state.get("done_sitemaps", []))
        self.sitemap_urls = set(state.get("sitemap_urls", []))
        self.ignore_params = {k: set(v) for k, v in state.get("ignore_params", {}).items()}
        for rec in self.store.records.values():
            self.seen.add(rec["url"])
            if rec["outcome"] == SAVED:
                self.saved_canon[rec["canonical_url"]] = rec["url"]
                if rec.get("text_hash"):
                    self.saved_hash[rec["text_hash"]] = rec["url"]
        return state.get("frontier", [])

    def _state(self) -> dict:
        stats = self.stats.to_dict()
        stats["elapsed_s"] = round(self.stats.elapsed_before + (time.monotonic() - self.t0), 2)
        return {
            "start_url": self.start_url,
            "stats": stats,
            "escalation": self.esc.to_dict(),
            "traps": self.traps.to_dict(),
            "done_sitemaps": sorted(self.done_sitemaps),
            "sitemap_urls": sorted(self.sitemap_urls),
            "ignore_params": {k: sorted(v) for k, v in self.ignore_params.items()},
            "frontier": self.frontier.snapshot(),
        }

    def checkpoint(self) -> None:
        with self.lock:
            state = self._state()
        self.store.save_state(state)

    def proxy_url(self, ptype: str) -> str | None:
        if ptype == "NONE":
            return None
        with self.lock:
            return next(self.proxy_cycles[ptype])

    # ------------------------------------------------------------ enqueueing
    def _apply_learned(self, url: str) -> str:
        drop = self.ignore_params.get(template(strip_params(url, query_keys(url))))
        return strip_params(url, drop) if drop else url

    def enqueue(self, link: str, base: str | None, depth: int, referer: str | None,
                source: str = "link") -> None:
        url = normalize(link, base)
        if not url or not same_site(url, self.host) or looks_like_file(url):
            return
        url = self._apply_learned(url)
        t = self.target
        if t is not None and source != "start":
            if t.is_target(url):
                prio = PRIO_TARGET
            elif t.is_hub(url) and source != "sitemap":
                prio = depth + 10
            else:
                return
        else:
            # Breadth-first; at equal depth, plain URLs before ones with a query string,
            # so /product/1 is saved before /product/1?variant=x is judged against it.
            prio = PRIO_START if source == "start" else depth * 2 + (1 if "?" in url else 0)
        with self.lock:
            if url in self.seen:
                return
            self.seen.add(url)
            if source == "sitemap":
                self.sitemap_urls.add(url)
        self.frontier.push(url, prio, "page", depth, referer, source)

    def enqueue_sitemap(self, url: str) -> None:
        url = normalize(url)
        if not url or not same_site(url, self.host):
            return
        with self.lock:
            key = "sitemap:" + url
            if key in self.seen or url in self.done_sitemaps:
                return
            if len([s for s in self.seen if s.startswith("sitemap:")]) >= self.cfg.max_sitemaps:
                return
            self.seen.add(key)
        self.frontier.push(url, PRIO_SITEMAP, "sitemap", 0, None, "sitemap")

    # --------------------------------------------------------------- fetching
    def allowed_nav(self, url: str) -> bool:
        n = normalize(url)
        return bool(n) and same_site(n, self.host) and self.robots.allowed(n)

    def _backoff(self, n: int) -> None:
        base = self.cfg.backoff_base
        self.stop.wait(min(30.0, base * (2 ** n) + random.random() * base))

    def fetch_with_policy(self, url: str, referer: str | None, tpl: str,
                          want: tuple[str, ...] = HTML_TYPES, overhead: bool = False) -> Outcome:
        """Fetch one URL: pace, follow redirects safely, retry, detect blocks, escalate."""
        cfg = self.cfg
        rung = self.esc.start(tpl)
        out = Outcome("failed", url=url, rung=rung, hops=[url])
        errors = throttles = 0
        net_escalated = False
        block_seen: Counter = Counter()
        current = url
        while True:
            if self.stop.is_set():
                out.kind, out.reason = "stopped", "stopped"
                return out
            method, ptype = self.esc.rungs[rung]
            fetcher = self.fetchers[method]
            if getattr(fetcher, "available", True) is False:
                self.esc.mark_unavailable(method)
                nxt = self.esc.next(rung)
                if nxt is None:
                    out.kind, out.reason = "failed", "no_fetch_method_left"
                    return out
                rung = nxt
                continue
            if not self.pacer.acquire():
                out.kind, out.reason = "stopped", "stopped"
                return out
            try:
                res = fetcher.fetch(current, ptype, self.proxy_url(ptype), referer, want, self.allowed_nav)
            finally:
                self.pacer.release()
            out.attempts += 1
            out.bytes += res.bytes_wire
            out.result, out.rung, out.url = res, rung, current
            self.stats.add(method, ptype, res.bytes_wire, overhead, res.sub_requests)

            # -- network errors: retry with backoff; one escalation (resets can be blocks)
            if res.error:
                self.pacer.on_trouble()
                errors += 1
                if errors <= cfg.max_retries:
                    self._backoff(errors)
                    continue
                nxt = self.esc.next(rung)
                if nxt is not None and not net_escalated:
                    net_escalated, rung, errors = True, nxt, 0
                    continue
                out.kind, out.reason = "failed", res.error
                return out

            status = res.status or 0
            final = normalize(res.final_url or current) or current
            # Headless browsers follow redirects (HTTP or JS) themselves: check where
            # we ended up. Disallowed navigations were already aborted by the browser.
            if final != current and status and not (300 <= status < 400):
                if not same_site(final, self.host):
                    out.kind, out.reason = "failed", "offsite_redirect"
                    return out
                if final in out.hops:
                    out.kind, out.reason = "trap", "redirect_loop"
                    return out
                out.hops.append(final)
                current = out.url = final

            # -- redirects (HTTP fetchers): one hop at a time
            if 300 <= status < 400 and res.location:
                nxt_url = normalize(res.location, current)
                if not nxt_url:
                    out.kind, out.reason = "failed", "bad_redirect"
                    return out
                if nxt_url in out.hops:
                    out.kind, out.reason = "trap", "redirect_loop"
                    return out
                if len(out.hops) > cfg.max_redirects:
                    out.kind, out.reason = "trap", "too_many_redirects"
                    return out
                if not same_site(nxt_url, self.host):
                    out.kind, out.reason = "failed", "offsite_redirect"
                    return out
                out.hops.append(nxt_url)
                if is_block_url(nxt_url) and not is_block_url(url):
                    # Redirected to a block page: no need to fetch it to know.
                    verdict_reason = "redirect_to_block_page"
                    out.url = nxt_url
                else:
                    if not self.robots.allowed(nxt_url):
                        out.kind, out.reason, out.url = "disallowed", "redirect_disallowed", nxt_url
                        return out
                    current = nxt_url
                    continue
            else:
                verdict_reason = ""

            # -- rate limiting
            if status == 429:
                throttles += 1
                with self.lock:
                    self.stats.rate_limited += 1
                ra = parse_retry_after(res.headers.get("retry-after"))
                self.pacer.on_throttled(ra if ra is not None else min(60.0, 2.0 ** throttles))
                if throttles > cfg.max_429_retries:
                    out.kind, out.reason = "failed", "rate_limited"
                    return out
                if ra is not None and ra > cfg.max_retry_after:
                    out.kind, out.reason, out.delay = "deferred", "retry_after", ra
                    return out
                continue

            # -- blocks and challenges
            if not verdict_reason:
                verdict = detect_block(status, res.headers, res.body, current, self.extra_patterns,
                                       requested_url=url)
                verdict_reason = verdict.reason if verdict.blocked else ""
            if verdict_reason:
                out.reason = verdict_reason
                if is_block_url(url) and current == url:
                    # The URL we were asked for IS a block page (e.g. /blocked). It
                    # will look the same on every rung: don't pay to escalate, and
                    # it says nothing about how hard the host is pushing back.
                    out.kind, out.reason = "blocked", "block_page_url"
                    return out
                self.pacer.on_trouble()
                sig = hashlib.sha1(re.sub(rb"\d+", b"", res.body[:50_000])).hexdigest() + str(status)
                block_seen[sig] += 1
                if block_seen[sig] >= 2 and not _is_js_challenge(verdict_reason, res):
                    # Identical block on two different methods: it isn't about how
                    # we fetch. More rungs would only cost money.
                    out.kind, out.reason = "blocked", verdict_reason + ";same_on_2_rungs"
                    return out
                nxt = self.esc.next(rung)
                if nxt is not None and _is_js_challenge(verdict_reason, res):
                    # A JS challenge needs a browser: skip straight to one.
                    for i in range(nxt, len(self.esc.rungs)):
                        if self.esc.rungs[i][0] == "HEADLESS_BROWSER" and i not in self.esc.unavailable:
                            nxt = i
                            break
                if nxt is None:
                    out.kind = "blocked"
                    return out
                rung = nxt
                current = url
                out.hops = [url]
                continue

            # -- server errors
            if status >= 500:
                self.pacer.on_trouble()
                errors += 1
                if errors <= cfg.max_retries:
                    self._backoff(errors)
                    continue
                out.kind, out.reason = "failed", f"http_{status}"
                return out
            if status >= 400 or status < 200:
                out.kind, out.reason = "failed", f"http_{status}"   # will never work: no retry
                return out
            if res.skipped_body:
                out.kind, out.reason = "failed", "not_html_or_too_large"
                return out

            self.pacer.on_success(res.elapsed)
            self.esc.record_success(tpl, rung)
            out.kind, out.reason = "ok", ""
            return out

    # ---------------------------------------------------------------- records
    def _record(self, item: Item, outcome: str, out: Outcome | None = None, **extra) -> None:
        res = out.result if out else None
        reason = (out.reason if out else "") or extra.pop("reason", "")
        extra.pop("reason", None)
        method, ptype = (self.esc.rungs[out.rung] if out and out.attempts else (None, None))
        rec = {
            "url": item.url,
            "final_url": (out.url if out and out.attempts else None),
            "canonical_url": extra.pop("canonical_url", item.url),
            "status": res.status if res else None,
            "outcome": outcome,
            "fetch_method": method,
            "proxy_type": ptype,
            "attempts": out.attempts if out else 0,
            "bytes": out.bytes if out else 0,
            "content_hash": extra.pop("content_hash", None),
            "fetched_at": _now() if out and out.attempts else None,
            "reason": reason,
            "template": template(item.url),
            "source": item.source,
            "depth": item.depth,
        }
        rec.update({k: v for k, v in extra.items() if v is not None})
        self.store.record(rec)

    # --------------------------------------------------------------- handlers
    def handle_sitemap(self, item: Item) -> None:
        tpl = template(item.url)
        if self.target and not self.target.should_fetch_sitemap(item.url, tpl):
            return
        if not self.robots.allowed(item.url):
            return
        out = self.fetch_with_policy(item.url, None, tpl, XML_TYPES + HTML_TYPES, overhead=True)
        if out.kind in ("deferred", "stopped"):
            # Put it back so the checkpoint keeps it (a stopping crawl takes no more items).
            self.frontier.push(item.url, item.priority, "sitemap", 0, None, "sitemap", out.delay)
            return
        if out.kind != "ok" or not out.result:
            log.info("sitemap %s: %s %s", item.url, out.kind, out.reason)
            with self.lock:
                self.done_sitemaps.add(item.url)
            return
        doc = parse_sitemap(out.result.body)
        for child in doc.children:
            self.enqueue_sitemap(child)
        before = len(self.seen)
        n_targets = 0
        for u in doc.urls:
            n = normalize(u)
            if self.target and n and self.target.is_target(n):
                n_targets += 1
            self.enqueue(u, None, 1, None, "sitemap")
        if self.target:
            self.target.sitemap_result(tpl, n_targets)
        # Mark done only after its URLs are queued, so a checkpoint never has the
        # sitemap marked done without its URLs.
        with self.lock:
            self.done_sitemaps.add(item.url)
        log.info("sitemap %s: %d urls, %d children, %d new", item.url, len(doc.urls),
                 len(doc.children), len(self.seen) - before)

    def handle_page(self, item: Item) -> None:
        url, tpl = item.url, template(item.url)
        trusted = item.source in ("sitemap", "start")
        reason = self.traps.static_reason(url)
        if reason and not (trusted and reason not in ("url_too_long",)):
            return self._record(item, TRAP, reason=reason)
        if not self.robots.allowed(url):
            return self._record(item, DISALLOWED, reason="robots.txt")
        reason = self.traps.template_reason(tpl, trusted)
        if reason:
            return self._record(item, TRAP, reason=reason)
        learned = self._apply_learned(url)
        if learned != url and learned in self.saved_canon:
            # Queued before we learned this parameter never changes the page.
            return self._record(item, DUPLICATE, canonical_url=learned, dup_of=self.saved_canon[learned],
                                reason="learned_duplicate_param")
        is_hub = bool(self.target and not self.target.is_target(url))
        if is_hub and not self.target.hub_allowed(tpl):
            return  # pruned hub template: not part of the target set, not fetched

        out = self.fetch_with_policy(url, item.referer, tpl, HTML_TYPES)
        if out.kind in ("stopped", "deferred"):
            self.frontier.push(url, item.priority, "page", item.depth, item.referer, item.source, out.delay)
            return
        if out.kind != "ok":
            kind = {"blocked": BLOCKED, "disallowed": DISALLOWED, "trap": TRAP}.get(out.kind, FAILED)
            if not is_hub:
                self._record(item, kind, out)
            return

        res = out.result
        final = normalize(out.url) or url
        info = parse_page(res.body, final)
        canonical = final
        if info.canonical:
            c = normalize(info.canonical, final)
            if c and same_site(c, self.host):
                canonical = c
        nofollow = (self.cfg.respect_nofollow and
                    (info.nofollow or "nofollow" in res.headers.get("x-robots-tag", "").lower()))
        links = [] if nofollow else info.links

        if is_hub:
            known = set(self.seen)
            for link in links:
                self.enqueue(link, info.base, item.depth + 1, final)
            new_targets = sum(1 for u in self.seen - known if self.target.is_target(u))
            self.target.hub_result(url, tpl, new_targets)
            return

        with self.lock:
            dup_of = None
            if canonical in self.saved_canon and self.saved_canon[canonical] != url:
                dup_of = self.saved_canon[canonical]
            elif info.text_hash in self.saved_hash:
                dup_of = self.saved_hash[info.text_hash]
            if dup_of is None:
                self.saved_canon[canonical] = url
                self.saved_hash[info.text_hash] = url
        self.traps.observe(tpl, info.skeleton, trusted)

        if dup_of is not None:
            self._learn_params(url, canonical)
            self._record(item, DUPLICATE, out, canonical_url=canonical, dup_of=dup_of,
                         content_hash=hashlib.sha256(res.body).hexdigest(), text_hash=info.text_hash)
            return
        name, chash = self.store.save_page(canonical, res.body)
        self._record(item, SAVED, out, canonical_url=canonical, content_hash=chash, file=name,
                     text_hash=info.text_hash, noindex=info.noindex or None)
        with self.lock:
            self.saved_this_run += 1
            total_saved = len(self.saved_canon)
        if total_saved >= self.cfg.max_pages:
            log.warning("max_pages reached, stopping")
            self.stop.set()
        for link in links:
            self.enqueue(link, info.base, item.depth + 1, final)

    def _learn_params(self, url: str, canonical: str) -> None:
        """If ?x=... pages keep declaring the x-less URL canonical, stop fetching ?x=."""
        extra = query_keys(url) - query_keys(canonical)
        base = strip_params(url, extra)
        if not extra or normalize(base) != canonical:
            return
        path_tpl = template(strip_params(url, query_keys(url)))
        with self.lock:
            for key in extra:
                self.param_evidence[(path_tpl, key)] += 1
                if self.param_evidence[(path_tpl, key)] >= LEARN_PARAM_AFTER:
                    if key not in self.ignore_params.setdefault(path_tpl, set()):
                        log.info("learned: %s?%s= is a duplicate of %s", path_tpl, key, path_tpl)
                    self.ignore_params[path_tpl].add(key)

    # ------------------------------------------------------------------ run
    def _worker(self) -> None:
        try:
            while True:
                item = self.frontier.get(self.stop)
                if item is None:
                    return
                try:
                    if item.kind == "sitemap":
                        self.handle_sitemap(item)
                    else:
                        self.handle_page(item)
                except Exception:   # one bad page must not kill the crawl
                    log.exception("error on %s", item.url)
                    self._record(item, FAILED, reason="internal_error")
                finally:
                    self.frontier.done(item)
        finally:
            for f in self.fetchers.values():
                f.close_thread()

    def _bootstrap(self, pending: list[dict]) -> None:
        # robots.txt (always re-read: rules may have changed since the last run)
        robots_url = normalize("/robots.txt", self.start_url)
        out = self.fetch_with_policy(robots_url, None, "/robots.txt", ("text/plain", "text/html", ""), overhead=True)
        # RFC 9309: 4xx => no rules; 5xx/unreachable => assume everything is disallowed.
        status = out.result.status if out.result and not out.result.error else None
        text = out.result.body.decode("utf-8", "replace") if out.kind == "ok" else ""
        if out.kind != "ok" and not (status and 400 <= status < 500):
            status = 503
        self.robots = robots_from_response(status, text, self.cfg.robots_user_agent)
        crawl_delay = self.robots.crawl_delay
        if crawl_delay and self.cfg.ignore_crawl_delay:
            log.warning("EXPERIMENT: ignoring robots.txt Crawl-delay of %ss (Disallow rules still obeyed)",
                        crawl_delay)
            crawl_delay = None
        self.pacer = HostPacer(self.cfg.min_delay, self.cfg.max_delay, self.cfg.concurrency,
                               crawl_delay, self.stop)
        log.info("robots.txt: status=%s rules=%d crawl_delay=%s sitemaps=%d", status,
                 len(self.robots.rules), self.robots.crawl_delay, len(self.robots.sitemaps))

        if pending:   # resume from the checkpointed frontier
            for d in pending:
                with self.lock:
                    rec = self.store.records.get(d["url"])
                    if rec and not self._retryable(rec):
                        continue
                    self.seen.add(d["url"] if d["kind"] == "page" else "sitemap:" + d["url"])
                self.frontier.push(d["url"], d["priority"], d["kind"], d["depth"], d["referer"], d["source"])
        else:
            self.enqueue(self.start_url, None, 0, None, "start")
            if self.cfg.use_sitemaps:
                sitemaps = self.robots.sitemaps or [normalize("/sitemap.xml", self.start_url)]
                for sm in sitemaps:
                    self.enqueue_sitemap(sm)
        # Retry what failed transiently last time, and rebuild links from saved pages
        # (local files, no network) in case the checkpoint missed some.
        for rec in list(self.store.records.values()):
            if self._retryable(rec):
                with self.lock:
                    self.seen.discard(rec["url"])
                self.enqueue(rec["url"], None, rec.get("depth", 1), None, "resume")
            elif rec["outcome"] == SAVED:
                body = self.store.read_page(rec.get("file", ""))
                if body:
                    info = parse_page(body, rec["final_url"] or rec["url"])
                    if info.nofollow and self.cfg.respect_nofollow:
                        continue
                    for link in info.links:
                        self.enqueue(link, info.base, rec.get("depth", 0) + 1, rec["url"])

    @staticmethod
    def _retryable(rec: dict) -> bool:
        return rec["outcome"] == BLOCKED and rec.get("reason") != "block_page_url" or (
            rec["outcome"] == FAILED and bool(TRANSIENT.match(rec.get("reason") or "")))

    def run(self) -> dict:
        pending = self._load_state()
        resumed = bool(self.store.records)
        self.stats.runs += 1
        prev_handler = None
        if threading.current_thread() is threading.main_thread():
            def on_sigint(sig, frame):
                if self.stop.is_set():
                    raise KeyboardInterrupt
                log.warning("stopping after in-flight requests (Ctrl-C again to force)")
                self.stop.set()
            prev_handler = signal.signal(signal.SIGINT, on_sigint)
        try:
            self._bootstrap(pending)
            if resumed:
                log.info("resuming: %d URLs already recorded, %d queued", len(self.store.records), len(self.frontier))
            workers = [threading.Thread(target=self._worker, name=f"w{i}", daemon=True)
                       for i in range(self.pacer.concurrency)]
            for w in workers:
                w.start()
            last = time.monotonic()
            while any(w.is_alive() for w in workers):
                for w in workers:
                    w.join(timeout=1.0)
                if time.monotonic() - last > CHECKPOINT_EVERY_S:
                    self.checkpoint()
                    last = time.monotonic()
                    log.info("progress: %d recorded, %d queued, %d requests",
                             len(self.store.records), len(self.frontier), sum(self.stats.requests.values()))
        finally:
            if prev_handler is not None:
                signal.signal(signal.SIGINT, prev_handler)
            self.checkpoint()
            report = self.report()
            self.store.write_report(report)
            self.store.close()
        return report

    def report(self) -> dict:
        outcomes = Counter(r["outcome"] for r in self.store.records.values())
        prices = {t: self.cfg.price(t) for t in ("DATACENTER", "RESIDENTIAL", "MOBILE")}
        prices["NONE"] = 0.0
        costs = self.stats.breakdown(prices)
        saved = outcomes.get(SAVED, 0)
        elapsed = self.stats.elapsed_before + (time.monotonic() - self.t0)
        report = {
            "start_url": self.start_url,
            "mode": f"only:{self.target.name}" if self.target else "full",
            "finished": not self.stop.is_set() and len(self.frontier) == 0,
            "runs": self.stats.runs,
            "urls_found": len({u for u in self.seen if not u.startswith("sitemap:")}),
            "pages_saved": saved,
            "duplicates": outcomes.get(DUPLICATE, 0),
            "blocked": outcomes.get(BLOCKED, 0),
            "disallowed": outcomes.get(DISALLOWED, 0),
            "trap_skipped": outcomes.get(TRAP, 0),
            "failed": outcomes.get(FAILED, 0),
            "total_requests": costs["total_requests"],
            "total_bytes": costs["total_bytes"],
            "time_taken_s": round(elapsed, 2),
            "requests_per_saved_page": round(costs["total_requests"] / saved, 3) if saved else None,
            "bytes_per_saved_page": round(costs["total_bytes"] / saved) if saved else None,
            "overhead_requests_robots_and_sitemaps": self.stats.overhead_requests,
            "browser_sub_requests": self.stats.browser_sub_requests,
            "by_fetch_method": costs["by_fetch_method"],
            "by_proxy_type": costs["by_proxy_type"],
            "by_method_and_proxy": costs["by_method_and_proxy"],
            "estimated_proxy_cost_usd": costs["estimated_proxy_cost_usd"],
            "robots": {"crawl_delay": self.robots.crawl_delay, "rules": len(self.robots.rules),
                       "sitemaps": self.robots.sitemaps},
            "politeness": {
                "crawl_delay_obeyed": not (self.cfg.ignore_crawl_delay and self.robots.crawl_delay),
                "min_delay_s": self.pacer.floor,
                "concurrency": self.pacer.concurrency,
                "proxy_urls": {t: len(p.urls) for t, p in self.cfg.proxies.items() if p.urls},
            },
            "rate_limited_responses": self.stats.rate_limited,
            "requests_per_second": round(costs["total_requests"] / elapsed, 2) if elapsed else None,
            "escalation_memory": self.esc.to_dict(),
            "trapped_templates": self.traps.to_dict()["trapped_templates"],
            "learned_duplicate_params": {k: sorted(v) for k, v in self.ignore_params.items()},
            "failure_reasons": dict(Counter(r.get("reason") for r in self.store.records.values()
                                            if r["outcome"] in (FAILED, BLOCKED, TRAP))),
        }
        if self.target:
            report["targeted"] = self.target.summary()
        return report
