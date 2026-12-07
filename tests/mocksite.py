"""A small local website that reproduces the things that break crawlers.

Run it on its own to try the crawler offline:
    python tests/mocksite.py 8765
    python crawl.py --start-url http://127.0.0.1:8765/ --out ./mock-out --config tests/test_config.toml
"""
from __future__ import annotations

import gzip
import sys
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import os

N_PRODUCTS = 6
CRAWL_DELAY = os.environ.get("MOCK_CRAWL_DELAY", "")  # e.g. "0.5" to mimic web-scraping.dev
LISTING_PAGES = 3


def page(title: str, body: str, head: str = "") -> bytes:
    return (f"<!doctype html><html><head><title>{title}</title>{head}</head>"
            f"<body><nav><a href='/'>Home</a> <a href='/products?page=1'>Products</a></nav>"
            f"<main>{body}</main><footer>Mock shop footer text for testing.</footer></body></html>").encode()


BLOCK_PAGE = page("Access Denied", "<h1>Access denied</h1><p>We've detected unusual traffic from your network.</p>")


class Site:
    def __init__(self):
        self.hits: Counter = Counter()
        self.lock = threading.Lock()
        self.rate_hits = 0
        self.flaky_hits = 0


class Handler(BaseHTTPRequestHandler):
    site: Site

    def log_message(self, *a):  # quiet
        pass

    def send(self, status: int, body: bytes = b"", ctype: str = "text/html; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: C901 - a router
        parts = urlsplit(self.path)
        path, q = parts.path, parse_qs(parts.query)
        with self.site.lock:
            self.site.hits[self.path] += 1
        base = f"http://{self.headers['Host']}"
        browserish = "Chrome" in self.headers.get("User-Agent", "") and "sec-ch-ua" in self.headers

        if path == "/robots.txt":
            body = ("User-agent: BadBot\nDisallow: /\n\n"
                    "User-agent: *\nDisallow: /private\nAllow: /private/ok$\n"
                    + (f"Crawl-delay: {CRAWL_DELAY}\n" if CRAWL_DELAY else "") +
                    f"Sitemap: {base}/sitemap_index.xml\n")
            return self.send(200, body.encode(), "text/plain")
        if path == "/sitemap_index.xml":
            body = (f"<?xml version='1.0'?><sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
                    f"<sitemap><loc>{base}/sitemap-main.xml</loc></sitemap>"
                    f"<sitemap><loc>{base}/sitemap-extra.xml.gz</loc></sitemap></sitemapindex>")
            return self.send(200, body.encode(), "application/xml")
        if path == "/sitemap-main.xml":
            urls = ["/", "/about", "/gone"] + [f"/product/{i}" for i in range(1, N_PRODUCTS + 1)]
            body = "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>" + "".join(
                f"<url><loc>{base}{u}</loc></url>" for u in urls) + "</urlset>"
            return self.send(200, body.encode(), "application/xml")
        if path == "/sitemap-extra.xml.gz":
            body = f"<urlset><url><loc>{base}/only-in-sitemap</loc></url></urlset>".encode()
            return self.send(200, gzip.compress(body), "application/gzip")

        if path == "/":
            links = ["/about", "/private/secret", "/private/ok", "/calendar?month=2026-01",
                     "/session?sid=abcdef0123456789abcdef0123", "/loop-a", "/guarded", "/rate", "/flaky",
                     "/dup-a", "/dup-b", "http://other.example.com/x", "/a/b/", "/file.pdf",
                     "/about?utm_source=newsletter", "/blocked", "/nofollow", "/to-blocked",
                     "/empty?page=1", "/js-challenge", "/proxy-only"]
            body = "".join(f"<a href='{u}'>{u}</a> " for u in links)
            return self.send(200, page("Mock shop home", "<h1>Welcome to the mock shop</h1>" + body))
        if path == "/products":
            n = int(q.get("page", ["1"])[0])
            items = "".join(f"<a href='/product/{i}'>Product {i}</a> "
                            for i in range((n - 1) * 2 + 1, min(n * 2, N_PRODUCTS) + 1))
            nxt = f"<a href='/products?page={n + 1}'>next</a>" if n < LISTING_PAGES else ""
            return self.send(200, page(f"Products page {n}", items + nxt))
        if path.startswith("/product/"):
            pid = int(path.rsplit("/", 1)[1])
            variant = q.get("variant", [""])[0]
            body = (f"<h1>Product {pid}: the {['red', 'blue', 'green', 'gold', 'teal', 'plum'][pid % 6]} "
                    f"widget</h1><p>Variant {variant or 'default'}</p>"
                    f"<a href='/product/{pid}?variant=small'>S</a><a href='/product/{pid}?variant=large'>L</a>"
                    f"<a href='/product/{pid}?variant=xl'>XL</a>"
                    f"<a href='/product/{pid % N_PRODUCTS + 1}'>related</a>")
            return self.send(200, page(f"Product {pid}", body, f"<link rel='canonical' href='/product/{pid}'>"))
        if path == "/about":
            return self.send(200, page("About us", "<p>We sell mock widgets to mock people.</p>"))
        if path == "/only-in-sitemap":
            return self.send(200, page("Hidden page", "<p>Only the sitemap knows about me.</p>"))
        if path.startswith("/private"):
            return self.send(200, page("Private", "<p>secret</p>"))
        if path == "/calendar":
            y, m = map(int, q.get("month", ["2026-01"])[0].split("-"))
            nm = f"{y + (m == 12)}-{m % 12 + 1:02d}"
            return self.send(200, page(f"Calendar {y}-{m:02d}",
                                       f"<p>No events in {y}-{m:02d}.</p><a href='/calendar?month={nm}'>next</a>"))
        if path == "/empty":
            n = int(q.get("page", ["1"])[0])
            return self.send(200, page(f"Results page {n}", f"<p>No results.</p><a href='/empty?page={n + 1}'>more</a>"))
        if path == "/session":
            import secrets
            return self.send(200, page("Session page", f"<p>hello</p><a href='/session?sid={secrets.token_hex(16)}'>again</a>"))
        if path == "/loop-a":
            return self.send(302, headers={"Location": "/loop-b"})
        if path == "/loop-b":
            return self.send(302, headers={"Location": "/loop-a"})
        if path == "/to-blocked":
            if browserish:
                return self.send(200, page("Guarded two", "<p>You passed the header check.</p>"))
            return self.send(302, headers={"Location": "/blocked"})
        if path == "/guarded":
            if browserish:
                return self.send(200, page("Guarded content", "<p>Real content for browsers only.</p>"))
            return self.send(200, BLOCK_PAGE)
        if path == "/blocked":
            return self.send(200, page("You've been blocked", "<p>We've detected unusual connection.</p>"))
        if path == "/rate":
            with self.site.lock:
                self.site.rate_hits += 1
                first = self.site.rate_hits == 1
            if first:
                return self.send(429, b"slow down", "text/plain", {"Retry-After": "1"})
            return self.send(200, page("Rate limited page", "<p>Thanks for waiting.</p>"))
        if path == "/flaky":
            with self.site.lock:
                self.site.flaky_hits += 1
                n = self.site.flaky_hits
            if n <= 2:
                return self.send(500, b"oops", "text/plain")
            return self.send(200, page("Flaky page", "<p>Worked on the third try.</p>"))
        if path in ("/dup-a", "/dup-b"):
            return self.send(200, page("Same page", "<p>Identical content under two URLs.</p>"))
        if path.startswith("/a/"):
            return self.send(200, page("Relative link bug", "<a href='a/b/'>deeper</a>"))
        if path == "/nofollow":
            return self.send(200, page("No follow", "<a href='/should-not-follow'>x</a>",
                                       "<meta name='robots' content='nofollow'>"))
        if path == "/js-challenge":
            # Like a Cloudflare interstitial: a script sets a cookie and reloads.
            if "cleared=1" in self.headers.get("Cookie", ""):
                return self.send(200, page("Protected article", "<p>Content behind a JS challenge.</p>"))
            script = "<script>setTimeout(function(){document.cookie='cleared=1;path=/';location.reload()},300)</script>"
            return self.send(503, page("Just a moment...", "<p>Checking your browser.</p>" + script))
        if path == "/proxy-only":
            # Pretend our home IP is banned here; only requests via the proxy pass.
            if self.headers.get("Via") == "mockproxy":
                return self.send(200, page("Proxy page", "<p>Reached through the proxy.</p>"))
            return self.send(403, page("Forbidden", "<p>Your IP is banned.</p>"))
        if path == "/file.pdf":
            return self.send(200, b"%PDF-1.4", "application/pdf")
        return self.send(404, page("Not found", "<p>404</p>"))


class ProxyHandler(BaseHTTPRequestHandler):
    """Minimal forward proxy for plain-http targets. Counts what passes through."""
    counter: Counter

    def log_message(self, *a):
        pass

    def do_GET(self):
        import urllib.request
        self.counter["requests"] += 1
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "proxy-connection", "connection", "accept-encoding")}
        headers["Via"] = "mockproxy"   # a real proxy forwards the client's headers too
        req = urllib.request.Request(self.path, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as r:
                status, body, headers = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, body, headers = e.code, e.read(), e.headers
        self.send_response(status)
        self.send_header("Content-Type", headers.get("Content-Type", "text/html"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve_proxy():
    counter: Counter = Counter()
    handler = type("P", (ProxyHandler,), {"counter": counter})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, counter


def serve(port: int = 0):
    site = Site()
    handler = type("H", (Handler,), {"site": site})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, site


if __name__ == "__main__":
    srv, _ = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
    print(f"mock site on http://127.0.0.1:{srv.server_address[1]}/")
    threading.Event().wait()
