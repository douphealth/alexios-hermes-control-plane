"""Outbound safety for URLs that come from data (sitemaps, page links, redirects, model output).

Every hop of a fetch is checked before it is sent:
* the scheme is http(s), there is no userinfo, and the port is the scheme's default;
* the host is a registered portfolio host (PORTFOLIO_SITES_JSON / the built-in registry, plus the
  WordPress registries' public and base URLs) or an explicitly allowed one;
* every address the host resolves to is globally routable: loopback, private, link-local
  (169.254.0.0/16, cloud metadata), CGNAT, multicast and reserved ranges are refused.
Redirects are followed by hand, each hop re-checked. Public probe clients also use
PinnedPublicTransport: DNS answers are validated immediately before connecting to a numeric
address, with the original Host and TLS server name preserved. Ambient proxies are disabled.
Bodies are streamed and capped: nothing larger than `max_bytes` is held in memory.
"""

import asyncio
import ipaddress
import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import httpx

from alexios_hermes_control_plane.config import Settings

DEFAULT_PORTS = {"http": 80, "https": 443}


class OutboundRefused(Exception):
    def __init__(self, reason: str, url: str) -> None:
        super().__init__(f"{reason}: {url[:200]}")
        self.reason = reason
        self.url = url


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    headers: httpx.Headers
    body: bytes
    truncated: bool = False
    redirects: list[str] = field(default_factory=list)

    def text(self, encoding: str | None = None) -> str:
        try:
            return self.body.decode(encoding or "utf-8", "replace")
        except LookupError:  # an unknown charset label from the page
            return self.body.decode("utf-8", "replace")


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def registered_hosts(settings: Settings, extra: Iterable[str] = ()) -> frozenset[str]:
    """Portfolio hosts (with and without www) plus the WordPress registries' hosts."""
    from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites

    hosts: set[str] = set()
    for site in load_portfolio_sites(settings.portfolio_sites_json):
        for key in ("site", "url", "public_url"):
            value = str(site.get(key) or "")
            host = _host(value if "://" in value else f"https://{value}")
            if host:
                hosts.add(host)
    for raw in (settings.wordpress_sites_json, settings.wordpress_staging_sites_json):
        if not raw:
            continue
        try:
            entries = json.loads(raw)
        except ValueError:
            continue
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                for key in ("base_url", "public_url"):
                    host = _host(str(entry.get(key) or ""))
                    if host:
                        hosts.add(host)
    hosts.update(h.lower() for h in extra)
    expanded = set(hosts)
    for host in hosts:
        expanded.add(host[4:] if host.startswith("www.") else f"www.{host}")
    return frozenset(expanded)


def _blocked_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast or ip.is_reserved


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def system_resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port)
    return sorted({str(info[4][0]) for info in infos})


_resolve: Resolver = system_resolve


def set_resolver(resolver: Resolver) -> None:
    """Tests replace name resolution here."""
    global _resolve
    _resolve = resolver


async def check_url(url: str, allowed_hosts: frozenset[str]) -> None:
    """Raise OutboundRefused unless `url` may be requested at all."""
    parts = urlsplit(url)
    if parts.scheme not in DEFAULT_PORTS:
        raise OutboundRefused("SCHEME_NOT_ALLOWED", url)
    if parts.username or parts.password:
        raise OutboundRefused("USERINFO_NOT_ALLOWED", url)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise OutboundRefused("NO_HOST", url)
    try:
        port = parts.port
    except ValueError as exc:
        raise OutboundRefused("INVALID_PORT", url) from exc
    if port is not None and port != DEFAULT_PORTS[parts.scheme]:
        raise OutboundRefused("PORT_NOT_ALLOWED", url)
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        raise OutboundRefused(
            "PRIVATE_ADDRESS" if _blocked_address(str(literal)) else "IP_LITERAL_NOT_ALLOWED",
            url,
        )
    if host not in allowed_hosts:
        raise OutboundRefused("HOST_NOT_REGISTERED", url)
    await _public_addresses(host, DEFAULT_PORTS[parts.scheme], url)


async def _public_addresses(host: str, port: int, url: str) -> list[str]:
    try:
        answers = await _resolve(host, port)
    except OSError as exc:
        raise OutboundRefused("DNS_FAILED", url) from exc
    try:
        addresses = [str(ipaddress.ip_address(answer)) for answer in answers]
        if not addresses or any(_blocked_address(address) for address in addresses):
            raise OutboundRefused("PRIVATE_ADDRESS", url)
    except ValueError as exc:
        raise OutboundRefused("INVALID_DNS_ANSWER", url) from exc
    return list(dict.fromkeys(addresses))


class PinnedPublicTransport(httpx.AsyncBaseTransport):
    """Connect only to a checked numeric IP, preserving Host and TLS certificate checks.

    Each underlying connection is used once, so a connection to a shared IP can never be
    reused with a different logical hostname. The injected transport is for hermetic tests.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport or httpx.AsyncHTTPTransport(
            trust_env=False,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=0),
            retries=0,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        if request.method != "GET" or request.url.scheme not in DEFAULT_PORTS:
            raise OutboundRefused("PUBLIC_GET_ONLY", url)
        if request.url.port not in (None, DEFAULT_PORTS[request.url.scheme]):
            raise OutboundRefused("PORT_NOT_ALLOWED", url)
        addresses = await _public_addresses(host, DEFAULT_PORTS[request.url.scheme], url)
        headers = httpx.Headers(request.headers)
        for name in ("authorization", "proxy-authorization", "cookie"):
            headers.pop(name, None)
        headers["Host"] = request.url.netloc.decode("ascii")
        last_error: httpx.RequestError | None = None
        for address in addresses:
            pinned = httpx.Request(
                "GET",
                request.url.copy_with(host=address),
                headers=headers,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return await self._transport.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def aclose(self) -> None:
        await self._transport.aclose()


def _peer_problem(response: httpx.Response) -> bool:
    """True when the connected socket reached a non-global address (DNS rebinding)."""
    stream = response.extensions.get("network_stream")
    get_extra = getattr(stream, "get_extra_info", None)
    if get_extra is None:
        return False
    peer = get_extra("server_addr")
    if not peer:
        return False
    return _blocked_address(str(peer[0]))


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    max_bytes: int,
    max_redirects: int = 5,
    headers: dict[str, str] | None = None,
    redirect_limit_error: bool = True,
) -> FetchResult:
    """GET with every hop checked and the body streamed under `max_bytes` (truncated, flagged).
    Past `max_redirects`, raise TOO_MANY_REDIRECTS, or (redirect_limit_error=False) return the
    redirect response itself so the caller can report it."""
    current = url
    redirects: list[str] = []
    for _ in range(max_redirects + 1):
        await check_url(current, allowed_hosts)
        async with client.stream(
            "GET", current, follow_redirects=False, headers=headers
        ) as response:
            if _peer_problem(response):
                raise OutboundRefused("PRIVATE_ADDRESS", current)
            location = response.headers.get("location")
            if (
                response.is_redirect
                and location
                and (len(redirects) < max_redirects or redirect_limit_error)
            ):
                if len(redirects) >= max_redirects:
                    raise OutboundRefused("TOO_MANY_REDIRECTS", current)
                current = urljoin(current, location)
                redirects.append(f"{response.status_code} {current}")
                continue
            chunks: list[bytes] = []
            size = 0
            truncated = False
            async for chunk in response.aiter_bytes():
                if size + len(chunk) > max_bytes:
                    chunks.append(chunk[: max_bytes - size])
                    truncated = True
                    break
                chunks.append(chunk)
                size += len(chunk)
            return FetchResult(
                url=url,
                final_url=current,
                status=response.status_code,
                headers=response.headers,
                body=b"".join(chunks),
                truncated=truncated,
                redirects=redirects,
            )
    raise OutboundRefused("TOO_MANY_REDIRECTS", current)
