"""API security: authentication, scopes, rate limits, scoped idempotency, audit, redaction,
operator controls and the Telegram webhook. Runs the ASGI app in-process against PostgreSQL."""

import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest

from alexios_hermes_control_plane.activities import write_safety
from alexios_hermes_control_plane.api import main, security
from alexios_hermes_control_plane.config import get_settings

OWNER = "owner-token-0123456789abcdef"
READER = "reader-token-0123456789abcdef"
TOKENS = json.dumps(
    [
        {
            "name": "owner",
            "sha256": hashlib.sha256(OWNER.encode()).hexdigest(),
            "scopes": sorted(security.SCOPES),
        },
        {
            "name": "reader",
            "sha256": hashlib.sha256(READER.encode()).hexdigest(),
            "scopes": ["runs:read"],
        },
    ]
)
TARGET = "https://gearuptofit.com/best-running-shoes/"


def auth(token: str = OWNER) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def api(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("API_TOKENS_JSON", TOKENS)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:telegram-test-token")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "hook-secret")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "42")
    get_settings.cache_clear()
    monkeypatch.setattr(security, "limiter", security.RateLimiter())
    started: list[str | None] = []

    async def start(self: Any, request: Any, **kwargs: Any) -> str:
        started.append(kwargs.get("idempotency_key"))
        key = kwargs.get("idempotency_key")
        return f"portfolio-{hashlib.sha256(str(key).encode()).hexdigest()[:8]}"

    async def send(self: Any, chat_id: int, text: str) -> None:
        return None

    monkeypatch.setattr(main.WorkflowService, "start_portfolio_run", start)
    monkeypatch.setattr(main.TelegramClient, "send_message", send)
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        client.started = started  # type: ignore[attr-defined]
        yield client


async def test_fail_closed_without_configured_tokens(
    api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("API_TOKENS_JSON")
    get_settings.cache_clear()
    response = await api.get("/v1/runs/abc", headers=auth())
    assert response.status_code == 503


async def test_authentication_and_scopes(api: httpx.AsyncClient) -> None:
    assert (await api.get("/v1/runs/abc")).status_code == 401
    assert (await api.get("/v1/runs/abc", headers=auth("wrong-token-xyz"))).status_code == 401
    assert (await api.get("/v1/runs/abc", headers=auth(READER))).status_code == 404
    forbidden = await api.post(
        "/v1/runs/portfolio", json={"objective": "audit pages"}, headers=auth(READER)
    )
    assert forbidden.status_code == 403
    assert (await api.get("/v1/controls", headers=auth(READER))).status_code == 403
    health = await api.get("/healthz")
    assert health.json() == {"status": "ok"}  # no configuration disclosed


async def test_rate_limit(api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()
    codes = [(await api.get("/v1/runs/abc", headers=auth())).status_code for _ in range(3)]
    assert codes == [404, 404, 429]
    limited = await api.get("/v1/runs/abc", headers=auth())
    assert int(limited.headers["Retry-After"]) >= 1


async def test_idempotency_is_scoped_and_request_bound(api: httpx.AsyncClient) -> None:
    body = {"objective": "audit revenue pages"}
    headers = {**auth(), "Idempotency-Key": "k-1"}
    first = await api.post("/v1/runs/portfolio", json=body, headers=headers)
    again = await api.post("/v1/runs/portfolio", json=body, headers=headers)
    assert first.status_code == again.status_code == 202
    assert again.json()["run_id"] == first.json()["run_id"]
    assert again.json()["idempotent_replay"] is True
    conflict = await api.post(
        "/v1/runs/portfolio", json={"objective": "something else"}, headers=headers
    )
    assert conflict.status_code == 409
    assert api.started == ["owner:runs.portfolio:k-1"]  # type: ignore[attr-defined]
    bad_key = await api.post(
        "/v1/runs/portfolio", json=body, headers={**auth(), "Idempotency-Key": "a b"}
    )
    assert bad_key.status_code == 422


async def test_input_validation(api: httpx.AsyncClient) -> None:
    feedback = await api.post(
        "/v1/runs/run-1/feedback",
        json={"intervention_rank": 1, "verdict": "LOVED_IT"},
        headers=auth(),
    )
    assert feedback.status_code == 422
    extra = await api.post(
        "/v1/runs/run-1/feedback",
        json={"intervention_rank": 1, "verdict": "ADOPTED", "admin": True},
        headers=auth(),
    )
    assert extra.status_code == 422
    assert (await api.get("/v1/runs/" + "x" * 200, headers=auth())).status_code == 422
    too_big = await api.post(
        "/v1/runs/portfolio",
        content=b"{" + b" " * (main.MAX_BODY_BYTES + 1) + b"}",
        headers={**auth(), "Content-Type": "application/json"},
    )
    assert too_big.status_code == 413


async def test_errors_are_redacted(api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def leaky(self: Any, request: Any, **kwargs: Any) -> str:
        raise PermissionError("denied for key sk-live-abcdefghijklmnopqrstu")

    monkeypatch.setattr(main.WorkflowService, "start_portfolio_run", leaky)
    response = await api.post("/v1/runs/portfolio", json={"objective": "x y z"}, headers=auth())
    assert response.status_code == 403
    assert "sk-live" not in response.text and "[REDACTED]" in response.text

    async def broken(self: Any, request: Any, **kwargs: Any) -> str:
        raise RuntimeError("postgresql://hermes:hunter2pass@db/x exploded")

    monkeypatch.setattr(main.WorkflowService, "start_portfolio_run", broken)
    response = await api.post("/v1/runs/portfolio", json={"objective": "x y z"}, headers=auth())
    assert response.status_code == 500
    assert "hunter2" not in response.text and response.json()["detail"] == "Internal error"


async def test_requests_are_audited_without_secrets(
    api: httpx.AsyncClient, database: asyncpg.Pool
) -> None:
    await api.get("/v1/runs/abc", headers=auth(READER))
    await api.get("/v1/runs/abc", headers=auth("bad-token-value"))
    rows = await database.fetch(
        "SELECT principal, route, status_code, detail::text AS detail "
        "FROM api_audit_log ORDER BY id"
    )
    assert [(r["principal"], r["route"], r["status_code"]) for r in rows] == [
        ("reader", "/v1/runs/{run_id}", 404),
        (None, "/v1/runs/{run_id}", 401),
    ]
    assert all(READER not in r["detail"] for r in rows)


async def test_kill_switch_via_api_blocks_reservations(
    api: httpx.AsyncClient, database: asyncpg.Pool
) -> None:
    response = await api.put(
        "/v1/controls/kill-switch", json={"paused": True, "reason": "incident"}, headers=auth()
    )
    assert response.status_code == 200 and response.json()["set_by"] == "owner"
    refused = await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": "STAGING",
            "mutation": {
                "mutation_id": "m1",
                "site_id": "gearuptofit.com",
                "target_url": TARGET,
                "post_id": 7,
                "mutation_type": "TITLE",
                "value": "New",
                "reason": "test",
                "evidence_ids": ["e1"],
            },
            "snapshot": {
                "site_id": "gearuptofit.com",
                "post_id": 7,
                "url": TARGET,
                "slug": "best-running-shoes",
                "status": "publish",
                "title_raw": "Old",
                "content_raw": "<p>x</p>",
            },
        }
    )
    assert refused["reason"] == "KILL_SWITCH"
    audited = await database.fetchval(
        "SELECT count(*) FROM api_audit_log WHERE route='control_flags.set' AND principal='owner'"
    )
    assert audited == 1
    site = await api.put(
        "/v1/controls/sites/www.GearUpToFit.com",
        json={"paused": True, "reason": "ACE pilot"},
        headers=auth(),
    )
    assert site.json()["scope"] == "site:gearuptofit.com"


async def test_authorizations_lifecycle(api: httpx.AsyncClient) -> None:
    created = await api.post(
        "/v1/controls/authorizations",
        json={
            "site": "gearuptofit.com",
            "url_prefix": "https://www.gearuptofit.com/best-",
            "mutation_types": ["title"],
            "max_mutations": 2,
            "expires_in_hours": 4,
            "reason": "pilot",
        },
        headers=auth(),
    )
    assert created.status_code == 201
    body = created.json()
    assert body["url_prefix"] == "gearuptofit.com/best-" and body["mutation_types"] == ["TITLE"]
    controls = (await api.get("/v1/controls", headers=auth())).json()
    assert [a["id"] for a in controls["active_authorizations"]] == [body["id"]]
    assert controls["production_writes_enabled"] is False
    other_site = await api.post(
        "/v1/controls/authorizations",
        json={
            "site": "gearuptofit.com",
            "url_prefix": "https://plantastichaven.com/",
            "max_mutations": 1,
            "reason": "pilot",
        },
        headers=auth(),
    )
    assert other_site.status_code == 422
    too_long = await api.post(
        "/v1/controls/authorizations",
        json={
            "site": "gearuptofit.com",
            "max_mutations": 1,
            "expires_in_hours": 500,
            "reason": "x y",
        },
        headers=auth(),
    )
    assert too_long.status_code == 422
    path = f"/v1/controls/authorizations/{body['id']}"
    assert (await api.delete(path, headers=auth())).status_code == 200
    assert (await api.delete(path, headers=auth())).status_code == 404


async def test_operator_resolves_only_unresolved_writes(
    api: httpx.AsyncClient, database: asyncpg.Pool
) -> None:
    await database.execute(
        """
        INSERT INTO write_intents(mutation_id, workflow_id, mode, site_id, site_key, canonical_url,
            target_url, post_id, post_type, field, before_sha256, intended_sha256, fencing_token,
            state)
        VALUES('m1','wf','STAGING','gearuptofit.com','gearuptofit.com',
            'gearuptofit.com/best-running-shoes/', $1, 7, 'posts', 'title', 'a', 'b', 1,
            'AMBIGUOUS')
        """,
        TARGET,
    )
    summary = (await api.get("/v1/console/summary", headers=auth())).json()
    assert [w["mutation_id"] for w in summary["attention"]] == ["m1"]
    resolved = await api.post(
        "/v1/writes/m1/resolve",
        json={"resolution": "NOT_APPLIED", "note": "checked wp-admin: old title"},
        headers=auth(),
    )
    assert resolved.json() == {
        "mutation_id": "m1",
        "previous_state": "AMBIGUOUS",
        "state": "NOT_APPLIED",
    }
    again = await api.post(
        "/v1/writes/m1/resolve",
        json={"resolution": "VALIDATED", "note": "second try"},
        headers=auth(),
    )
    assert again.status_code == 409
    writes = (await api.get("/v1/writes?state=NOT_APPLIED", headers=auth())).json()["writes"]
    assert "operator owner: checked wp-admin" in writes[0]["detail"]


def telegram_update(update_id: int, user_id: int = 42, text: str = "/portfolio audit") -> Any:
    return {
        "update_id": update_id,
        "message": {"from": {"id": user_id}, "chat": {"id": 7}, "text": text},
    }


async def test_telegram_webhook_is_authenticated_allowlisted_and_deduplicated(
    api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = "/telegram/webhook"
    good = {"X-Telegram-Bot-Api-Secret-Token": "hook-secret"}
    wrong = {"X-Telegram-Bot-Api-Secret-Token": "nope"}
    assert (await api.post(hook, json=telegram_update(1), headers=wrong)).status_code == 403
    stranger = await api.post(hook, json=telegram_update(2, user_id=99), headers=good)
    assert stranger.status_code == 403
    first = await api.post(hook, json=telegram_update(3), headers=good)
    retry = await api.post(hook, json=telegram_update(3), headers=good)
    assert first.json()["status"] == "STARTED" and retry.json()["status"] == "DUPLICATE"
    bad_verdict = await api.post(
        hook, json=telegram_update(4, text="/feedback abc 1 AWESOME"), headers=good
    )
    assert bad_verdict.json()["status"] == "IGNORED"
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS")
    get_settings.cache_clear()
    closed = await api.post(hook, json=telegram_update(5), headers=good)
    assert closed.status_code == 503  # an empty allowlist fails closed in every environment


async def test_capabilities_are_authenticated_and_honest(api: httpx.AsyncClient) -> None:
    assert (await api.get("/v1/capabilities")).status_code == 401
    response = await api.get("/v1/capabilities", headers=auth(READER))
    assert response.status_code == 200
    by_id = {c["id"]: c for c in response.json()["capabilities"]}
    for unverified in ("backlink_command_center", "growthpilot_ai"):
        assert by_id[unverified]["status"] == "UNAVAILABLE"
        assert by_id[unverified]["contract"] == ""
    assert by_id["technical_probe"]["status"] == "AVAILABLE"
    summary = await api.get("/v1/console/summary", headers=auth(READER))
    assert "capabilities" in summary.json()
