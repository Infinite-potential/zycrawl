"""HTML parsing: links, canonical URL, meta robots, and content fingerprints.

Two fingerprints per page:
- text_hash: hash of the visible text (scripts, styles and markup removed, whitespace
  collapsed). Pages that differ only in CSRF tokens, nonces, ad slots or attribute
  order get the same hash, so they are caught as duplicates.
- skeleton: the same text with all digits removed. Used by the trap detector:
  page 731 and page 732 of an empty calendar have the same skeleton.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from lxml import etree, html

_WS = re.compile(r"\s+")
_DIGITS = re.compile(r"\d+")
_DROP = {"script", "style", "noscript", "template", "svg"}


@dataclass
class PageInfo:
    links: list[str] = field(default_factory=list)
    canonical: str | None = None
    noindex: bool = False
    nofollow: bool = False
    title: str = ""
    text_hash: str = ""
    skeleton: str = ""
    base: str = ""


def _sha(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hashlib.sha256(data).hexdigest()


def parse_page(body: bytes, url: str) -> PageInfo:
    info = PageInfo()
    try:
        doc = html.document_fromstring(body)
    except (etree.ParserError, ValueError):
        info.text_hash = info.skeleton = _sha(body)
        info.base = url
        return info
    base = doc.find(".//base[@href]")
    base_url = base.get("href") if base is not None else url

    for meta in doc.iter("meta"):
        name = (meta.get("name") or "").lower()
        if name in ("robots", "zycrawler"):
            content = (meta.get("content") or "").lower()
            info.noindex |= "noindex" in content or "none" in content
            info.nofollow |= "nofollow" in content or "none" in content
    canon = doc.find(".//link[@rel='canonical']")
    if canon is not None and canon.get("href"):
        info.canonical = canon.get("href").strip()
    else:
        og = doc.find(".//meta[@property='og:url']")
        if og is not None and og.get("content"):
            info.canonical = og.get("content").strip()

    links: list[str] = []
    for el in doc.iter("a", "area", "link", "iframe", "frame"):
        if el.tag == "link":
            rel = (el.get("rel") or "").lower()
            if not any(r in rel.split() for r in ("next", "prev", "alternate")):
                continue
            if el.get("hreflang") is None and "alternate" in rel:
                continue
        href = el.get("href") if el.tag in ("a", "area", "link") else el.get("src")
        if href:
            href = href.strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
                links.append(href)
    info.links = links
    info.base = base_url

    title_el = doc.find(".//title")
    info.title = _WS.sub(" ", title_el.text_content()).strip() if title_el is not None else ""
    for bad in list(doc.iter(*_DROP)):
        bad.drop_tree()
    text = _WS.sub(" ", doc.text_content()).strip()
    if len(text) < 40:
        # Script-only shell: visible text is not distinctive, fall back to raw bytes.
        info.text_hash = _sha(body)
        info.skeleton = _sha(_DIGITS.sub("", body.decode("utf-8", "replace")))
    else:
        info.text_hash = _sha(info.title + "\n" + text)
        info.skeleton = _sha(_DIGITS.sub("", info.title + "\n" + text))
    return info
