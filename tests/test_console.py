"""Operator console: browser sign-in, server-side sessions, CSRF and Origin checks for cookie
writes, scope enforcement through the session, sign-out, expiry, and the page's security headers.
Runs the ASGI app in-process against PostgreSQL, like test_api_security.py."""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from importlib import resources
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest

from alexios_hermes_control_plane.api import main, security, web
from alexios_hermes_control_plane.config import get_settings

OWNER = "owner-token-0123456789abcdef"
READER = "reader-token-0123456789abcdef"


def _tokens(owner: str = OWNER) -> str:
    return json.dumps(
        [
            {
                "name": "owner",
                "sha256": hashlib.sha256(owner.encode()).hexdigest(),
                "scopes": sorted(security.SCOPES),
            },
            {
                "name": "reader",
                "sha256": hashlib.sha256(READER.encode()).hexdigest(),
                "scopes": ["runs:read"],
            },
        ]
    )


CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
KILL = "/v1/controls/kill-switch"
PAUSE = {"paused": True, "reason": "console test"}


@pytest.fixture
async def console(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[asyncpg.Pool]:
    monkeypatch.setenv("API_TOKENS_JSON", _tokens())
    get_settings.cache_clear()
    monkeypatch.setattr(security, "limiter", security.RateLimiter())

    async def no_temporal(self: Any, request: Any, **kwargs: Any) -> str:
        raise AssertionError("the console tests never start workflows")

    monkeypatch.setattr(main.WorkflowService, "start_portfolio_run", no_temporal)
    await database.execute("TRUNCATE console_sessions")
    yield database


def client(base_url: str = "http://api") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url=base_url)


async def sign_in(browser: httpx.AsyncClient, token: str) -> dict[str, Any]:
    response = await browser.post("/console/session", json={"token": token})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_console_page_is_a_sign_in_form_with_strict_headers(
    console: asyncpg.Pool,
) -> None:
    async with client() as browser:
        page = await browser.get("/console")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert 'id="signin-form"' in page.text and 'type="password"' in page.text
        for response in (
            page,
            await browser.get("/console/app.js"),
            await browser.get("/console/app.css"),
            await browser.get("/console/session"),
        ):
            assert response.headers["content-security-policy"] == CSP
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["cache-control"] == "no-store"
        script_type = (await browser.get("/console/app.js")).headers["content-type"]
        style_type = (await browser.get("/console/app.css")).headers["content-type"]
        assert script_type.startswith("text/javascript") and style_type.startswith("text/css")
        assert (await browser.get("/console/session")).json() == {"authenticated": False}
    # No inline script, no inline style, no third-party resource.
    assert re.findall(r"<script\b[^>]*>", page.text) == ['<script src="/console/app.js" defer>']
    assert "style=" not in page.text and "<style" not in page.text
    assert "http://" not in page.text and "https://" not in page.text
    script = web.asset("app.js").decode()
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert "eval(" not in script and "document.write" not in script


def test_console_files_ship_inside_the_package() -> None:
    root = resources.files("alexios_hermes_control_plane").joinpath("api", "console")
    for name in ("index.html", "app.js", "app.css"):
        assert root.joinpath(name).is_file(), name
        assert web.asset(name) == root.joinpath(name).read_bytes()


async def test_sign_in_failure_is_rejected_and_audited(console: asyncpg.Pool) -> None:
    async with client() as browser:
        bad = await browser.post("/console/session", json={"token": "wrong-token-value"})
        assert bad.status_code == 401
        assert "set-cookie" not in bad.headers
        empty = await browser.post("/console/session", json={"token": ""})
        assert empty.status_code == 422
        assert (await browser.get("/v1/console/summary")).status_code == 401
    assert await console.fetchval("SELECT count(*) FROM console_sessions") == 0
    rows = await console.fetch(
        "SELECT principal, method, route, status_code, detail::text AS detail "
        "FROM api_audit_log WHERE route='/console/session' ORDER BY id"
    )
    assert [(r["principal"], r["method"], r["status_code"]) for r in rows][:2] == [
        (None, "POST", 401),
        (None, "POST", 422),
    ]
    assert all("wrong-token-value" not in r["detail"] for r in rows)


async def test_sign_in_sets_a_strict_http_only_cookie_and_stores_only_a_hash(
    console: asyncpg.Pool,
) -> None:
    async with client() as browser:
        response = await browser.post("/console/session", json={"token": OWNER})
        assert response.status_code == 201
        body = response.json()
        assert body["principal"] == "owner" and body["scopes"] == sorted(security.SCOPES)
        assert body["authenticated"] is True and len(body["csrf_token"]) >= 32
        cookie = response.headers["set-cookie"]
        attributes = {part.strip().split("=")[0].lower() for part in cookie.split(";")}
        assert {"httponly", "path", "samesite", "max-age"} <= attributes
        assert "samesite=strict" in cookie.lower() and "path=/" in cookie.lower()
        assert "max-age=43200" in cookie.lower()
        assert "secure" not in attributes  # plain http outside production
        session_id = browser.cookies[security.SESSION_COOKIE]
        status = (await browser.get("/console/session")).json()
        assert status["principal"] == "owner" and status["csrf_token"] == body["csrf_token"]
    row = await console.fetchrow(
        "SELECT id_sha256, principal, scopes, csrf_token, revoked_at, "
        "extract(epoch FROM expires_at - created_at) AS ttl FROM console_sessions"
    )
    assert row["id_sha256"] == hashlib.sha256(session_id.encode()).hexdigest()
    assert row["principal"] == "owner" and sorted(row["scopes"]) == sorted(security.SCOPES)
    assert row["csrf_token"] == body["csrf_token"] and row["revoked_at"] is None
    assert float(row["ttl"]) == 12 * 3600
    stored = json.dumps([str(v) for v in dict(row).values()])
    assert session_id not in stored and OWNER not in stored
    audited = await console.fetchval(
        "SELECT principal FROM api_audit_log WHERE route='/console/session' AND method='POST' "
        "AND status_code=201"
    )
    assert audited == "owner"


async def test_cookie_is_secure_over_https_and_in_production(
    console: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with client("https://console.example") as browser:
        response = await browser.post("/console/session", json={"token": OWNER})
        assert "secure" in response.headers["set-cookie"].lower()
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    async with client() as browser:
        response = await browser.post("/console/session", json={"token": OWNER})
        assert "; secure" in response.headers["set-cookie"].lower()


async def test_a_session_reaches_the_api_with_its_scopes(console: asyncpg.Pool) -> None:
    async with client() as reader:
        await sign_in(reader, READER)
        summary = await reader.get("/v1/console/summary")
        assert summary.status_code == 200 and "generated_at" in summary.json()
        assert (await reader.get("/v1/opportunities")).status_code == 200
        assert (await reader.get("/v1/controls")).status_code == 403  # no controls:read
        assert (await reader.get("/v1/writes")).status_code == 403
        status = (await reader.get("/console/session")).json()
        forbidden = await reader.put(
            KILL, json=PAUSE, headers={security.CSRF_HEADER: status["csrf_token"]}
        )
        assert forbidden.status_code == 403 and "controls:write" in forbidden.json()["detail"]
    async with client() as owner:
        await sign_in(owner, OWNER)
        assert (await owner.get("/v1/controls")).status_code == 200
    audited = await console.fetch(
        "SELECT DISTINCT principal FROM api_audit_log WHERE route='/v1/console/summary'"
    )
    assert [r["principal"] for r in audited] == ["reader"]


async def test_cookie_writes_need_the_csrf_token_and_bearer_writes_do_not(
    console: asyncpg.Pool,
) -> None:
    async with client() as browser:
        csrf = (await sign_in(browser, OWNER))["csrf_token"]
        missing = await browser.put(KILL, json=PAUSE)
        assert missing.status_code == 403 and "X-AHCP-CSRF" in missing.json()["detail"]
        wrong = await browser.put(KILL, json=PAUSE, headers={security.CSRF_HEADER: "x" * 43})
        assert wrong.status_code == 403
        decision = await browser.post(
            "/v1/opportunities/opp-1/decision", json={"decision": "AUTHORIZED", "note": "ok go"}
        )
        assert decision.status_code == 403  # checked before the handler runs
        assert await console.fetchval("SELECT count(*) FROM control_flags") == 0
        ok = await browser.put(KILL, json=PAUSE, headers={security.CSRF_HEADER: csrf})
        assert ok.status_code == 200 and ok.json()["set_by"] == "owner"
        # Reads through the cookie need no CSRF token.
        assert (await browser.get("/v1/controls")).status_code == 200
    async with client() as api:
        bearer = await api.put(
            KILL,
            json={"paused": False, "reason": "bearer client"},
            headers={"Authorization": f"Bearer {OWNER}"},
        )
        assert bearer.status_code == 200
        # A bearer header decides alone, even next to a cookie: no CSRF needed, scopes of the
        # header's token.
        await sign_in(api, OWNER)
        assert (
            await api.put(KILL, json=PAUSE, headers={"Authorization": f"Bearer {OWNER}"})
        ).status_code == 200
        assert (
            await api.put(KILL, json=PAUSE, headers={"Authorization": f"Bearer {READER}"})
        ).status_code == 403


async def test_cross_origin_cookie_writes_are_rejected(console: asyncpg.Pool) -> None:
    async with client() as browser:
        csrf = (await sign_in(browser, OWNER))["csrf_token"]
        evil = await browser.put(
            KILL,
            json=PAUSE,
            headers={security.CSRF_HEADER: csrf, "Origin": "https://evil.example"},
        )
        assert evil.status_code == 403 and "Origin" in evil.json()["detail"]
        other_port = await browser.put(
            KILL, json=PAUSE, headers={security.CSRF_HEADER: csrf, "Origin": "http://api:8443"}
        )
        assert other_port.status_code == 403
        opaque = await browser.put(
            KILL, json=PAUSE, headers={security.CSRF_HEADER: csrf, "Origin": "null"}
        )
        assert opaque.status_code == 403
        same = await browser.put(
            KILL, json=PAUSE, headers={security.CSRF_HEADER: csrf, "Origin": "http://api"}
        )
        assert same.status_code == 200
        foreign_sign_in = await browser.post(
            "/console/session", json={"token": OWNER}, headers={"Origin": "https://evil.example"}
        )
        assert foreign_sign_in.status_code == 403


async def test_sign_out_revokes_the_session(console: asyncpg.Pool) -> None:
    async with client() as browser:
        csrf = (await sign_in(browser, OWNER))["csrf_token"]
        session_id = browser.cookies[security.SESSION_COOKIE]
        assert (await browser.delete("/console/session")).status_code == 403  # CSRF required
        out = await browser.delete("/console/session", headers={security.CSRF_HEADER: csrf})
        assert out.status_code == 200 and out.json() == {"signed_out": True}
        assert "max-age=0" in out.headers["set-cookie"].lower()
    revoked = await console.fetchval("SELECT revoked_at FROM console_sessions")
    assert revoked is not None
    async with client() as stale:
        replay = {"Cookie": f"{security.SESSION_COOKIE}={session_id}"}
        assert (await stale.get("/v1/console/summary", headers=replay)).status_code == 401
        assert (await stale.get("/console/session", headers=replay)).json() == {
            "authenticated": False
        }


async def test_expired_session_is_rejected(console: asyncpg.Pool) -> None:
    async with client() as browser:
        await sign_in(browser, OWNER)
        assert (await browser.get("/v1/console/summary")).status_code == 200
        await console.execute(
            "UPDATE console_sessions SET created_at = now() - interval '13 hours', "
            "expires_at = now() - interval '1 hour'"
        )
        expired = await browser.get("/v1/console/summary")
        assert expired.status_code == 401 and "sign in again" in expired.json()["detail"]
        assert (await browser.get("/console/session")).json() == {"authenticated": False}


async def test_rotating_or_removing_the_token_ends_its_sessions(
    console: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with client() as browser:
        await sign_in(browser, OWNER)
        monkeypatch.setenv("API_TOKENS_JSON", _tokens(owner="rotated-owner-token-0123456789"))
        get_settings.cache_clear()
        assert (await browser.get("/v1/console/summary")).status_code == 401
        monkeypatch.setenv("API_TOKENS_JSON", _tokens())
        get_settings.cache_clear()
        assert (await browser.get("/v1/console/summary")).status_code == 200
        monkeypatch.delenv("API_TOKENS_JSON")
        get_settings.cache_clear()
        assert (await browser.get("/v1/console/summary")).status_code == 503  # fail closed


async def test_sign_in_attempts_are_rate_limited(
    console: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONSOLE_SIGN_IN_PER_MINUTE", "2")
    get_settings.cache_clear()
    async with client() as browser:
        codes = [
            (await browser.post("/console/session", json={"token": f"guess-{i}"})).status_code
            for i in range(3)
        ]
        assert codes == [401, 401, 429]
        limited = await browser.post("/console/session", json={"token": OWNER})
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1


async def test_signing_in_again_replaces_the_previous_session(console: asyncpg.Pool) -> None:
    async with client() as browser:
        await sign_in(browser, OWNER)
        await sign_in(browser, READER)
        assert (await browser.get("/console/session")).json()["principal"] == "reader"
    states = await console.fetch(
        "SELECT principal, revoked_at IS NOT NULL AS revoked FROM console_sessions "
        "ORDER BY created_at"
    )
    assert [(r["principal"], r["revoked"]) for r in states] == [
        ("owner", True),
        ("reader", False),
    ]
