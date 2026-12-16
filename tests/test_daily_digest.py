"""Daily digest: composition from ledger rows (PostgreSQL), plain-text safety, per-day dedupe,
the disabled paths, the workflow's UTC day, and the schedule definition."""

import re
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from temporalio import activity
from temporalio.client import ScheduleOverlapPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from alexios_hermes_control_plane import autonomous_scheduler as sched
from alexios_hermes_control_plane.activities.digest import send_daily_digest
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.services import digest, integration_health, system_status
from alexios_hermes_control_plane.services.telegram import TelegramClient
from alexios_hermes_control_plane.workflows.digest import DailyDigestWorkflow

DAY = "2026-12-14"
CHAT = 424242
BOT_TOKEN = "123456:digest-test-bot-token"
PRICING = '{"m-priced": {"input_per_mtok": 1, "output_per_mtok": 2}}'

# Rendered from the ledger rows seeded in test_digest_composes_from_ledger_rows (fixture data).
FIXTURE_DIGEST = "\n".join(
    [
        "Hermes digest 2026-12-14 (UTC): 4 blockers",
        "! KILL_SWITCH_ON: All writes paused: incident drill",
        "! UNRESOLVED_WRITE: m-amb is AMBIGUOUS on a.example",
        "Running now: 1 analysis, 1 model call, 1 write",
        "Approvals waiting: 2",
        "Mission 1: Fix the sitemap · a.example · PRIORITIZED · priority 9.00",
        "Mission 2: Rewrite the title · b.example · AUTHORIZED · priority 7.00",
        "Mission 3: Add FAQ schema · a.example · PRIORITIZED · priority 5.00",
        "Verified results (24 h): 1 · latest 7-day window https://a.example/shoes/: clicks 10 → 15",
        "Model spend today: 0.50 USD of 5.00 USD budget (10%)",
        "Integrations: gsc FAILED; wordpress/b.example DEGRADED",
        "Console: https://hermes.example.com/console",
    ]
)


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> Settings:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings()


def _enabled(monkeypatch: pytest.MonkeyPatch, **extra: str) -> Settings:
    return _env(
        monkeypatch,
        DAILY_DIGEST_ENABLED="true",
        TELEGRAM_BOT_TOKEN=BOT_TOKEN,
        TELEGRAM_ALLOWED_USER_IDS=str(CHAT),
        AUTONOMOUS_NOTIFICATION_CHAT_ID=str(CHAT),
        **extra,
    )


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in (
        "DAILY_DIGEST_ENABLED",
        "DAILY_DIGEST_HOUR_UTC",
        "CONSOLE_PUBLIC_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USER_IDS",
        "AUTONOMOUS_NOTIFICATION_CHAT_ID",
        "MODEL_PRICING_JSON",
        "MODEL_DAILY_BUDGET_USD",
        "MODEL_DAILY_TOKEN_BUDGET",
    ):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _opportunity(pool: asyncpg.Pool, oid: str, site: str, title: str, state: str, p: float):
    await pool.execute(
        """
        INSERT INTO opportunities(opportunity_id, pathway, code, site_id, target, title, state,
            impact, uncertainty, risk, reversibility, time_to_signal_days, cost, priority)
        VALUES($1, 'RECOVERY', 'SITEMAP_ERROR', $2, $3, $4, $5, 8, 0.2, 0.2, 0.9, 7, 0.1, $6)
        """,
        oid,
        site,
        f"https://{site}/{oid}",
        title,
        state,
        p,
    )


async def _mutation(pool: asyncpg.Pool, mutation_id: str, url: str, rolled_back: bool = False):
    await pool.execute(
        "INSERT INTO autonomous_mutations(mutation_id, workflow_id, site_id, target_url, post_id, "
        "mutation_type, status, before_sha256, rolled_back) "
        "VALUES($1, 'wf', 'a.example', $2, 1, 'TITLE', 'VALIDATED', 'h', $3)",
        mutation_id,
        url,
        rolled_back,
    )


async def _measurement(
    pool: asyncpg.Pool,
    mutation_id: str,
    *,
    ago: str,
    status: str = "OK",
    window: int = 7,
    clicks: float = 15,
) -> None:
    await pool.execute(
        "INSERT INTO autonomous_measurements(mutation_id, window_days, period_start, period_end, "
        "clicks, impressions, ctr, position, baseline_clicks, baseline_impressions, baseline_ctr, "
        "baseline_position, delta_json, status, baseline_status, days_reported, measured_at) "
        "VALUES($1, $2, '2026-12-01', '2026-12-07', $3, 300, 0.05, 5, 10, 280, 0.035, 6, "
        "'{}'::jsonb, $4, 'OK', $2, now() - $5::text::interval)",
        mutation_id,
        window,
        clicks,
        status,
        ago,
    )


async def _seed_ledger(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "INSERT INTO control_flags(scope, paused, reason, set_by) "
        "VALUES('global', true, 'incident drill', 'owner')"
    )
    await pool.execute(
        """
        INSERT INTO write_intents(mutation_id, workflow_id, mode, site_id, site_key, canonical_url,
            target_url, post_id, post_type, field, before_sha256, intended_sha256, fencing_token,
            state)
        VALUES('m-amb', 'wf', 'STAGING', 'a.example', 'a.example', 'a.example/shoes/',
               'https://a.example/shoes/', 7, 'posts', 'title', 'a', 'b', 1, 'AMBIGUOUS')
        """
    )
    await integration_health.record(
        [
            {"integration": "gsc", "scope": "*", "status": "FAILED", "detail": "HTTP 403"},
            {"integration": "wordpress", "scope": "b.example", "status": "DEGRADED"},
            {"integration": "postgres", "scope": "*", "status": "VERIFIED", "detail": "ok"},
        ]
    )
    await _opportunity(pool, "o-1", "a.example", "Fix the sitemap", "PRIORITIZED", 9)
    await _opportunity(pool, "o-2", "b.example", "Rewrite the title", "AUTHORIZED", 7)
    await _opportunity(pool, "o-3", "a.example", "Add FAQ schema", "PRIORITIZED", 5)
    await _opportunity(pool, "o-4", "b.example", "Refresh the guide", "EXECUTING", 3)
    await _opportunity(pool, "o-5", "a.example", "Unverified idea", "DISCOVERED", 10)
    await pool.execute(
        "INSERT INTO runs(run_id, objective, mode, status) VALUES('r-1', 'o', 'READ_ONLY', "
        "'RUNNING')"
    )
    await pool.execute(
        """
        INSERT INTO inference_attempts(attempt_id, role, tier, provider, model, fingerprint, state,
            reserved_usd, reserved_tokens, total_tokens, cost_usd, cost_basis)
        VALUES (gen_random_uuid(), 'judge', 'specialist', 'p', 'm-priced', 'f1', 'SUCCEEDED',
                0.1, 1500, 1200, 0.42, 'ACTUAL_USAGE'),
               (gen_random_uuid(), 'judge', 'specialist', 'p', 'm-priced', 'f2', 'RESERVED',
                0.08, 800, NULL, NULL, NULL)
        """
    )
    await _mutation(pool, "mu-ok", "https://a.example/shoes/")
    await _measurement(pool, "mu-ok", ago="1 hour")
    await _measurement(pool, "mu-ok", ago="3 days", window=14, clicks=99)  # older than 24 h
    await _mutation(pool, "mu-partial", "https://a.example/partial/")
    await _measurement(pool, "mu-partial", ago="2 hours", status="INCOMPLETE_WINDOW")
    await _mutation(pool, "mu-undone", "https://a.example/undone/", rolled_back=True)
    await _measurement(pool, "mu-undone", ago="30 minutes")


async def test_digest_composes_from_ledger_rows(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_ledger(database)
    settings = _enabled(
        monkeypatch,
        MODEL_PRICING_JSON=PRICING,
        MODEL_DAILY_BUDGET_USD="5",
        CONSOLE_PUBLIC_URL="https://hermes.example.com/console",
    )
    text = await digest.compose(settings, DAY)
    assert text == FIXTURE_DIGEST
    assert len(text.splitlines()) <= 12 and len(text) < digest.TELEGRAM_LIMIT


async def test_empty_ledger_and_unreadable_values_are_stated_not_invented(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _enabled(monkeypatch)  # no prices, no console URL
    text = await digest.compose(settings, DAY)
    assert text.splitlines() == [
        "Hermes digest 2026-12-14 (UTC): 1 blocker",
        "! INTEGRATION_HEALTH_UNKNOWN: No integration probe has run yet (ahcp-probe-integrations).",
        "Running now: nothing",
        "Approvals waiting: 0",
        "Top missions: none open",
        "Verified results (24 h): none measured",
        "Model spend today: 0 tokens (no prices set, so no USD)",
        "Integrations: unknown (no probe has run)",
    ]

    async def broken(_: Settings) -> dict[str, Any]:
        raise RuntimeError("status query failed")

    monkeypatch.setattr(system_status, "snapshot", broken)
    assert "Running now: unavailable" in (await digest.compose(settings, DAY)).splitlines()


def test_render_is_one_plain_line_per_value_and_capped() -> None:
    long_title = "Line one\nInjected line " + "x" * 400
    data = digest.DigestData(
        blockers=[],
        running={"analyses": 10, "model_calls": 0, "writes": 0},
        approvals_waiting=0,
        top_missions=[
            {"title": long_title, "site_id": "a.example", "state": "PRIORITIZED", "priority": 1}
        ],
        verified={"count": 0, "latest": None},
        spend={"usd": "0.25", "tokens": 5000, "unpriced_calls": 2, "limit_usd": "5"},
        priced=True,
        integrations=[{"integration": "gsc", "scope": "*", "status": "VERIFIED"}],
    )
    lines = digest.render(data, DAY, None).splitlines()
    assert lines[0] == "Hermes digest 2026-12-14 (UTC): no blockers"
    assert lines[1] == "Running now: 10+ analyses, 0 model calls, 0 writes"
    mission = lines[3]
    assert mission.startswith("Mission 1: Line one Injected line xxx") and mission.endswith("…")
    assert len(mission) <= digest.MAX_LINE
    assert lines[-2] == "Model spend today: 0.25 USD priced + 2 unpriced calls; 5,000 tokens in all"
    assert lines[-1] == "Integrations: none FAILED or DEGRADED (1 checked)"

    tokens_only = digest.render(
        digest.DigestData(spend={"usd": "0", "tokens": 12345, "limit_tokens": 1_000_000}),
        DAY,
        None,
    )
    assert (
        "Model spend today: 12,345 tokens of 1,000,000 token budget (no prices set, so no USD)"
        in (tokens_only.splitlines())
    )
    assert tokens_only.splitlines()[0] == "Hermes digest 2026-12-14 (UTC): blockers unavailable"


class FakeTelegram:
    """Stands in for TelegramClient.send_message; raises `error` once, then records sends."""

    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[tuple[int, str]] = []
        self.error = error

    async def __call__(self, _client: TelegramClient, chat_id: int, text: str) -> None:
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        self.sent.append((chat_id, text))


def _telegram(monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> FakeTelegram:
    fake = FakeTelegram(error)

    async def send_message(client: TelegramClient, chat_id: int, text: str) -> None:
        await fake(client, chat_id, text)

    monkeypatch.setattr(TelegramClient, "send_message", send_message)
    return fake


async def test_at_most_one_digest_per_utc_day_per_chat(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enabled(monkeypatch)
    fake = _telegram(monkeypatch)
    first = await send_daily_digest({"day": DAY, "workflow_id": "daily-digest-1"})
    again = await send_daily_digest({"day": DAY, "workflow_id": "daily-digest-2"})
    assert first == {"status": "DONE", "chats": {str(CHAT): "SENT"}}
    assert again == {"status": "DONE", "chats": {str(CHAT): "SKIPPED_SENT"}}
    assert [chat for chat, _ in fake.sent] == [CHAT]
    row = await database.fetchrow("SELECT * FROM digest_log")
    assert (row["status"], row["workflow_id"], str(row["digest_day"])) == (
        "SENT",
        "daily-digest-1",
        DAY,
    )
    assert re.fullmatch(r"[0-9a-f]{64}", row["message_sha256"])

    next_day = await send_daily_digest({"day": "2026-12-15", "workflow_id": None})
    assert next_day["chats"] == {str(CHAT): "SENT"} and len(fake.sent) == 2


async def test_refused_send_releases_the_claim_without_leaking_the_bot_url(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enabled(monkeypatch)
    request = httpx.Request("POST", f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage")
    refused = httpx.HTTPStatusError(
        f"Client error for url {request.url}", request=request, response=httpx.Response(429)
    )
    fake = _telegram(monkeypatch, refused)
    with pytest.raises(ApplicationError) as caught:
        await send_daily_digest({"day": DAY, "workflow_id": "wf"})
    message = str(caught.value)
    assert "HTTP 429" in message and BOT_TOKEN not in message and "telegram.org" not in message
    assert caught.value.__cause__ is None
    assert await database.fetchval("SELECT count(*) FROM digest_log") == 0
    # The Temporal retry sends it.
    retried = await send_daily_digest({"day": DAY, "workflow_id": "wf"})
    assert retried["chats"] == {str(CHAT): "SENT"} and len(fake.sent) == 1


async def test_send_that_may_have_reached_telegram_is_never_repeated(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enabled(monkeypatch)
    fake = _telegram(monkeypatch, httpx.ReadTimeout("timed out"))
    first = await send_daily_digest({"day": DAY, "workflow_id": "wf"})
    assert first["chats"] == {str(CHAT): "UNKNOWN"}
    second = await send_daily_digest({"day": DAY, "workflow_id": "wf"})
    assert second["chats"] == {str(CHAT): "SKIPPED_UNKNOWN"} and fake.sent == []
    row = await database.fetchrow("SELECT status, detail FROM digest_log")
    assert (row["status"], row["detail"]) == ("UNKNOWN", "ReadTimeout")


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"DAILY_DIGEST_ENABLED": "false"}, "DAILY_DIGEST_ENABLED=false"),
        ({"TELEGRAM_BOT_TOKEN": None}, "TELEGRAM_BOT_TOKEN unset"),
        ({"AUTONOMOUS_NOTIFICATION_CHAT_ID": None}, "AUTONOMOUS_NOTIFICATION_CHAT_ID unset"),
        ({"TELEGRAM_ALLOWED_USER_IDS": "1"}, "not in TELEGRAM_ALLOWED_USER_IDS"),
    ],
)
async def test_disabled_digest_reads_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str | None], reason: str
) -> None:
    # No database fixture: the disabled path must not touch the ledger or Telegram.
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/unreachable")
    _enabled(monkeypatch)
    for key, value in overrides.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    settings = get_settings()
    fake = _telegram(monkeypatch)
    result = await send_daily_digest({"day": DAY, "workflow_id": "wf"})
    assert result["status"] == "DISABLED" and reason in result["reason"]
    assert reason in (digest.disabled_reason(settings) or "")
    assert fake.sent == []


def test_recipients_are_the_allowlisted_notification_chat() -> None:
    base: dict[str, Any] = {"telegram_bot_token": "t", "daily_digest_enabled": True}
    private = Settings(
        **base, autonomous_notification_chat_id=CHAT, telegram_allowed_user_ids=f"7,{CHAT}"
    )
    assert digest.recipients(private) == [CHAT] and digest.disabled_reason(private) is None
    group = Settings(**base, autonomous_notification_chat_id=-100123, telegram_allowed_user_ids="7")
    assert digest.recipients(group) == [-100123]
    stranger = Settings(**base, autonomous_notification_chat_id=99, telegram_allowed_user_ids="7")
    assert digest.recipients(stranger) == []


def test_console_url_must_be_plain_http_url() -> None:
    assert Settings(console_public_url=" https://h.example/console ").console_public_url == (
        "https://h.example/console"
    )
    assert Settings(console_public_url="").console_public_url is None
    for bad in ("javascript:alert(1)", "https://u:p@h.example/", "https://h.example/a b"):
        with pytest.raises(ValueError):
            Settings(console_public_url=bad)


def test_digest_schedule_definition() -> None:
    def desired(**overrides: Any) -> sched.DesiredSchedule:
        config = Settings(temporal_task_queue="q", **overrides)
        return {d.schedule_id: d for d in sched.desired_schedules(config)}[sched.DIGEST_SCHEDULE_ID]

    off = desired()
    assert off.schedule.state.paused is True
    assert off.paused_reason == "DAILY_DIGEST_ENABLED=false"
    assert "paused: DAILY_DIGEST_ENABLED=false" in (off.schedule.state.note or "")
    spec = off.schedule.spec.intervals[0]
    assert (spec.every, spec.offset) == (timedelta(days=1), timedelta(hours=6))
    assert off.schedule.policy.overlap == ScheduleOverlapPolicy.SKIP
    action = off.schedule.action
    assert action.workflow == "DailyDigestWorkflow"  # type: ignore[attr-defined]
    assert action.id == sched.DIGEST_SCHEDULE_ID  # type: ignore[attr-defined]

    # Read-only: its gate is independent of autonomous growth being disabled.
    on = desired(
        daily_digest_enabled=True,
        daily_digest_hour_utc=9,
        telegram_bot_token="t",
        autonomous_notification_chat_id=-100123,
        autonomous_growth_enabled=False,
    )
    assert on.schedule.state.paused is False and on.paused_reason is None
    assert on.schedule.spec.intervals[0].offset == timedelta(hours=9)
    assert on.config_digest != off.config_digest


@activity.defn(name="send_daily_digest")
async def _fake_send(request: dict[str, Any]) -> dict[str, Any]:
    return {"status": "DONE", "request": request}


async def test_workflow_passes_the_utc_day_and_its_id() -> None:
    workflow_id = f"daily-digest-{uuid.uuid4().hex[:8]}"
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="digest",
            workflows=[DailyDigestWorkflow],
            activities=[_fake_send],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result = await env.client.execute_workflow(
            DailyDigestWorkflow.run, {}, id=workflow_id, task_queue="digest"
        )
    assert result["request"]["workflow_id"] == workflow_id
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", result["request"]["day"])
