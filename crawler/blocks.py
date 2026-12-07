"""Recognise block and challenge pages, including ones served with status 200.

Signals, strongest first:
1. A redirect to a URL whose path says block/captcha/challenge.
2. Vendor headers (cf-mitigated: challenge, x-datadome, ...).
3. Vendor markers in the body (Cloudflare challenge script, DataDome captcha host,
   PerimeterX, Incapsula, Akamai reference IDs).
4. The <title> says blocked / access denied / just a moment / captcha.
5. Generic phrases ("unusual traffic", "verify you are human") on a small page.
Status 403 is treated as a block. A 503 is a block only with a challenge signal,
otherwise it is an ordinary server error. 429 is rate limiting, handled separately.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

BLOCK_PATH = re.compile(
    r"/(blocked|block|captcha|challenge|access[-_]?denied|denied|bot[-_]?check|"
    r"are[-_]?you[-_]?human|security[-_]?check|cdn-cgi/challenge-platform)(/|$|\.|\?)", re.I)

TITLE_MARKERS = re.compile(
    r"(just a moment|attention required|access denied|you('|’)ve been blocked|been blocked|"
    r"^blocked|request blocked|captcha|are you a (robot|human)|verify(ing)? you are (a )?human|"
    r"security check|pardon our interruption|request unsuccessful|checking your browser|"
    r"bot detection|too many requests)", re.I)

STRONG_BODY_MARKERS = re.compile(
    r"(cf-chl-|/cdn-cgi/challenge-platform|cf_chl_opt|challenges\.cloudflare\.com/turnstile|"
    r"captcha-delivery\.com|geo\.captcha-delivery|datadome|_Incapsula_Resource|incapsula incident|"
    r"px-captcha|perimeterx|_pxhd|/_sec/cp_challenge|akamai.{0,40}reference|"
    r"errors\.edgesuite\.net|kpsdk|awswaf|aws-waf-token)", re.I)

WEAK_BODY_MARKERS = re.compile(
    r"(unusual (traffic|activity|connection)|automated (queries|requests|access)|"
    r"verify (that )?you are (a )?human|are you a robot|enable javascript and cookies to continue|"
    r"please complete the security check|your (ip|request) (has been|was) blocked|"
    r"access to this page has been denied|we('|’)ve detected)", re.I)

BLOCK_HEADERS = {
    "cf-mitigated": re.compile(r"challenge", re.I),
    "x-datadome": re.compile(r".+"),
    "x-dd-b": re.compile(r".+"),
    "x-px-block": re.compile(r".+"),
    "x-amzn-waf-action": re.compile(r"(block|captcha|challenge)", re.I),
}

_TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.I | re.S)
SMALL_PAGE = 60_000


@dataclass
class BlockVerdict:
    blocked: bool
    reason: str = ""


def looks_like_challenge_title(title: str) -> bool:
    return bool(TITLE_MARKERS.search(title or ""))


def is_block_url(url: str) -> bool:
    return bool(BLOCK_PATH.search(urlsplit(url).path + "?"))


def _title(body: bytes) -> str:
    m = _TITLE.search(body[:200_000])
    return m.group(1).decode("utf-8", "replace").strip() if m else ""


def detect_block(status: int | None, headers: dict[str, str], body: bytes, final_url: str,
                 extra: list[re.Pattern] | None = None, requested_url: str | None = None) -> BlockVerdict:
    """final_url is where the response came from; requested_url is what we asked for.
    Landing on a block-looking URL we did not ask for is a block. A URL we did ask for
    that merely has 'challenge' in its path needs evidence in the page as well."""
    if status is None:
        return BlockVerdict(False)
    redirected = requested_url is not None and final_url != requested_url
    if is_block_url(final_url) and (redirected or requested_url is None):
        return BlockVerdict(True, "block_url")
    for name, pat in BLOCK_HEADERS.items():
        if name in headers and pat.search(headers[name]):
            if status >= 400 or name == "cf-mitigated":
                return BlockVerdict(True, f"header:{name}")
    head = body[:SMALL_PAGE * 2].decode("utf-8", "replace")
    title = _title(body)
    strong = STRONG_BODY_MARKERS.search(head)
    title_hit = TITLE_MARKERS.search(title) if title else None
    weak = WEAK_BODY_MARKERS.search(head)
    small = len(body) < SMALL_PAGE
    for pat in extra or []:
        if pat.search(head):
            return BlockVerdict(True, "custom_pattern")
    if status == 403:
        return BlockVerdict(True, "status_403")
    if status == 503:
        if strong or title_hit or "cf-ray" in headers and small:
            return BlockVerdict(True, "status_503_challenge")
        return BlockVerdict(False)
    if 200 <= status < 300:
        if title_hit and small:
            return BlockVerdict(True, f"title:{title_hit.group(0).lower()}")
        if strong and small:
            return BlockVerdict(True, f"marker:{strong.group(0).lower()}")
        if weak and small and len(body) < 20_000:
            return BlockVerdict(True, f"phrase:{weak.group(0).lower()}")
    return BlockVerdict(False)
