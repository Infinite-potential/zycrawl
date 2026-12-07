"""URL normalisation and URL templates.

normalize() turns the many spellings of one URL into one string, so the crawler
never fetches the same page twice just because a link was written differently.
template() collapses URLs that differ only by IDs into one pattern, e.g.
/product/17?variant=red -> /product/{n}?variant={v}. Templates are the unit the
crawler learns about (which fetch method works, which ones are traps).
"""
from __future__ import annotations

import posixpath
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

# Query parameters that never change page content: tracking and session IDs.
DROP_PARAMS = re.compile(
    r"^(utm_[a-z_]+|gclid|fbclid|msclkid|dclid|yclid|mc_cid|mc_eid|_ga|_gl|"
    r"ref_src|igshid|sessionid|session_id|sid|phpsessid|jsessionid|aspsessionid\w*|"
    r"cfid|cftoken|zenid|oscsid|s_kwcid)$",
    re.I,
)
# ;jsessionid=... style path parameters
PATH_SESSION = re.compile(r";(jsessionid|phpsessid|sid|sessionid)=[^/?#]*", re.I)
# A value that looks like a random token (session or CSRF), not a real choice.
TOKENISH = re.compile(r"^[A-Za-z0-9_\-]{24,}$")
TOKEN_KEYS = re.compile(r"(sess|token|csrf|nonce|auth|state)", re.I)

SKIP_EXTENSIONS = re.compile(
    r"\.(jpe?g|png|gif|webp|avif|svg|ico|bmp|tiff?|mp[34]|m4[av]|webm|mov|avi|wav|ogg|"
    r"flac|pdf|zip|gz|tgz|bz2|xz|7z|rar|tar|exe|dmg|msi|apk|iso|bin|woff2?|ttf|otf|eot|"
    r"css|js|mjs|map|json|csv|xlsx?|docx?|pptx?|rss|atom)$",
    re.I,
)

_SAFE_PATH = "/:@!$&'()*+,;=-._~%"


def _clean_path(path: str) -> str:
    path = PATH_SESSION.sub("", path)
    # Re-encode consistently: decode then quote, keeping reserved chars.
    path = quote(unquote(path), safe=_SAFE_PATH)
    if not path:
        return "/"
    trailing = path.endswith("/")
    norm = posixpath.normpath(path)
    if norm == ".":
        norm = "/"
    if not norm.startswith("/"):
        norm = "/" + norm
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    if trailing and not norm.endswith("/"):
        norm += "/"
    return norm


def normalize(url: str, base: str | None = None, ignore_params: frozenset[str] = frozenset()) -> str | None:
    """Return the canonical spelling of url, or None if it is not crawlable http(s)."""
    url = url.strip()
    if base:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    netloc = host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if DROP_PARAMS.match(key) or key in ignore_params:
            continue
        if TOKEN_KEYS.search(key) and TOKENISH.match(value):
            continue
        query.append((key, value))
    query.sort()
    return urlunsplit((scheme, netloc, _clean_path(parts.path), urlencode(query), ""))


def host_of(url: str) -> str:
    parts = urlsplit(url)
    return (parts.hostname or "").lower()


def same_site(url: str, host: str) -> bool:
    """Stay on the start URL's host. www.example.com and example.com count as one."""
    h = host_of(url)
    strip = lambda x: x[4:] if x.startswith("www.") else x  # noqa: E731
    return strip(h) == strip(host)


def looks_like_file(url: str) -> bool:
    return bool(SKIP_EXTENSIONS.search(urlsplit(url).path))


_NUM = re.compile(r"^\d+$")
_HEXID = re.compile(r"^(?=.*\d)[0-9a-f]{8,}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
_SLUG_ID = re.compile(r"^(.*?)([_-])\d+(\.\w+)?$")


def _seg_template(seg: str) -> str:
    if _NUM.match(seg):
        return "{n}"
    if _DATE.match(seg):
        return "{date}"
    if _HEXID.match(seg):
        return "{id}"
    m = _SLUG_ID.match(seg)
    if m and len(seg) > 3:
        return "{slug}" + m.group(2) + "{n}" + (m.group(3) or "")
    return seg


def template(url: str) -> str:
    """Pattern for a URL: path IDs become placeholders, query values become {v}."""
    parts = urlsplit(url)
    segs = [_seg_template(s) for s in parts.path.split("/")]
    keys = sorted({k for k, _ in parse_qsl(parts.query, keep_blank_values=True)})
    q = "&".join(f"{k}={{v}}" for k in keys)
    return "/".join(segs) + (f"?{q}" if q else "")


def strip_params(url: str, params: set[str]) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def query_keys(url: str) -> set[str]:
    return {k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}
