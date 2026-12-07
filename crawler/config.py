"""Load crawler settings from a TOML file.

Everything that changes between runs (delays, retries, the escalation ladder,
proxy URLs and their prices) lives in the config file, not in code.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore

FETCH_METHODS = ("HTTP", "BROWSER_LIKE_HTTP", "HEADLESS_BROWSER")
PROXY_TYPES = ("NONE", "DATACENTER", "RESIDENTIAL", "MOBILE")

DEFAULT_LADDER = [
    "HTTP:NONE",
    "BROWSER_LIKE_HTTP:NONE",
    "HEADLESS_BROWSER:NONE",
    "BROWSER_LIKE_HTTP:DATACENTER",
    "HEADLESS_BROWSER:DATACENTER",
    "BROWSER_LIKE_HTTP:RESIDENTIAL",
    "HEADLESS_BROWSER:RESIDENTIAL",
    "BROWSER_LIKE_HTTP:MOBILE",
    "HEADLESS_BROWSER:MOBILE",
]


@dataclass
class ProxyPool:
    type: str
    urls: list[str] = field(default_factory=list)
    price_per_gb: float = 0.0


@dataclass
class Config:
    # identity / politeness
    user_agent: str = "ZyCrawler/1.0 (+https://github.com/your-name/zycrawl)"
    robots_user_agent: str = "ZyCrawler"
    min_delay: float = 1.0           # floor between requests to one host (s)
    max_delay: float = 60.0          # ceiling the auto-throttle may reach (s)
    concurrency: int = 2             # max requests in flight per host
    # EXPERIMENT ONLY: ignore robots.txt Crawl-delay (Disallow rules still apply).
    # Off by default; reports record when it was on.
    ignore_crawl_delay: bool = False
    timeout: float = 30.0
    max_retries: int = 3             # per rung, for 5xx / network errors
    backoff_base: float = 1.0        # retry n waits backoff_base * 2**n seconds (+ jitter)
    max_429_retries: int = 5
    max_retry_after: float = 300.0   # longer Retry-After => park the URL, don't sleep
    max_redirects: int = 10
    max_pages: int = 200_000         # hard safety stop
    max_page_bytes: int = 10_000_000
    respect_nofollow: bool = True
    # discovery
    use_sitemaps: bool = True
    max_sitemaps: int = 1_000
    # traps
    max_url_length: int = 2_000
    max_path_depth: int = 20
    max_query_params: int = 10
    trap_window: int = 8             # pages per template used for novelty check
    trap_same_ratio: float = 0.75    # share of same-skeleton pages => trap
    max_pages_per_template: int = 50_000
    calendar_years_window: int = 3
    # escalation
    ladder: list[str] = field(default_factory=lambda: list(DEFAULT_LADDER))
    probe_down_every: int = 50       # after N wins on a rung, try one rung cheaper
    host_escalate_after: int = 3     # templates needing rung k => new templates start at k
    headless_block_resources: list[str] = field(
        default_factory=lambda: ["image", "media", "font"])
    impersonate: str = "chrome"
    # proxies
    proxies: dict[str, ProxyPool] = field(default_factory=dict)
    # extra block markers (regex, case-insensitive)
    extra_block_patterns: list[str] = field(default_factory=list)

    def rungs(self) -> list[tuple[str, str]]:
        """The ladder, minus rungs whose proxy type has no URLs configured."""
        out = []
        for item in self.ladder:
            method, _, proxy = item.partition(":")
            method, proxy = method.strip().upper(), (proxy or "NONE").strip().upper()
            if method not in FETCH_METHODS or proxy not in PROXY_TYPES:
                raise ValueError(f"bad ladder entry: {item!r}")
            if proxy != "NONE" and not self.proxies.get(proxy, ProxyPool(proxy)).urls:
                continue
            out.append((method, proxy))
        if not out:
            raise ValueError("escalation ladder is empty after removing unconfigured proxies")
        return out

    def price(self, proxy_type: str) -> float:
        pool = self.proxies.get(proxy_type)
        return pool.price_per_gb if pool else 0.0


_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value: str) -> str:
    """Replace ${VAR} with the environment value, so credentials stay out of git."""
    return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), value)


def load_config(path: str | Path | None) -> Config:
    cfg = Config()
    if not path:
        return cfg
    data = tomllib.loads(Path(path).read_text())
    for section in ("crawl", "discovery", "traps", "escalation"):
        for key, value in data.get(section, {}).items():
            if not hasattr(cfg, key):
                raise ValueError(f"unknown config key [{section}].{key}")
            setattr(cfg, key, value)
    for ptype, spec in data.get("proxies", {}).items():
        ptype = ptype.upper()
        if ptype not in PROXY_TYPES or ptype == "NONE":
            raise ValueError(f"unknown proxy type {ptype}")
        urls = [_expand(u) for u in spec.get("urls", [])]
        cfg.proxies[ptype] = ProxyPool(ptype, [u for u in urls if u],
                                       float(spec.get("price_per_gb", 0.0)))
    cfg.extra_block_patterns = data.get("blocks", {}).get("extra_patterns", [])
    return cfg
