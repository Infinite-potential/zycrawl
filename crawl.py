#!/usr/bin/env python3
"""Polite, cost-aware website crawler.

    python crawl.py --start-url https://web-scraping.dev --out ./output
    python crawl.py --start-url https://web-scraping.dev --out ./products --only products
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from crawler.config import load_config
from crawler.engine import Crawler
from crawler.targeting import make_target


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start-url", required=True, help="where to start; the crawl stays on this host")
    ap.add_argument("--out", required=True, help="output folder (re-run with the same folder to resume)")
    ap.add_argument("--config", default="config.toml", help="TOML config (default: config.toml if present)")
    ap.add_argument("--only", help="targeted mode: download one kind of page, e.g. 'products'")
    ap.add_argument("--only-pattern", help="regex on the URL path for target pages (overrides preset)")
    ap.add_argument("--hub-pattern", help="regex on the URL path for listing pages that link to targets")
    ap.add_argument("--max-pages", type=int, help="stop after saving this many pages")
    ap.add_argument("--ignore-crawl-delay", action="store_true",
                    help="EXPERIMENT ONLY: ignore robots.txt Crawl-delay (Disallow rules still obeyed)")
    ap.add_argument("--concurrency", type=int, help="override [crawl].concurrency")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(threadName)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    import os
    cfg_path = args.config if os.path.exists(args.config) else None
    if args.config != "config.toml" and cfg_path is None:
        print(f"config file not found: {args.config}", file=sys.stderr)
        return 2
    cfg = load_config(cfg_path)
    if args.max_pages:
        cfg.max_pages = args.max_pages
    if args.ignore_crawl_delay:
        cfg.ignore_crawl_delay = True
    if args.concurrency:
        cfg.concurrency = args.concurrency
    target = None
    if args.only or args.only_pattern:
        target = make_target(args.only or "custom", args.only_pattern, args.hub_pattern)

    report = Crawler(args.start_url, args.out, cfg, target).run()
    keys = ("pages_saved", "duplicates", "blocked", "disallowed", "trap_skipped", "failed",
            "total_requests", "total_bytes", "estimated_proxy_cost_usd", "time_taken_s", "finished")
    print(json.dumps({k: report[k] for k in keys}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
