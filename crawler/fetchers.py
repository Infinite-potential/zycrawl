"""The three fetch methods, cheapest first.

HTTP               python-requests with an honest crawler User-Agent. Cheapest, but its
                   TLS handshake and headers are obviously not a browser's.
BROWSER_LIKE_HTTP  curl_cffi impersonating Chrome: Chrome's TLS (JA3/JA4) and HTTP/2
                   fingerprint, Chrome's headers in Chrome's order, a cookie jar and a
                   Referer. Same cost as HTTP, passes most passive fingerprint checks.
HEADLESS_BROWSER   Playwright Chromium. Runs JavaScript, so it can pass JS challenges.
                   Images, media and fonts are blocked to save bytes (and proxy money).

HTTP fetchers do NOT follow redirects; the engine follows them one hop at a time so it
can check robots.txt, the host and loops on every hop. Each fetcher returns an
estimate of bytes on the wire (headers + compressed body) because proxies bill those.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import requests

from .config import Config

try:
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover
    cffi_requests = None

HTML_TYPES = ("text/html", "application/xhtml+xml")
XML_TYPES = ("application/xml", "text/xml", "application/x-gzip", "application/gzip",
             "text/plain", "application/octet-stream")


@dataclass
class FetchResult:
    url: str
    method: str
    proxy: str
    status: int | None = None
    final_url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    bytes_wire: int = 0
    error: str | None = None
    redirect_chain: list[str] = field(default_factory=list)
    skipped_body: bool = False   # body not downloaded (wrong content type / too big)
    elapsed: float = 0.0
    sub_requests: int = 0        # extra requests a browser made (scripts, XHR...)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    @property
    def location(self) -> str | None:
        return self.headers.get("location")


def _header_bytes(headers: dict[str, str]) -> int:
    return sum(len(k) + len(v) + 4 for k, v in headers.items()) + 20


def _type_ok(ctype: str, want: tuple[str, ...]) -> bool:
    return not ctype or any(ctype.startswith(t) for t in want)


class Fetcher:
    method = "BASE"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._local = threading.local()

    def fetch(self, url: str, proxy_type: str, proxy_url: str | None, referer: str | None,
              want: tuple[str, ...] = HTML_TYPES, allow=lambda u: True) -> FetchResult:
        raise NotImplementedError

    def close_thread(self) -> None:
        pass


class HttpFetcher(Fetcher):
    method = "HTTP"

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.trust_env = False   # proxies come from the config file only
            s.headers.update({
                "User-Agent": self.cfg.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "gzip, deflate",
            })
            self._local.session = s
        return s

    def fetch(self, url, proxy_type, proxy_url, referer, want=HTML_TYPES, allow=lambda u: True):
        res = FetchResult(url, self.method, proxy_type, final_url=url)
        start = time.monotonic()
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        headers = {"Referer": referer} if referer else {}
        req_bytes = _header_bytes(dict(self._session().headers)) + len(url)
        try:
            with self._session().get(url, headers=headers, proxies=proxies, timeout=self.cfg.timeout,
                                     allow_redirects=False, stream=True) as r:
                res.status = r.status_code
                res.headers = {k.lower(): v for k, v in r.headers.items()}
                if 300 <= r.status_code < 400 or not _type_ok(res.content_type, want):
                    res.skipped_body = not (300 <= r.status_code < 400)
                else:
                    chunks, total = [], 0
                    for chunk in r.iter_content(65536):
                        chunks.append(chunk)
                        total += len(chunk)
                        if total > self.cfg.max_page_bytes:
                            res.skipped_body = True
                            break
                    res.body = b"".join(chunks)
                wire_body = r.raw.tell() if r.raw is not None else len(res.body)
                res.bytes_wire = req_bytes + _header_bytes(res.headers) + wire_body
        except requests.RequestException as e:
            res.error = type(e).__name__
            res.bytes_wire = req_bytes
        res.elapsed = time.monotonic() - start
        return res


class BrowserLikeFetcher(Fetcher):
    """curl_cffi with Chrome impersonation; falls back to requests + Chrome headers."""
    method = "BROWSER_LIKE_HTTP"

    CHROME_HEADERS = {
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                   "image/webp,image/apng,*/*;q=0.8"),
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def _session(self, proxy_type: str):
        sessions = getattr(self._local, "sessions", None)
        if sessions is None:
            sessions = self._local.sessions = {}
        # One cookie jar per proxy type: cookies earned on one IP rarely work on another.
        if proxy_type not in sessions:
            if cffi_requests is not None:
                sessions[proxy_type] = cffi_requests.Session(impersonate=self.cfg.impersonate,
                                                             trust_env=False)
            else:
                s = requests.Session()
                s.trust_env = False
                s.headers.update(self.CHROME_HEADERS)
                sessions[proxy_type] = s
        return sessions[proxy_type]

    def fetch(self, url, proxy_type, proxy_url, referer, want=HTML_TYPES, allow=lambda u: True):
        res = FetchResult(url, self.method, proxy_type, final_url=url)
        start = time.monotonic()
        s = self._session(proxy_type)
        headers = {}
        if referer:
            headers["Referer"] = referer
            headers["Sec-Fetch-Site"] = "same-origin"
        req_bytes = 900 + len(url)   # Chrome's request headers are ~0.9 KB
        try:
            if cffi_requests is not None:
                r = s.get(url, headers=headers or None, proxy=proxy_url, timeout=self.cfg.timeout,
                          allow_redirects=False)
                res.status = r.status_code
                res.headers = {k.lower(): v for k, v in r.headers.items()}
                body = r.content
                wire = getattr(r, "download_size", None) or int(res.headers.get("content-length") or 0) \
                    or len(body)
            else:  # pragma: no cover
                proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
                r = s.get(url, headers=headers, proxies=proxies, timeout=self.cfg.timeout,
                          allow_redirects=False)
                res.status = r.status_code
                res.headers = {k.lower(): v for k, v in r.headers.items()}
                body = r.content
                wire = int(res.headers.get("content-length") or 0) or len(body)
            if 300 <= res.status < 400:
                body = b""
            elif not _type_ok(res.content_type, want) or len(body) > self.cfg.max_page_bytes:
                res.skipped_body = True
                body = b""
            res.body = body
            res.bytes_wire = req_bytes + _header_bytes(res.headers) + int(wire)
        except Exception as e:  # curl_cffi raises its own error types
            res.error = type(e).__name__
            res.bytes_wire = req_bytes
        res.elapsed = time.monotonic() - start
        return res


def _playwright_proxy(proxy_url: str | None):
    if not proxy_url:
        return None
    p = urlsplit(proxy_url)
    server = f"{p.scheme}://{p.hostname}:{p.port}" if p.port else f"{p.scheme}://{p.hostname}"
    out = {"server": server}
    if p.username:
        out["username"] = unquote(p.username)
        out["password"] = unquote(p.password or "")
    return out


class HeadlessFetcher(Fetcher):
    """Playwright Chromium, one browser per worker thread (Playwright's sync API is
    not thread-safe), one context per proxy URL so cookies stay with their IP."""
    method = "HEADLESS_BROWSER"
    CHALLENGE_WAIT_S = 12

    def __init__(self, cfg: Config):
        super().__init__(cfg)
        self.available = True

    def _browser(self):
        if getattr(self._local, "browser", None) is None:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            self._local.pw = pw
            self._local.browser = pw.chromium.launch(headless=True)
            self._local.contexts = {}
        return self._local.browser

    def _context(self, proxy_url: str | None):
        browser = self._browser()
        key = proxy_url or "-"
        if key not in self._local.contexts:
            self._local.contexts[key] = browser.new_context(
                proxy=_playwright_proxy(proxy_url), locale="en-US",
                viewport={"width": 1366, "height": 850})
        return self._local.contexts[key]

    def fetch(self, url, proxy_type, proxy_url, referer, want=HTML_TYPES, allow=lambda u: True):
        res = FetchResult(url, self.method, proxy_type, final_url=url)
        start = time.monotonic()
        finished: list = []
        page = None
        try:
            ctx = self._context(proxy_url)
            page = ctx.new_page()
            blocked_types = set(self.cfg.headless_block_resources)

            def route(r):
                req = r.request
                if req.resource_type in blocked_types:
                    return r.abort()
                # Never let the browser navigate to a page robots.txt forbids.
                if req.is_navigation_request() and not allow(req.url):
                    return r.abort()
                return r.continue_()

            page.route("**/*", route)
            page.on("requestfinished", lambda rq: finished.append(rq))
            resp = page.goto(url, referer=referer, wait_until="domcontentloaded",
                             timeout=self.cfg.timeout * 1000)
            from .blocks import looks_like_challenge_title
            if looks_like_challenge_title(page.title()):
                # JS challenges usually solve themselves and navigate within seconds.
                try:
                    page.wait_for_function(
                        "() => !/just a moment|checking your browser|please wait|verify/i.test(document.title)",
                        timeout=self.CHALLENGE_WAIT_S * 1000)
                    page.wait_for_load_state("domcontentloaded")
                    resp = None
                except Exception:
                    pass
            try:
                page.wait_for_load_state("networkidle", timeout=3000)
            except Exception:
                pass
            final = page.url
            nav = resp
            if nav is None:
                # Find the latest main-frame document response.
                docs = [rq for rq in finished if rq.resource_type == "document" and rq.frame == page.main_frame]
                nav = docs[-1].response() if docs else None
            res.status = nav.status if nav else 200
            res.headers = {k.lower(): v for k, v in (nav.headers if nav else {}).items()}
            chain, rq = [], (nav.request if nav else None)
            while rq is not None and rq.redirected_from is not None:
                rq = rq.redirected_from
                chain.append(rq.url)
            res.redirect_chain = list(reversed(chain))
            res.final_url = final
            res.body = page.content().encode("utf-8")
            wire = 0
            for rq in finished:
                try:
                    sz = rq.sizes()
                    wire += sz["requestHeadersSize"] + sz["responseHeadersSize"] + max(sz["responseBodySize"], 0)
                except Exception:
                    pass
            res.bytes_wire = wire or len(res.body)
            res.sub_requests = max(len(finished) - 1, 0)
            if not _type_ok(res.content_type, want):
                res.skipped_body = True
                res.body = b""
        except Exception as e:
            res.error = type(e).__name__
            if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                self.available = False   # browser binaries missing: stop offering this rung
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
        res.elapsed = time.monotonic() - start
        return res

    def close_thread(self) -> None:
        """Close this thread's browser. Must run on the thread that opened it."""
        browser = getattr(self._local, "browser", None)
        if browser is None:
            return
        try:
            browser.close()
            self._local.pw.stop()
        except Exception:
            pass
        self._local.browser = None


def make_fetchers(cfg: Config) -> dict[str, Fetcher]:
    fetchers: dict[str, Fetcher] = {
        "HTTP": HttpFetcher(cfg),
        "BROWSER_LIKE_HTTP": BrowserLikeFetcher(cfg),
    }
    try:
        import playwright  # noqa: F401
        fetchers["HEADLESS_BROWSER"] = HeadlessFetcher(cfg)
    except ImportError:
        pass
    return fetchers
