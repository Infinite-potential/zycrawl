# ZyCrawler

A crawler that downloads every page of a website politely, recognises blocks, and
pays for stronger fetch methods and proxies only when a page actually needs them.
It is plain code: no LLM or agent takes part in the crawl.

## Setup

Python 3.10+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium     # optional: enables the headless-browser rung
```

Without Playwright the crawler still runs; the `HEADLESS_BROWSER` rungs are skipped.

## Run

```bash
python crawl.py --start-url https://web-scraping.dev --out ./output
```

Options:

| Flag | Meaning |
|---|---|
| `--config FILE` | TOML config (default `config.toml`) |
| `--only products` | targeted mode: save only product pages (see below) |
| `--only-pattern REGEX` / `--hub-pattern REGEX` | targeted mode for any kind of page |
| `--max-pages N` | stop after N saved pages |
| `-v` | debug logging |

**Resume:** run the same command again with the same `--out`. Saved pages are never
downloaded again; the crawl continues from its last checkpoint. Ctrl-C stops cleanly
after in-flight requests finish.

**Runtime on web-scraping.dev:** its robots.txt sets `Crawl-delay: 2`, and its sitemap
index lists about 5,000 extra URLs (50 child sitemaps of ~101 URLs each). At one request
every 2 seconds, a full crawl takes roughly 3 hours. That is the price of obeying the
delay; the crawler does not shorten it.

## Output

```
output/
  pages/            raw HTML of every unique page, one file each (named from the canonical URL)
  manifest.jsonl    one line per URL touched
  report.json       run totals, cost estimate, what the crawler learned
  state.json        checkpoint for resuming (frontier, learned escalation rungs, counters)
```

`manifest.jsonl` fields: `url`, `final_url`, `canonical_url`, `status`, `outcome`
(SAVED, DUPLICATE, BLOCKED, DISALLOWED, TRAP_SKIPPED, FAILED), `fetch_method`, `proxy_type`,
`attempts`, `bytes` (wire bytes, retries included), `content_hash` (SHA-256 of the saved
bytes), `fetched_at`. Extra fields: `reason` (why it was blocked, skipped or failed),
`dup_of`, `file`, `template`, `source` (start, sitemap, link, resume), `depth`.

`report.json` has the required totals (URLs found, pages saved, duplicates, blocked,
disallowed, failed, total requests, total bytes, time taken, requests and bytes by fetch
method and by proxy type, estimated proxy cost). It also includes requests and bytes per
saved page, robots/sitemap overhead, the escalation rung learned for each URL template,
templates detected as traps, and query parameters learned to be duplicates. Totals cover
the whole job across resumed runs.

## Config

`config.toml` (all keys optional; defaults live in `crawler/config.py`):

```toml
[crawl]
min_delay = 1.0          # seconds between requests; robots Crawl-delay wins if larger
concurrency = 2          # forced to 1 when robots.txt sets a Crawl-delay
max_retries = 3          # per rung, for 5xx/network errors, exponential backoff

[escalation]
ladder = ["HTTP:NONE", "BROWSER_LIKE_HTTP:NONE", "HEADLESS_BROWSER:NONE",
          "BROWSER_LIKE_HTTP:DATACENTER", "HEADLESS_BROWSER:DATACENTER",
          "BROWSER_LIKE_HTTP:RESIDENTIAL", "HEADLESS_BROWSER:RESIDENTIAL",
          "BROWSER_LIKE_HTTP:MOBILE", "HEADLESS_BROWSER:MOBILE"]

[proxies.RESIDENTIAL]
urls = ["http://${RES_USER}:${RES_PASS}@gate.example.com:7777"]   # ${VAR} read from env
price_per_gb = 3.50
```

Rungs whose proxy type has no URLs are skipped, so the same config works with or without
proxies. Several URLs per type are used round-robin. Proxies come only from this file;
`HTTP(S)_PROXY` environment variables are ignored so cost accounting stays correct.

## How it works

```
crawl.py                 CLI
crawler/engine.py        the crawl loop: fetch policy, dedupe, records, resume
crawler/frontier.py      thread-safe priority queue (+ parked URLs for long Retry-After)
crawler/robots.py        RFC 9309 robots.txt (longest match, * and $, 4xx/5xx rules)
crawler/sitemaps.py      urlset, sitemap index, gzip, plain-text sitemaps
crawler/urlnorm.py       URL normalisation and URL templates (/product/{n})
crawler/fetchers.py      HTTP, BROWSER_LIKE_HTTP (curl_cffi), HEADLESS_BROWSER (Playwright)
crawler/blocks.py        block and challenge detection (incl. status-200 blocks)
crawler/escalation.py    the ladder and per-template / per-host memory
crawler/politeness.py    pacing, auto-throttle, Retry-After
crawler/traps.py         static and novelty-based trap detection
crawler/html_tools.py    links, canonical, meta robots, content fingerprints
crawler/store.py         output files, crash-safe writes, manifest
crawler/stats.py         request/byte counters and cost
crawler/targeting.py     --only mode
```

For each URL:

1. **Before any request:** static trap checks, robots.txt, the template's trap status, and
   whether a learned duplicate parameter makes the fetch pointless.
2. **Fetch policy** (`Crawler.fetch_with_policy`): start on the rung remembered for the
   URL's template; wait for the host pacer; follow redirects one hop at a time (each hop
   checked against robots.txt, the host and a loop set); on 429 honour Retry-After
   host-wide; on block move up one rung; on 5xx or network errors back off and retry, up
   to a cap; never retry 4xx.
3. **After a success:** parse links, canonical and meta robots; detect duplicates by
   canonical URL and by visible-text hash; save the page; feed the trap detector; queue
   new links.

**Discovery.** robots.txt sitemaps (or `/sitemap.xml`), sitemap indexes (recursively),
gzipped and text sitemaps, then links (`a`, `area`, `link rel=next/prev`, frames) honouring
`<base href>`. Only the start URL's host is crawled (`www.` is treated as the same host).
Links to binary files (images, PDFs, archives, scripts) are not followed, and responses that
turn out not to be HTML are not downloaded past their headers. The crawl stops when the
frontier is empty.

**Duplicates.** URL normalisation (case, default ports, dot segments, percent-encoding,
sorted query, no fragment) and removal of tracking and session parameters (`utm_*`,
`gclid`, `sid`, `jsessionid`, token-like values). After fetching: the page's
`rel=canonical` (or `og:url`), then a hash of its visible text, which ignores CSRF tokens,
nonces and markup changes. If a query parameter keeps producing pages whose canonical is
the URL without it (e.g. `?variant=` on web-scraping.dev product pages), after 3 such pages
the parameter is learned as noise and later URLs with it are marked DUPLICATE without
being fetched.

**Traps.** Redirect loops (hop set), session IDs (normalised away), endless calendars (dates
more than 3 years from today), repeating paths (`/a/b/a/b/a/b`), very long or deep URLs,
too many query parameters, and a novelty check: if 75% of the last 8 pages of a URL
template have the same text with digits removed, that template is generating no new
content and the rest of it is skipped. Sitemap URLs are exempt from the novelty check,
since the site itself says they are real pages.

## Targeted mode (bonus)

```bash
python crawl.py --start-url https://web-scraping.dev --out ./products --only products
```

`products` is a preset: target pages are `/product(s)/<id>` with no query string (plus
books.toscrape.com's `/catalogue/<slug>_<n>/index.html`), and hubs are listing pages
(`/products`, `/shop`, `/catalogue/category/...`, `?page=N`). Other kinds work with
`--only-pattern` and `--hub-pattern`.

How it finds targets cheaply:

1. **Sitemaps first.** One request per sitemap file can list every target. On
   web-scraping.dev, `sitemap.xml` lists all product pages.
2. **Sitemap pruning.** In a sitemap index, children with the same name pattern are
   sampled. After 2 children of a pattern contain no targets, the rest are skipped. On
   web-scraping.dev the index's 50 `sitemap-N.xml` files list only `/sitemap-page/...`
   URLs, so after 2 probes the other 48 should be skipped (`report.json` shows the count).
3. **Free links.** Product pages link to related products. Those pages are fetched anyway,
   so their links cost nothing.
4. **Hubs only as a completeness check.** The home page and listing pages are fetched only
   to catch targets the sitemap missed, and are not saved. Once 2 pages of a hub template
   add no new targets, that template stops.
5. **Nothing else is requested.** Variants (`?variant=`), category filters, reviews,
   login, cart and similar pages are never fetched.

On the local mock site (6 products, a sitemap index, listing pages and every trap), the
targeted crawl uses 13 requests: 4 for robots and sitemaps, 6 product pages and 3 hub
pages. The full crawl of the same site uses 62. `report.json` lists the hub pages fetched,
pruned hub templates and skipped sitemaps.

## Tests

```bash
python -m pytest -q
```

`tests/mocksite.py` is a local website that reproduces what breaks crawlers: robots
rules with `Allow$`, a sitemap index with a gzipped child, a page that returns a 200
block page to non-browsers, a redirect to `/blocked`, a JS challenge (cookie set by
script), a page reachable only through a proxy, 429 with Retry-After, a page that fails
twice with 500, a redirect loop, session IDs in links, an endless calendar, endless empty
pagination, a relative-link path bug, duplicate pages, variant URLs with canonical tags,
nofollow, a PDF and an off-site link. A tiny forward proxy is included for testing the
proxy rungs and cost accounting.

The suite (37 tests) covers robots.txt matching, URL normalisation and templates, block
detection (including false positives), Retry-After, sitemaps, escalation memory and
probing down, trap detection, cost arithmetic, targeted-mode patterns, and end-to-end runs:
a full crawl, resume without re-downloading, resume after a partial crawl, targeted mode,
and escalation to a proxy with its cost.

Try it offline:

```bash
python tests/mocksite.py 8765 &
python crawl.py --start-url http://127.0.0.1:8765/ --out ./mock-out --config tests/test_config.toml
```

---

## Design note

### 1. How do websites tell bots from people? Which checks does this crawler handle?

Detection works in layers, from cheap and passive to expensive and active:

- **Network and IP.** Datacenter address ranges (by ASN), IP reputation, and how many
  requests one IP makes and how fast. Most bot traffic comes from cloud providers, so a
  datacenter IP alone raises suspicion.
- **TLS fingerprint.** The ClientHello (cipher suites, extensions, their order, ALPN) is
  hashed into JA3/JA4. Python `requests` produces a fingerprint no browser has, and a
  Chrome User-Agent on a non-Chrome TLS fingerprint is a giveaway.
- **HTTP/2 fingerprint.** SETTINGS values, window updates, pseudo-header order and header
  order differ between Chrome, Firefox and HTTP libraries (Akamai's passive fingerprint).
- **Header consistency.** `sec-ch-ua` matching the User-Agent, `Sec-Fetch-*`,
  `Accept-Language`, Referer, cookie handling.
- **JavaScript challenges.** Scripts check `navigator.webdriver`, canvas, WebGL, fonts,
  timing, and set a clearance cookie (Cloudflare managed challenge/Turnstile, DataDome's
  device check). Clients that cannot run JS never get the cookie.
- **Behaviour.** Mouse and scroll events, dwell time, navigation order, never loading
  images or CSS, hitting honeypot links or URLs in strict sequence.

What this crawler handles:

| Signal | How |
|---|---|
| Request rate | Host pacer: robots Crawl-delay, a minimum delay, one request at a time when a delay is set, auto-throttle that backs off on 429/503/blocks/slow responses, Retry-After applied host-wide |
| TLS and HTTP/2 fingerprint | `BROWSER_LIKE_HTTP` uses curl_cffi, which reproduces Chrome's real TLS and HTTP/2 handshake |
| Header consistency | Chrome's header set in Chrome's order, a matching `sec-ch-ua`, Referer from the linking page, `Sec-Fetch-Site` set accordingly |
| Cookies | A persistent cookie jar per proxy type (cookies are tied to the IP that earned them) |
| JS challenges | `HEADLESS_BROWSER` (Playwright Chromium) runs the challenge and waits up to 12 s for it to clear; a JS challenge seen on a non-browser rung jumps straight to the next browser rung |
| IP reputation | Datacenter, residential and mobile proxy rungs from config |

Not handled, on purpose or for now: behavioural biometrics (no fake mouse movement),
headless fingerprint hardening (`navigator.webdriver` stays true), and CAPTCHAs. The
crawler does not solve CAPTCHAs. A CAPTCHA is a site explicitly asking for a human, so
that page is recorded as BLOCKED.

### 2. What options exist to avoid getting blocked, and why this design?

Options, roughly from cheapest to most expensive:

1. **Be polite.** Slow down, respect robots.txt, back off on 429. Free, and it prevents
   most rate-based blocks before they happen.
2. **Look like a browser at the protocol level** (TLS/HTTP2 impersonation, consistent
   headers, cookies). Same cost as plain HTTP.
3. **Run a real browser** for JS challenges. No proxy cost, but 10–50x the CPU and time,
   and many more bytes if assets load (images, fonts and media are blocked here).
4. **Change IP**: datacenter proxies (cheap, often flagged), residential (trusted,
   several dollars per GB), mobile (most trusted, most expensive).
5. **Managed unblocker or scraping APIs.** Easiest, priced per request, and opaque.
6. **Ask.** Many sites offer an API, a feed or a data agreement.

I chose a **ladder with memory** because cost depends on the site, and the crawler cannot
know in advance what a new site needs. Most pages on most sites need only rung 1, so
starting there and climbing only when blocked keeps the average cost close to the cheapest
option. Remembering what worked for each URL template avoids paying the failed cheap
attempt again on every page. Raising the host's starting rung once three templates needed
a higher rung avoids paying it on every new template. Probing one rung down every 50
successes stops a temporary block from keeping the crawl on an expensive rung for good.

Two rules stop the ladder from wasting money. If the same block page comes back from two
different methods, the block is not about how we fetch, so the crawler stops climbing
(for example a page that is itself a block page, like web-scraping.dev's `/blocked`).
And a JS challenge skips the HTTP rungs that cannot solve it.

There is an ethical trade-off. The first rung identifies the crawler honestly in its
User-Agent. Higher rungs present as Chrome, which is a form of disguise. That is fine on
practice sites built for this, and on sites whose robots.txt and terms allow crawling.
It is not a licence to get past a site that has clearly said no, and the crawler never
crosses a robots.txt disallow at any rung.

### 3. What would crawling a 100,000-page site cost?

Assumptions:

- 100,000 unique pages, with about 1.3 requests per saved page (duplicates, redirects,
  retries, robots and sitemaps).
- Compressed HTML about 30 KB plus about 1.5 KB of request and response headers, so
  about 31 KB on the wire per HTTP request. A median full page with all assets is far
  larger: the HTTP Archive Web Almanac 2025 puts the median mobile page at about 2.3 MB,
  which is why the HTTP rungs fetch only the HTML.
- A headless page load with images, fonts and media blocked still fetches scripts and CSS:
  about 400 KB.
- Proxy prices per GB, mid-range for 2026: datacenter $0.60, residential $3.50, mobile
  $8.00 (AIMultiple and vendor price lists put residential at roughly $1–15/GB, so these
  numbers belong in the config).

| Scenario | Traffic | Proxy cost |
|---|---|---|
| Unprotected site, all `HTTP:NONE` | 130k × 31 KB ≈ 4 GB | $0 |
| Home IP banned, browser-like HTTP via residential | 4 GB × $3.50 | ≈ $14 |
| JS challenge everywhere, headless via residential | 130k × 400 KB ≈ 52 GB × $3.50 | ≈ $180 |
| Worst case, headless via mobile | 52 GB × $8 | ≈ $420 |
| Typical mix: 80% free, 20% browser-like via residential | 0.8 GB × $3.50 | ≈ $3 |

The ladder's learning overhead is small. Each URL template pays at most one failed attempt
per rung it climbs, and there are usually tens of templates, not thousands.

Time matters as much as money. At one request per second, 130k requests take 36 hours.
With `Crawl-delay: 2` they take about 72 hours. Without a crawl delay and with
concurrency 4 at 0.25 s spacing, about 9 hours. Headless rungs also need CPU, roughly
1–2 seconds of a core per page, so the JS-challenge scenario needs a few cores for a few
days on top of the proxy bill. Every run writes measured numbers to `report.json`, so
the estimate can be replaced with real data after crawling a sample.

### 4. What would change for a site behind Cloudflare or DataDome?

These services combine everything in question 1: JA4/HTTP2 fingerprints, IP reputation,
a JS sensor that issues a clearance cookie, and per-session behaviour scoring. The changes
I would make:

- **Start higher on the ladder.** Fingerprint checks happen on the first request, so
  `HTTP:NONE` will always fail. Set the starting rung to `BROWSER_LIKE_HTTP` or
  `HEADLESS_BROWSER`. The host floor learns this after three templates, but configuring it
  saves the first failures.
- **Sticky sessions.** The clearance cookie (`cf_clearance`, `datadome`) is tied to the IP
  and the fingerprint that earned it. Use sticky residential sessions so one IP keeps its
  cookie, instead of rotating every request.
- **Solve once, then go cheap.** Pass the challenge in the headless browser, then reuse its
  cookies in `BROWSER_LIKE_HTTP` with the same IP and a matching User-Agent and fingerprint.
  This cuts the headless cost from every page to one page per session. It is not built
  yet; it is the next thing I would add.
- **Harden the headless browser.** Headful Chrome or a patched build, consistent timezone,
  locale and screen size, `navigator.webdriver` hidden.
- **Slower and lower concurrency.** These vendors score request patterns per session.
- **Detect their specific pages.** Already included: `cf-mitigated` and `x-datadome`
  headers, Cloudflare challenge-platform scripts, `captcha-delivery.com`.

Before any of that I would check whether the site offers an API or data access, and
whether its terms allow crawling. If the protection ends in a CAPTCHA, the right answer
is to stop, not to solve it.

### 5. Which rules does the crawler follow to crawl responsibly, and why?

- **robots.txt per RFC 9309,** including the strict cases: an unreachable robots.txt (5xx)
  means crawl nothing, and every redirect hop and every headless navigation is checked, not
  just the first URL. The site owner's stated wishes come first.
- **Crawl-delay and a minimum delay,** with one request at a time when a delay is set. The
  delay is a request about server load and costs us nothing but time.
- **Auto-throttle and Retry-After.** Slow down when the server slows down or returns
  429/503; a Retry-After pauses the whole host, not just one URL. A struggling server
  should not get more traffic.
- **Capped retries with backoff, and no retries for 4xx.** Retrying a 404 only adds load.
- **Honest identity on the first rung.** The default User-Agent names the crawler and
  gives a contact URL.
- **Stay on the start host,** skip binary files, and stop reading non-HTML responses after
  the headers. Fetch only what the task needs.
- **Meta robots and `X-Robots-Tag` nofollow are respected.**
- **No CAPTCHA solving, no logins, no form submissions.**
- **Practice targets only.** Following the brief, this was tested only on a local mock
  site and the two practice sites, not against real sites' protections.

## Experiment: what does ignoring Crawl-delay buy? (not used for the sample run)

`--ignore-crawl-delay` (or `ignore_crawl_delay = true`) drops robots.txt's Crawl-delay
so requests can run in parallel. It is off by default and exists only to measure the
trade-off. Disallow rules, 429 backoff and Retry-After still apply, and `report.json`
records `"crawl_delay_obeyed": false` so such a run can't be mistaken for a polite one.

```bash
python crawl.py --start-url https://web-scraping.dev --out ./fast-noproxy --config experiments/fast_no_proxy.toml
python crawl.py --start-url https://web-scraping.dev --out ./fast-proxies --config experiments/fast_proxies.toml   # add proxy URLs first
python experiments/compare_runs.py ./output ./fast-noproxy ./fast-proxies
```

Proxies do not bypass a Crawl-delay; it is a request, not something the server enforces.
They only matter once the server starts rate-limiting a single IP (429s), which the
comparison shows as `429 responses`.

On the local mock site with a 0.5 s Crawl-delay, ignoring it was about 10x faster
(1.7 vs about 19 requests/s) and saved the same pages; the proxied run also reached a
page that bans the home IP. The gain is pure waiting time, and the cost is the site
owner's explicit request. That is why the submitted run obeys the delay.

## Limitations and next steps

- One host per run. Several hosts would need a pacer per host, which the design supports.
- Cookie handoff from headless to HTTP (question 4) is not built yet.
- Near-duplicates are detected by exact hashes of visible text. SimHash would also catch
  pages that differ by a timestamp.
- Proxy rotation is round-robin. A production version would score proxies and retire
  burned IPs.
- Byte counts for curl_cffi come from libcurl's download size. For headless they come
  from Playwright's request sizes. Both are close to what proxies bill, but not exact.

## AI assistance

The code, tests and documentation were drafted with an AI coding assistant (Claude), as
the brief allows. I reviewed every module, ran the test suite and the sample crawl, and
can explain each design decision.
