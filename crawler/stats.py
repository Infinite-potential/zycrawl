"""Request/byte accounting and the cost estimate.

Every request is counted under its (fetch method, proxy type). Proxy cost is
bytes through that proxy type x its price per GB from the config. Bytes are wire
bytes (headers + compressed body), which is what proxy vendors bill.
Counters persist in state.json, so a resumed crawl reports the whole job.
"""
from __future__ import annotations

import threading
from collections import Counter

GB = 1_000_000_000


class Stats:
    def __init__(self):
        self.requests: Counter = Counter()      # "METHOD:PROXY" -> n
        self.bytes: Counter = Counter()
        self.overhead_requests = 0              # robots.txt and sitemaps
        self.overhead_bytes = 0
        self.browser_sub_requests = 0
        self.elapsed_before = 0.0               # time spent in earlier runs
        self.runs = 0
        self.rate_limited = 0                   # 429 responses received
        self._lock = threading.Lock()

    def add(self, method: str, proxy: str, nbytes: int, overhead: bool = False, sub: int = 0) -> None:
        key = f"{method}:{proxy}"
        with self._lock:
            self.requests[key] += 1
            self.bytes[key] += nbytes
            self.browser_sub_requests += sub
            if overhead:
                self.overhead_requests += 1
                self.overhead_bytes += nbytes

    def to_dict(self) -> dict:
        return {"requests": dict(self.requests), "bytes": dict(self.bytes),
                "overhead_requests": self.overhead_requests, "overhead_bytes": self.overhead_bytes,
                "browser_sub_requests": self.browser_sub_requests,
                "elapsed_s": self.elapsed_before, "runs": self.runs,
                "rate_limited": self.rate_limited}

    def load(self, d: dict) -> None:
        self.requests.update(d.get("requests", {}))
        self.bytes.update(d.get("bytes", {}))
        self.overhead_requests = d.get("overhead_requests", 0)
        self.overhead_bytes = d.get("overhead_bytes", 0)
        self.browser_sub_requests = d.get("browser_sub_requests", 0)
        self.elapsed_before = d.get("elapsed_s", 0.0)
        self.runs = d.get("runs", 0)
        self.rate_limited = d.get("rate_limited", 0)

    def breakdown(self, prices: dict[str, float]) -> dict:
        by_method: dict[str, dict] = {}
        by_proxy: dict[str, dict] = {}
        combos = {}
        for key in sorted(set(self.requests) | set(self.bytes)):
            method, proxy = key.split(":")
            r, b = self.requests[key], self.bytes[key]
            combos[key] = {"requests": r, "bytes": b}
            for table, k in ((by_method, method), (by_proxy, proxy)):
                row = table.setdefault(k, {"requests": 0, "bytes": 0})
                row["requests"] += r
                row["bytes"] += b
        cost_by_type = {}
        for proxy, row in by_proxy.items():
            price = prices.get(proxy, 0.0)
            row["price_per_gb"] = price
            row["cost_usd"] = round(row["bytes"] / GB * price, 6)
            cost_by_type[proxy] = row["cost_usd"]
        return {
            "by_fetch_method": by_method,
            "by_proxy_type": by_proxy,
            "by_method_and_proxy": combos,
            "estimated_proxy_cost_usd": round(sum(cost_by_type.values()), 6),
            "total_requests": sum(self.requests.values()),
            "total_bytes": sum(self.bytes.values()),
        }
