"""Outbound safety: registered hosts only, public addresses only (before and after connecting),
redirect hops re-checked, streamed and capped bodies."""

from typing import Any

import httpx
import pytest

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services import safe_http
from alexios_hermes_control_plane.services.page_signals import fetch_signals

HOSTS = frozenset({"gearuptofit.com", "www.gearuptofit.com"})


@pytest.fixture(autouse=True)
def _direct(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)


def client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://gearuptofit.com/x", "SCHEME_NOT_ALLOWED"),
        ("https://user:pw@gearuptofit.com/", "USERINFO_NOT_ALLOWED"),
        ("https://gearuptofit.com:8443/", "PORT_NOT_ALLOWED"),
        ("http://169.254.169.254/latest/meta-data/", "PRIVATE_ADDRESS"),
        ("http://[::ffff:127.0.0.1]/", "PRIVATE_ADDRESS"),
        ("https://8.8.8.8/", "IP_LITERAL_NOT_ALLOWED"),
        ("https://evil.example.net/", "HOST_NOT_REGISTERED"),
    ],
)
async def test_refused_before_any_request(url: str, reason: str) -> None:
    with pytest.raises(safe_http.OutboundRefused) as refused:
        await safe_http.check_url(url, HOSTS)
    assert refused.value.reason == reason


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "100.64.0.1", "fd00::1", "::1"])
async def test_registered_host_resolving_to_an_internal_address_is_refused(address: str) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return ["93.184.215.14", address]  # one bad answer is enough

    safe_http.set_resolver(resolve)
    with pytest.raises(safe_http.OutboundRefused, match="PRIVATE_ADDRESS"):
        await safe_http.check_url("https://gearuptofit.com/", HOSTS)


async def test_every_redirect_hop_is_checked_and_nothing_off_site_is_fetched() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/old/":
            return httpx.Response(301, headers={"location": "https://www.gearuptofit.com/new/"})
        if request.url.path == "/new/":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/creds"})
        return httpx.Response(200, text="ok")

    async with client(handler) as c:
        signals = await fetch_signals(c, "https://gearuptofit.com/old/", HOSTS)
    assert signals.error == "OUTBOUND_REFUSED:PRIVATE_ADDRESS"
    assert seen == ["https://gearuptofit.com/old/", "https://www.gearuptofit.com/new/"]


async def test_body_is_streamed_and_capped() -> None:
    async with client(lambda r: httpx.Response(200, content=b"x" * 10_000)) as c:
        result = await safe_http.fetch(
            c, "https://gearuptofit.com/", allowed_hosts=HOSTS, max_bytes=1000
        )
    assert result.truncated and len(result.body) == 1000


async def test_redirect_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://gearuptofit.com/loop/"})

    async with client(handler) as c:
        with pytest.raises(safe_http.OutboundRefused, match="TOO_MANY_REDIRECTS"):
            await safe_http.fetch(
                c, "https://gearuptofit.com/", allowed_hosts=HOSTS, max_bytes=10, max_redirects=2
            )
        reported = await safe_http.fetch(
            c,
            "https://gearuptofit.com/",
            allowed_hosts=HOSTS,
            max_bytes=10,
            max_redirects=0,
            redirect_limit_error=False,
        )
    assert reported.status == 301 and reported.body == b""


def test_registered_hosts_come_from_the_registries() -> None:
    settings = Settings(
        wordpress_staging_sites_json='[{"site_id": "g", "base_url": "https://staging.g.test"}]'
    )
    hosts = safe_http.registered_hosts(settings)
    assert {"gearuptofit.com", "www.gearuptofit.com", "staging.g.test"} <= hosts
    assert "localhost" not in hosts


def test_peer_address_after_connecting_is_checked() -> None:
    class Stream:
        def get_extra_info(self, name: str) -> Any:
            return ("10.1.2.3", 443) if name == "server_addr" else None

    response = httpx.Response(200, extensions={"network_stream": Stream()})
    assert safe_http._peer_problem(response)

async def test_pinned_transport_keeps_host_and_rejects_rebinding() -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.url.host, request.headers["Host"], request.extensions["sni_hostname"])
        )
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        return httpx.Response(200, text="ok")

    transport = safe_http.PinnedPublicTransport(httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, trust_env=False) as c:
        result = await safe_http.fetch(
            c,
            "https://gearuptofit.com/",
            allowed_hosts=HOSTS,
            max_bytes=100,
            headers={"Authorization": "Bearer test", "Cookie": "x=y"},
        )
        assert result.status == 200
        assert seen == [("93.184.215.14", "gearuptofit.com", "gearuptofit.com")]
        calls = 0

        async def rebind(host: str, port: int) -> list[str]:
            nonlocal calls
            calls += 1
            return ["93.184.215.14"] if calls == 1 else ["127.0.0.1"]

        safe_http.set_resolver(rebind)
        with pytest.raises(safe_http.OutboundRefused, match="PRIVATE_ADDRESS"):
            await safe_http.fetch(
                c, "https://gearuptofit.com/", allowed_hosts=HOSTS, max_bytes=100
            )
        assert len(seen) == 1
