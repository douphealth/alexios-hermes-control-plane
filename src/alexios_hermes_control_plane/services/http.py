"""Shared HTTP clients: one connection pool per (event loop, purpose) instead of one per call."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from alexios_hermes_control_plane.services.safe_http import PinnedPublicTransport

_clients: dict[tuple[int, str], httpx.AsyncClient] = {}

_USER_AGENT = "AHCP/0.5 (+https://github.com/douphealth/alexios-hermes-control-plane)"


def shared_client(purpose: str, *, timeout: float = 30.0) -> httpx.AsyncClient:
    """A pooled client without credentials. Never follows redirects silently: callers that need
    redirects follow them explicitly so every hop is visible and checked."""
    key = (id(asyncio.get_running_loop()), purpose)
    client = _clients.get(key)
    if client is None or client.is_closed:
        public_probe = purpose in {"technical-probe", "public-pages", "mission-probe"}
        client = httpx.AsyncClient(
            transport=PinnedPublicTransport() if public_probe else None,
            trust_env=not public_probe,
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": _USER_AGENT},
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        _clients[key] = client
    return client


async def close_clients() -> None:
    loop_id = id(asyncio.get_running_loop())
    for key in [k for k in _clients if k[0] == loop_id]:
        await _clients.pop(key).aclose()


@asynccontextmanager
async def borrowed_client(
    purpose: str,
    *,
    timeout: float = 30.0,  # noqa: ASYNC109 - client timeout, not a deadline
) -> AsyncIterator[httpx.AsyncClient]:
    """`async with` drop-in for a per-call AsyncClient that reuses the pooled one instead."""
    yield shared_client(purpose, timeout=timeout)
