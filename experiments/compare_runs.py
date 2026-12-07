#!/usr/bin/env python3
"""Compare report.json files from several runs, e.g. polite vs. delay ignored.

    python experiments/compare_runs.py ./output ./fast-noproxy ./fast-proxies
"""
import json
import sys
from pathlib import Path

ROWS = [
    ("finished", lambda r: r.get("finished")),
    ("crawl delay obeyed", lambda r: r.get("politeness", {}).get("crawl_delay_obeyed", True)),
    ("concurrency", lambda r: r.get("politeness", {}).get("concurrency")),
    ("proxy URLs", lambda r: sum(r.get("politeness", {}).get("proxy_urls", {}).values())),
    ("time (min)", lambda r: round(r["time_taken_s"] / 60, 1)),
    ("requests / s", lambda r: r.get("requests_per_second") or round(r["total_requests"] / max(r["time_taken_s"], 1e-9), 2)),
    ("pages saved", lambda r: r["pages_saved"]),
    ("duplicates", lambda r: r["duplicates"]),
    ("blocked", lambda r: r["blocked"]),
    ("failed", lambda r: r["failed"]),
    ("429 responses", lambda r: r.get("rate_limited_responses", "n/a")),
    ("total requests", lambda r: r["total_requests"]),
    ("requests / saved page", lambda r: r["requests_per_saved_page"]),
    ("total MB", lambda r: round(r["total_bytes"] / 1e6, 2)),
    ("proxy cost (USD)", lambda r: r["estimated_proxy_cost_usd"]),
]


def main(paths):
    reports = []
    for p in paths:
        f = Path(p) / "report.json" if Path(p).is_dir() else Path(p)
        reports.append((Path(p).name or p, json.loads(f.read_text())))
    width = max(len(n) for n, _ in ROWS) + 2
    col = max(14, *(len(n) + 2 for n, _ in reports))
    print("".ljust(width) + "".join(n.rjust(col) for n, _ in reports))
    for name, fn in ROWS:
        cells = []
        for _, r in reports:
            try:
                cells.append(str(fn(r)))
            except (KeyError, TypeError):
                cells.append("n/a")
        print(name.ljust(width) + "".join(c.rjust(col) for c in cells))
    base = reports[0][1]
    for n, r in reports[1:]:
        if r["time_taken_s"]:
            print(f"\n{n}: {base['time_taken_s'] / r['time_taken_s']:.1f}x faster than {reports[0][0]}, "
                  f"{r['pages_saved'] - base['pages_saved']:+d} pages saved, "
                  f"{r['blocked'] + r['failed'] - base['blocked'] - base['failed']:+d} blocked/failed, "
                  f"${r['estimated_proxy_cost_usd'] - base['estimated_proxy_cost_usd']:+.4f} proxy cost")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
