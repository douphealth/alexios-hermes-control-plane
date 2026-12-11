"""Deterministic pre-write guard for WordPress title/content mutations.

A mutation is refused before any write when the new value loses something the current value has:
shortcodes, media, Gutenberg block structure, internal links, affiliate links or their tracking IDs,
an affiliate disclosure; or when it adds active content (script, inline handlers, javascript: URLs)
or makes the HTML less balanced than it was. The guard compares before and after, so legacy markup
that was already unbalanced is not blamed on the change.
"""

import re
from collections import Counter
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from alexios_hermes_control_plane.services.identity import site_key

_SHORTCODE = re.compile(r"\[(?!/)([a-zA-Z][\w-]*)(?=[\s\]/])")
_BLOCK_OPEN = re.compile(r"<!--\s+wp:([\w/-]+)(?:\s[^>]*?)?(?<!/)-->")
_BLOCK_CLOSE = re.compile(r"<!--\s+/wp:([\w/-]+)\s+-->")
_DISCLOSURE = re.compile(
    r"as an amazon associate|affiliate (?:link|links|disclosure|commission)|"
    r"(?:we|i) (?:may )?earn (?:a )?(?:small )?commission|paid links?",
    re.IGNORECASE,
)
_ACTIVE = re.compile(r"<script\b|\son[a-z]+\s*=|javascript:", re.IGNORECASE)
_AFFILIATE_HOSTS = ("amazon.", "amzn.to", "amzn.com")
_BALANCED_TAGS = frozenset(
    {
        "a",
        "div",
        "section",
        "article",
        "table",
        "thead",
        "tbody",
        "tr",
        "ul",
        "ol",
        "li",
        "figure",
        "blockquote",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "strong",
        "em",
        "span",
        "iframe",
        "video",
        "details",
        "summary",
    }
)
_MEDIA_TAGS = frozenset({"img", "iframe", "video", "audio", "picture", "embed", "object"})
MAX_TITLE_LENGTH = 200


class _Scanner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.opened: Counter[str] = Counter()
        self.closed: Counter[str] = Counter()
        self.media: Counter[str] = Counter()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BALANCED_TAGS:
            self.opened[tag] += 1
        if tag in _MEDIA_TAGS:
            self.media[tag] += 1
        if tag == "a":
            href = next((value for name, value in attrs if name == "href" and value), None)
            if href:
                self.links.append(href.strip())

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _MEDIA_TAGS:
            self.media[tag] += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _BALANCED_TAGS:
            self.closed[tag] += 1


def _scan(html: str) -> _Scanner:
    scanner = _Scanner()
    try:
        scanner.feed(html)
        scanner.close()
    except Exception:
        pass
    return scanner


def _imbalance(scanner: _Scanner) -> int:
    tags = set(scanner.opened) | set(scanner.closed)
    return sum(abs(scanner.opened[tag] - scanner.closed[tag]) for tag in tags)


def _internal_links(links: list[str], site: str) -> set[str]:
    out: set[str] = set()
    for href in links:
        parts = urlsplit(href)
        if (
            not parts.netloc
            and parts.path.startswith("/")
            or parts.hostname
            and site_key(parts.hostname) == site
        ):
            out.add(parts.path.rstrip("/") or "/")
    return out


def _affiliate(links: list[str]) -> tuple[int, set[str]]:
    count, tags = 0, set()
    for href in links:
        parts = urlsplit(href)
        host = (parts.hostname or "").lower()
        if any(marker in host for marker in _AFFILIATE_HOSTS):
            count += 1
            tags.update(parse_qs(parts.query).get("tag", []))
    return count, tags


def check_title(after: str) -> list[str]:
    problems = []
    if not after.strip():
        problems.append("TITLE_EMPTY")
    if len(after) > MAX_TITLE_LENGTH:
        problems.append("TITLE_TOO_LONG")
    if "<" in after or ">" in after:
        problems.append("TITLE_CONTAINS_MARKUP")
    return problems


def check_content(before: str, after: str, site: str) -> list[str]:
    """Reasons to refuse the change ([] when it preserves everything checked)."""
    problems: list[str] = []
    if not after.strip():
        return ["CONTENT_EMPTY"]
    lost_shortcodes = Counter(_SHORTCODE.findall(before)) - Counter(_SHORTCODE.findall(after))
    if lost_shortcodes:
        problems.append("SHORTCODES_REMOVED:" + ",".join(sorted(lost_shortcodes)))
    lost_blocks = Counter(_BLOCK_OPEN.findall(before)) - Counter(_BLOCK_OPEN.findall(after))
    if lost_blocks:
        problems.append("BLOCKS_REMOVED:" + ",".join(sorted(lost_blocks)))
    before_blocks_ok = len(_BLOCK_OPEN.findall(before)) == len(_BLOCK_CLOSE.findall(before))
    after_blocks_ok = len(_BLOCK_OPEN.findall(after)) == len(_BLOCK_CLOSE.findall(after))
    if before_blocks_ok and not after_blocks_ok:
        problems.append("BLOCK_COMMENTS_UNBALANCED")
    if _DISCLOSURE.search(before) and not _DISCLOSURE.search(after):
        problems.append("AFFILIATE_DISCLOSURE_REMOVED")
    if len(_ACTIVE.findall(after)) > len(_ACTIVE.findall(before)):
        problems.append("ACTIVE_CONTENT_ADDED")
    scan_before, scan_after = _scan(before), _scan(after)
    lost_media = scan_before.media - scan_after.media
    if lost_media:
        problems.append("MEDIA_REMOVED:" + ",".join(sorted(lost_media)))
    if _imbalance(scan_after) > _imbalance(scan_before):
        problems.append("HTML_LESS_BALANCED")
    missing_internal = _internal_links(scan_before.links, site) - _internal_links(
        scan_after.links, site
    )
    if missing_internal:
        problems.append(f"INTERNAL_LINKS_REMOVED:{len(missing_internal)}")
    before_count, before_tags = _affiliate(scan_before.links)
    after_count, after_tags = _affiliate(scan_after.links)
    if after_count < before_count:
        problems.append("AFFILIATE_LINKS_REMOVED")
    if before_tags - after_tags:
        problems.append("AFFILIATE_TRACKING_IDS_CHANGED")
    return problems
