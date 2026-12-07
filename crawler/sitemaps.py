"""Sitemap parsing (sitemaps.org protocol): <urlset>, <sitemapindex>, gzip, plain text."""
from __future__ import annotations

import gzip
import zlib
from dataclasses import dataclass, field

from lxml import etree


@dataclass
class SitemapDoc:
    kind: str                       # "urlset", "index" or "unknown"
    urls: list[str] = field(default_factory=list)
    children: list[str] = field(default_factory=list)


def _maybe_gunzip(body: bytes) -> bytes:
    if body[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(body)
        except (OSError, EOFError, zlib.error):
            return b""
    return body


def parse_sitemap(body: bytes) -> SitemapDoc:
    body = _maybe_gunzip(body)
    stripped = body.lstrip()
    if not stripped.startswith(b"<"):
        # Plain-text sitemap: one URL per line.
        lines = [ln.strip() for ln in body.decode("utf-8", "replace").splitlines()]
        return SitemapDoc("urlset", [ln for ln in lines if ln.startswith(("http://", "https://"))])
    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(stripped, parser)
    except etree.XMLSyntaxError:
        return SitemapDoc("unknown")
    if root is None:
        return SitemapDoc("unknown")
    tag = etree.QName(root).localname.lower()
    locs = [
        (el.text or "").strip()
        for el in root.iter()
        if isinstance(el.tag, str) and etree.QName(el).localname.lower() == "loc"
    ]
    locs = [u for u in locs if u]
    if tag == "sitemapindex":
        return SitemapDoc("index", children=locs)
    if tag == "urlset":
        return SitemapDoc("urlset", urls=locs)
    return SitemapDoc("unknown")
