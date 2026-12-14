"""Canonical identity for sites and URLs.

Every reservation, lease, cooldown and cross-engine claim compares URLs through these helpers, so
`https://www.example.com/a`, `http://example.com/a/` and `https://example.com/a/?utm=x#top` are one
resource. Paths keep their case (WordPress slugs are case-sensitive in the REST API).
"""

import hashlib
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote, urlsplit


def site_key(value: str) -> str:
    """A site_id, hostname or URL as one comparable key: lowercase host without "www."."""
    text = value.strip().lower()
    if "://" in text:
        text = urlsplit(text).hostname or ""
    text = text.split("/", 1)[0].split(":", 1)[0]
    return text[4:] if text.startswith("www.") else text


def site_aliases(sites: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Map registered short IDs and domains to a domain; ambiguous IDs fail closed."""
    candidates: dict[str, set[str]] = {}
    for site in sites:
        domain = site_key(str(site.get("site") or ""))
        if not domain:
            continue
        for alias in (domain, site_key(str(site.get("site_id") or ""))):
            if alias:
                candidates.setdefault(alias, set()).add(domain)
    return {
        alias: next(iter(domains)) if len(domains) == 1 else ""
        for alias, domains in candidates.items()
    }


def canonical_url(url: str) -> str:
    """`host/path/` with scheme, `www.`, query, fragment and default ports removed.

    Raises ValueError for anything that is not an absolute http(s) URL.
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"not an absolute http(s) URL: {url[:200]}")
    host = site_key(parts.hostname)
    path = unquote(parts.path or "/")
    if not path.endswith("/"):
        path += "/"
    return f"{host}{path}"


def canonical_path(url: str) -> str:
    """The canonical path only (`/a/b/`), for comparing a staging copy with its production URL."""
    canonical = canonical_url(url)
    return canonical[canonical.index("/") :]


def same_resource(left: str, right: str) -> bool:
    try:
        return canonical_url(left) == canonical_url(right)
    except ValueError:
        return False


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
