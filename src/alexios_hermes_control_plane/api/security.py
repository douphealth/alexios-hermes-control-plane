"""API authentication, scopes, rate limiting, scoped idempotency and audit logging.

Tokens are configured as SHA-256 digests only (API_TOKENS_JSON):
  [{"name": "owner", "sha256": "<hex of sha256(token)>", "scopes": ["runs:read", ...]}]
Generate one with `python -c "import secrets,hashlib;t=secrets.token_urlsafe(32);
print(t, hashlib.sha256(t.encode()).hexdigest())"`; keep the token, configure the digest.
With no tokens configured every protected route answers 503 (fail closed).
"""

import hashlib
import hmac
import json
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, Header, HTTPException, Request

from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services.redaction import redact_obj

SCOPES = frozenset({"runs:read", "runs:write", "feedback:write", "controls:read", "controls:write"})


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset[str]


def _configured_tokens(settings: Settings) -> list[tuple[str, str, frozenset[str]]]:
    if not settings.api_tokens_json:
        return []
    parsed = json.loads(settings.api_tokens_json)
    if not isinstance(parsed, list):
        raise RuntimeError("API_TOKENS_JSON must be a JSON array")
    tokens: list[tuple[str, str, frozenset[str]]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise RuntimeError("API_TOKENS_JSON entries must be objects")
        name = str(item.get("name", "")).strip()
        digest = str(item.get("sha256", "")).strip().lower()
        scopes = frozenset(str(s) for s in item.get("scopes", []))
        if not name or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise RuntimeError("API_TOKENS_JSON entries need a name and a 64-hex sha256")
        unknown = scopes - SCOPES
        if unknown:
            raise RuntimeError(f"API_TOKENS_JSON has unknown scopes: {sorted(unknown)}")
        tokens.append((name, digest, scopes))
    return tokens


def authenticate(settings: Settings, authorization: str | None) -> Principal:
    try:
        tokens = _configured_tokens(settings)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=f"API auth misconfigured: {exc}") from exc
    if not tokens:
        raise HTTPException(status_code=503, detail="API authentication is not configured")
    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not presented.strip():
        raise HTTPException(
            status_code=401,
            detail="Bearer token required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    digest = hashlib.sha256(presented.strip().encode("utf-8")).hexdigest()
    for name, configured, scopes in tokens:
        if hmac.compare_digest(digest, configured):
            return Principal(name, scopes)
    raise HTTPException(
        status_code=401, detail="Invalid token", headers={"WWW-Authenticate": "Bearer"}
    )


class RateLimiter:
    """Sliding one-minute window per key (principal, or client address before authentication)."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, limit: int, now: float | None = None) -> int | None:
        """None when allowed, else seconds until a slot frees up."""
        moment = time.monotonic() if now is None else now
        window = self._hits[key]
        while window and window[0] <= moment - 60.0:
            window.popleft()
        if len(window) >= limit:
            return max(1, int(60.0 - (moment - window[0])) + 1)
        window.append(moment)
        if len(self._hits) > 10_000:  # bound memory under key churn
            for stale in [k for k, v in self._hits.items() if not v]:
                del self._hits[stale]
        return None


limiter = RateLimiter()


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def require(scope: str) -> Any:
    if scope not in SCOPES:
        raise ValueError(f"unknown scope {scope}")

    async def dependency(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Principal:
        settings = get_settings()
        address = client_address(request)
        # Unauthenticated attempts are limited per address to slow token guessing.
        retry = limiter.check(f"addr:{address}", settings.api_rate_limit_per_minute * 2)
        if retry is not None:
            raise HTTPException(429, "Too many requests", headers={"Retry-After": str(retry)})
        principal = authenticate(settings, authorization)
        request.state.principal = principal.name
        if scope not in principal.scopes:
            raise HTTPException(status_code=403, detail=f"Token lacks scope {scope}")
        retry = limiter.check(f"principal:{principal.name}", settings.api_rate_limit_per_minute)
        if retry is not None:
            raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": str(retry)})
        return principal

    return Depends(dependency)


def request_digest(body: Any) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def scope_key(principal: Principal, route: str, key: str) -> str:
    if not 1 <= len(key) <= 200 or any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise HTTPException(422, "Idempotency-Key must be 1-200 printable ASCII characters")
    return f"{principal.name}:{route}:{key}"


async def idempotent_replay(scoped: str, digest: str) -> dict[str, Any] | None:
    """The stored response for a repeated key, 409 when the same key carried another request."""
    row = await (await pool()).fetchrow(
        "SELECT request_sha256, status_code, response_json FROM api_idempotency WHERE scope_key=$1",
        scoped,
    )
    if row is None:
        return None
    if row["request_sha256"] != digest:
        raise HTTPException(409, "Idempotency-Key was already used with a different request")
    stored = row["response_json"]
    return dict(json.loads(stored) if isinstance(stored, str) else stored)


async def idempotent_store(
    scoped: str, digest: str, status_code: int, response: dict[str, Any]
) -> None:
    await (await pool()).execute(
        "INSERT INTO api_idempotency(scope_key, request_sha256, status_code, response_json) "
        "VALUES($1,$2,$3,$4::jsonb) ON CONFLICT (scope_key) DO NOTHING",
        scoped,
        digest,
        status_code,
        json.dumps(response, default=str),
    )


async def audit(
    request_id: str,
    principal: str | None,
    method: str,
    route: str,
    status_code: int,
    client_ip: str,
    detail: dict[str, Any] | None = None,
    connection: Any = None,
) -> None:
    target = connection if connection is not None else await pool()
    await target.execute(
        "INSERT INTO api_audit_log(request_id, principal, method, route, status_code, client_ip, "
        "detail) VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)",
        request_id,
        principal,
        method,
        route,
        status_code,
        client_ip,
        json.dumps(redact_obj(detail or {}), default=str, sort_keys=True),
    )
