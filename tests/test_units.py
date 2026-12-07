"""Unit tests for the parts that are easy to get wrong."""
import gzip
import time

import pytest

from crawler.blocks import detect_block
from crawler.config import Config, ProxyPool, load_config
from crawler.escalation import Escalation
from crawler.politeness import parse_retry_after
from crawler.robots import parse_robots, robots_from_response
from crawler.sitemaps import parse_sitemap
from crawler.stats import Stats
from crawler.targeting import make_target
from crawler.traps import TrapGuard
from crawler.urlnorm import normalize, same_site, template


# ---------------------------------------------------------------- robots.txt
ROBOTS = """
User-agent: Googlebot
Disallow: /

User-agent: *
User-agent: OtherBot
Disallow: /private
Allow: /private/public
Disallow: /*.json$
Disallow: /search?*q=
Crawl-delay: 2
Sitemap: https://example.com/sitemap.xml
"""


def test_robots_longest_match_and_wildcards():
    r = parse_robots(ROBOTS, "ZyCrawler")
    assert r.crawl_delay == 2
    assert r.sitemaps == ["https://example.com/sitemap.xml"]
    assert not r.allowed("https://example.com/private/x")
    assert r.allowed("https://example.com/private/public/page")    # longer Allow wins
    assert not r.allowed("https://example.com/data/file.json")
    assert r.allowed("https://example.com/data/file.json?x=1")     # $ anchors the end
    assert not r.allowed("https://example.com/search?lang=en&q=shoes")
    assert r.allowed("https://example.com/search?lang=en")
    assert r.allowed("https://example.com/")


def test_robots_specific_group_beats_star():
    r = parse_robots(ROBOTS, "googlebot")
    assert not r.allowed("https://example.com/anything")


def test_robots_tie_goes_to_allow():
    r = parse_robots("User-agent: *\nDisallow: /a\nAllow: /a\n", "x")
    assert r.allowed("https://e.com/a")


def test_robots_status_handling():
    assert robots_from_response(404, "", "x").allowed("https://e.com/x")
    assert not robots_from_response(503, "", "x").allowed("https://e.com/x")
    assert not robots_from_response(None, "", "x").allowed("https://e.com/x")


# --------------------------------------------------------- URL normalisation
@pytest.mark.parametrize("raw,expected", [
    ("HTTPS://Example.COM:443/a/../b/./c?b=2&a=1#frag", "https://example.com/b/c?a=1&b=2"),
    ("http://example.com:80", "http://example.com/"),
    ("https://example.com/p?utm_source=x&id=3&fbclid=y", "https://example.com/p?id=3"),
    ("https://example.com/p;jsessionid=ABC123?x=1", "https://example.com/p?x=1"),
    ("https://example.com/p?sid=abc&page=2", "https://example.com/p?page=2"),
    ("https://example.com/p?csrf_token=" + "a" * 32, "https://example.com/p"),
    ("https://example.com/%7Euser/", "https://example.com/~user/"),
    ("mailto:x@y.com", None),
    ("javascript:void(0)", None),
])
def test_normalize(raw, expected):
    assert normalize(raw) == expected


def test_normalize_relative_and_same_site():
    assert normalize("../x", "https://e.com/a/b/c") == "https://e.com/a/x"
    assert same_site("https://www.e.com/x", "e.com")
    assert not same_site("https://shop.e.com/x", "e.com")


def test_template():
    assert template("https://e.com/product/17?variant=red") == "/product/{n}?variant={v}"
    assert template("https://e.com/blog/2026-01-02/post") == "/blog/{date}/post"
    assert template("https://e.com/catalogue/book-title_123/index.html") == "/catalogue/{slug}_{n}/index.html"


# ------------------------------------------------------------ block detection
def html(title, body=""):
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>".encode()


def test_block_200_with_block_title():
    v = detect_block(200, {}, html("You've been blocked"), "https://e.com/p", requested_url="https://e.com/p")
    assert v.blocked


def test_cloudflare_challenge_503():
    body = html("Just a moment...", "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate'></script>")
    assert detect_block(503, {"server": "cloudflare"}, body, "https://e.com/").blocked


def test_plain_503_is_not_a_block():
    assert not detect_block(503, {}, b"Service Unavailable", "https://e.com/").blocked


def test_403_is_a_block():
    assert detect_block(403, {}, b"nope", "https://e.com/").blocked


def test_redirect_to_block_url():
    v = detect_block(200, {}, html("Hi"), "https://e.com/blocked", requested_url="https://e.com/p")
    assert v.blocked and v.reason == "block_url"


def test_legit_page_mentioning_captcha_is_not_blocked():
    body = html("How CAPTCHAs work - blog", "<p>" + "Long article about captcha design. " * 3000 + "</p>")
    assert not detect_block(200, {}, body, "https://e.com/blog/captcha", requested_url="https://e.com/blog/captcha").blocked


def test_page_named_challenge_needs_evidence():
    url = "https://e.com/challenge/"
    assert not detect_block(200, {}, html("Weekly coding challenge", "<p>" + "x " * 100 + "</p>"), url, requested_url=url).blocked


def test_datadome_header():
    assert detect_block(403, {"x-datadome": "protected"}, b"", "https://e.com/").blocked


# ------------------------------------------------------------- Retry-After
def test_retry_after():
    assert parse_retry_after("120") == 120
    now = time.time()
    date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(now + 30))
    assert 25 <= parse_retry_after(date, now) <= 31
    assert parse_retry_after("garbage") is None


# ------------------------------------------------------------------ sitemaps
def test_sitemaps():
    idx = b"<sitemapindex xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'><sitemap><loc> https://e.com/a.xml </loc></sitemap></sitemapindex>"
    assert parse_sitemap(idx).children == ["https://e.com/a.xml"]
    urlset = b"<?xml version='1.0'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'><url><loc>https://e.com/1</loc></url></urlset>"
    assert parse_sitemap(gzip.compress(urlset)).urls == ["https://e.com/1"]
    assert parse_sitemap(b"https://e.com/x\nhttps://e.com/y\n").urls == ["https://e.com/x", "https://e.com/y"]
    assert parse_sitemap(b"<html>not a sitemap").kind == "unknown"


# ---------------------------------------------------------------- escalation
def test_escalation_memory_and_probe_down():
    rungs = [("HTTP", "NONE"), ("BROWSER_LIKE_HTTP", "NONE"), ("HEADLESS_BROWSER", "NONE")]
    e = Escalation(rungs, probe_down_every=3, host_escalate_after=2)
    assert e.start("/a/{n}") == 0
    e.record_success("/a/{n}", 1)
    assert e.start("/a/{n}") == 1           # remembers what worked
    assert e.start("/new") == 0             # one template is not the whole host
    e.record_success("/b/{n}", 1)
    assert e.start("/new") == 1             # two templates needed rung 1: host floor
    e.record_success("/a/{n}", 1)
    e.record_success("/a/{n}", 1)
    assert e.start("/a/{n}") == 0           # 3 wins: one cheap probe
    assert e.start("/a/{n}") == 1           # ...and only one
    e.mark_unavailable("HEADLESS_BROWSER")
    assert e.next(1) is None


def test_ladder_skips_unconfigured_proxies():
    cfg = Config()
    assert all(p == "NONE" for _, p in cfg.rungs())
    cfg.proxies["DATACENTER"] = ProxyPool("DATACENTER", ["http://p:1"], 1.0)
    assert ("BROWSER_LIKE_HTTP", "DATACENTER") in cfg.rungs()


def test_config_env_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("PX", "secret")
    f = tmp_path / "c.toml"
    f.write_text('[proxies.RESIDENTIAL]\nurls=["http://u:${PX}@h:1"]\nprice_per_gb=4\n')
    cfg = load_config(f)
    assert cfg.proxies["RESIDENTIAL"].urls == ["http://u:secret@h:1"]
    assert cfg.price("RESIDENTIAL") == 4


# --------------------------------------------------------------------- traps
def test_static_traps():
    t = TrapGuard(Config())
    assert t.static_reason("https://e.com/a/b/a/b/a/b/") == "repeating_path"
    assert t.static_reason("https://e.com/cal?month=2087-01") == "calendar_out_of_range"
    assert t.static_reason("https://e.com/events/1999/03/") == "calendar_out_of_range"
    assert t.static_reason("https://e.com/x/" + "y/" * 30) == "path_too_deep"
    assert t.static_reason("https://e.com/product/2026") is None


def test_dynamic_trap_detection_spares_sitemap_urls():
    t = TrapGuard(Config(trap_window=4, trap_same_ratio=0.75))
    for _ in range(4):
        t.observe("/cal?m={v}", "same-skeleton", trusted=False)
    assert t.template_reason("/cal?m={v}", trusted=False) == "no_new_content"
    assert t.template_reason("/cal?m={v}", trusted=True) is None


# ---------------------------------------------------------------------- cost
def test_cost_estimate():
    s = Stats()
    s.add("HTTP", "NONE", 1_000_000)
    s.add("BROWSER_LIKE_HTTP", "RESIDENTIAL", 500_000_000)
    b = s.breakdown({"NONE": 0, "RESIDENTIAL": 4.0})
    assert b["estimated_proxy_cost_usd"] == pytest.approx(2.0)
    assert b["by_fetch_method"]["HTTP"]["requests"] == 1
    assert b["total_bytes"] == 501_000_000


# ----------------------------------------------------------------- targeting
def test_target_preset():
    t = make_target("products")
    assert t.is_target("https://web-scraping.dev/product/3")
    assert not t.is_target("https://web-scraping.dev/product/3?variant=red")
    assert t.is_target("https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html")
    assert not t.is_target("https://books.toscrape.com/catalogue/category/books/travel_2/index.html")
    assert t.is_hub("https://web-scraping.dev/products?page=2")
    assert not t.is_hub("https://web-scraping.dev/products?category=apparel")
    assert not t.is_hub("https://web-scraping.dev/reviews")
