"""Standards-aware page signals: canonical, robots directives and redirects, parsed not grepped.

`parse_head` reads `<link rel="canonical">` and `<meta name="robots|googlebot">` with the stdlib
parser (attribute order, quoting and case do not matter; text in the article body is ignored).
`fetch_signals` follows redirects one hop at a time (max MAX_REDIRECTS), never with credentials, and
records the chain, the X-Robots-Tag header and the final status.
"""

from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import httpx

MAX_REDIRECTS = 5
MAX_HTML_BYTES = 2_000_000
_ROBOTS_META_NAMES = frozenset({"robots", "googlebot"})


class _HeadParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.canonicals: list[str] = []
        self.robots: list[str] = []
        self.in_body = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.lower(): (value or "") for name, value in attrs}
        if tag == "body":
            self.in_body = True
        if tag == "link" and not self.in_body:
            rels = {item.strip().lower() for item in values.get("rel", "").split()}
            if "canonical" in rels and values.get("href"):
                self.canonicals.append(values["href"].strip())
        if tag == "meta" and values.get("name", "").strip().lower() in _ROBOTS_META_NAMES:
            content = values.get("content", "").strip().lower()
            if content:
                self.robots.append(content)


def parse_head(html: str) -> dict[str, Any]:
    parser = _HeadParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: report what was parsed so far
        pass
    return {"canonicals": parser.canonicals, "robots_meta": parser.robots}


def _directives(values: list[str]) -> set[str]:
    out: set[str] = set()
    for value in values:
        for part in value.split(","):
            token = part.strip().lower()
            # "googlebot: noindex" style X-Robots-Tag values carry a user-agent prefix
            if ":" in token and token.split(":", 1)[0].strip() not in {"unavailable_after"}:
                token = token.split(":", 1)[1].strip()
            if token:
                out.add(token)
    return out


@dataclass
class PageSignals:
    url: str
    final_url: str | None = None
    status: int | None = None
    redirects: list[str] = field(default_factory=list)
    canonical: str | None = None
    canonical_count: int = 0
    noindex: bool | None = None
    nofollow: bool | None = None
    x_robots_tag: str | None = None
    content_type: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def fetch_signals(client: httpx.AsyncClient, url: str) -> PageSignals:
    signals = PageSignals(url=url)
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            response = await client.get(current, follow_redirects=False)
            if response.is_redirect and response.headers.get("location"):
                current = urljoin(current, response.headers["location"])
                signals.redirects.append(f"{response.status_code} {current}")
                continue
            signals.final_url = current
            signals.status = response.status_code
            signals.content_type = response.headers.get("content-type", "")[:120]
            header = response.headers.get_list("x-robots-tag")
            signals.x_robots_tag = ", ".join(header)[:500] if header else None
            html = ""
            if "html" in (signals.content_type or ""):
                html = response.content[:MAX_HTML_BYTES].decode(
                    response.encoding or "utf-8", "replace"
                )
            head = parse_head(html) if html else {"canonicals": [], "robots_meta": []}
            canonicals = head["canonicals"]
            signals.canonical_count = len(canonicals)
            signals.canonical = urljoin(current, canonicals[0]) if canonicals else None
            directives = _directives(head["robots_meta"] + header)
            signals.noindex = "noindex" in directives or "none" in directives
            signals.nofollow = "nofollow" in directives or "none" in directives
            return signals
        signals.error = f"more than {MAX_REDIRECTS} redirects"
    except httpx.HTTPError as exc:
        signals.error = f"{type(exc).__name__}: {str(exc)[:200]}"
    return signals
