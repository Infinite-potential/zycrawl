"""End-to-end tests against the local mock site (tests/mocksite.py)."""
import json
from pathlib import Path

import pytest

from crawler.config import ProxyPool, load_config
from crawler.engine import Crawler
from crawler.targeting import make_target
from tests.mocksite import serve, serve_proxy

CFG = Path(__file__).with_name("test_config.toml")


@pytest.fixture()
def site():
    server, state = serve()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()


def manifest(out):
    return {json.loads(l)["url"].split("/", 3)[-1]: json.loads(l)
            for l in (Path(out) / "manifest.jsonl").read_text().splitlines()}


def run(base, out, cfg=None, target=None):
    return Crawler(base + "/", str(out), cfg or load_config(CFG), target).run()


def test_full_crawl(site, tmp_path):
    base, state = site
    report = run(base, tmp_path)
    m = manifest(tmp_path)
    out = {k: v["outcome"] for k, v in m.items()}

    # discovery: links, sitemap index, gzipped child sitemap
    assert out["only-in-sitemap"] == "SAVED"
    assert all(out[f"product/{i}"] == "SAVED" for i in range(1, 7))
    # politeness: disallowed page recorded, never requested; Allow$ respected
    assert out["private/secret"] == "DISALLOWED"
    assert not any(p.startswith("/private/secret") for p in state.hits)
    assert out["private/ok"] == "SAVED"
    # blocks: 200 block page escalates to browser-like HTTP; so does a redirect to /blocked
    assert m["guarded"]["outcome"] == "SAVED" and m["guarded"]["fetch_method"] == "BROWSER_LIKE_HTTP"
    assert m["to-blocked"]["outcome"] == "SAVED" and m["to-blocked"]["fetch_method"] == "BROWSER_LIKE_HTTP"
    assert state.hits["/to-blocked"] == 2 and state.hits.get("/blocked", 0) <= 1
    # the page that is itself a block page: recorded once, no escalation
    assert m["blocked"]["outcome"] == "BLOCKED" and m["blocked"]["attempts"] == 1
    # same block on every method: stop instead of paying for more rungs
    assert m["proxy-only"]["outcome"] == "BLOCKED" and m["proxy-only"]["attempts"] == 2
    # duplicates: same content, canonical, tracking params
    assert out["dup-b"] == "DUPLICATE" or out["dup-a"] == "DUPLICATE"
    assert "about?utm_source=newsletter" not in out
    assert sum(1 for k in out if k.startswith("product/1?")) <= 3
    assert report["learned_duplicate_params"]
    # traps
    assert m["loop-a"]["outcome"] == "TRAP_SKIPPED" and m["loop-a"]["reason"] == "redirect_loop"
    assert sum(1 for k in out if k.startswith("session")) == 1
    assert sum(1 for k in out if k.startswith("calendar")) < 15
    assert sum(1 for k in out if k.startswith("empty")) < 15
    assert not any("a/b/a/b/a/b" in k for k in out)
    # retries: 429 + Retry-After, flaky 500s, 404 not retried
    assert m["rate"]["outcome"] == "SAVED" and m["rate"]["attempts"] == 2
    assert m["flaky"]["outcome"] == "SAVED" and m["flaky"]["attempts"] == 3
    assert m["gone"]["outcome"] == "FAILED" and m["gone"]["attempts"] == 1
    # nofollow respected, non-HTML and off-site skipped
    assert "should-not-follow" not in out and "file.pdf" not in out
    # outputs
    saved = [v for v in m.values() if v["outcome"] == "SAVED"]
    assert len(list((tmp_path / "pages").glob("*.html"))) == len(saved) == report["pages_saved"]
    assert report["total_requests"] == sum(r["requests"] for r in report["by_fetch_method"].values())
    for rec in m.values():
        assert set(rec) >= {"url", "final_url", "canonical_url", "status", "outcome", "fetch_method",
                            "proxy_type", "attempts", "bytes", "content_hash", "fetched_at"}


def test_resume_does_not_refetch(site, tmp_path):
    base, state = site
    run(base, tmp_path)
    before = dict(state.hits)
    report = run(base, tmp_path)
    again = {p for p, n in state.hits.items() if n > before.get(p, 0)}
    saved = {"/" + k for k, v in manifest(tmp_path).items() if v["outcome"] in ("SAVED", "DUPLICATE")}
    assert not (again & saved)      # no saved page is downloaded again
    # Only robots.txt and pages that were BLOCKED last time (retried on purpose).
    assert again <= {"/robots.txt", "/proxy-only", "/js-challenge"}
    assert report["runs"] == 2


def test_resume_after_interrupt(site, tmp_path):
    base, _ = site
    cfg = load_config(CFG)
    cfg.max_pages = 5                # simulates stopping part-way
    first = run(base, tmp_path, cfg)
    assert first["pages_saved"] == 5 and not first["finished"]
    second = run(base, tmp_path)
    full = run(base, tmp_path / "fresh")
    assert second["pages_saved"] == full["pages_saved"]
    m = manifest(tmp_path)
    assert len({v["canonical_url"] for v in m.values() if v["outcome"] == "SAVED"}) == second["pages_saved"]


def test_targeted_products(site, tmp_path):
    base, state = site
    report = run(base, tmp_path, target=make_target("products"))
    m = manifest(tmp_path)
    assert {k for k, v in m.items() if v["outcome"] == "SAVED"} == {f"product/{i}" for i in range(1, 7)}
    assert not any("variant" in p for p in state.hits)          # never fetched
    assert not any(p.startswith(("/calendar", "/guarded", "/about")) for p in state.hits)
    assert report["total_requests"] <= 6 + 4 + 4                # products + robots/sitemaps + few hubs


def test_proxy_escalation_and_cost(site, tmp_path):
    base, _ = site
    proxy, counter = serve_proxy()
    cfg = load_config(CFG)
    cfg.ladder = ["HTTP:NONE", "HTTP:DATACENTER"]
    cfg.proxies["DATACENTER"] = ProxyPool("DATACENTER", [f"http://127.0.0.1:{proxy.server_address[1]}"], 1000.0)
    report = run(base, tmp_path, cfg)
    proxy.shutdown()
    m = manifest(tmp_path)
    assert m["proxy-only"]["outcome"] == "SAVED" and m["proxy-only"]["proxy_type"] == "DATACENTER"
    assert counter["requests"] >= 1
    dc = report["by_proxy_type"]["DATACENTER"]
    assert report["estimated_proxy_cost_usd"] == pytest.approx(dc["bytes"] / 1e9 * 1000.0, rel=1e-3)
    # cheap rung used for everything that did not need the proxy
    assert report["by_proxy_type"]["NONE"]["requests"] > dc["requests"]
