"""Inference gateway: fail-closed budget reservations, accounting, cache, single-flight, breaker."""

import asyncio
import json
from decimal import Decimal
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from pydantic import BaseModel

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models.base import Invocation, ModelAdapter
from alexios_hermes_control_plane.models.registry import ModelTarget
from alexios_hermes_control_plane.services import inference


class Answer(BaseModel):
    text: str


class FakeAdapter(ModelAdapter[Any]):
    def __init__(
        self,
        *,
        delay: float = 0.0,
        error: BaseException | None = None,
        usage: tuple[int, int] | None = (100, 50),
        max_tokens: int = 100,
    ) -> None:
        self.calls = 0
        self.delay = delay
        self.error = error
        self.usage = usage
        self.max_tokens = max_tokens
        self.timeout = 5.0
        self.base_url = "https://fake.test/v1"

    async def invoke_structured(
        self,
        *,
        model: str,
        system: str,
        user: str,
        response_model: type[Any],
        prompt_cache_key: str | None = None,
    ) -> Invocation[Any]:
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        output = response_model.model_validate({"text": f"answer to {user}"})
        if self.usage is None:
            return Invocation(output=output, latency_ms=1)
        return Invocation(
            output=output,
            latency_ms=1,
            input_tokens=self.usage[0],
            output_tokens=self.usage[1],
            total_tokens=sum(self.usage),
            provider_request_id="req-1",
        )


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


async def _call(adapter: FakeAdapter, user: str, *, role: str = "strategist", run: str = "run-1"):
    return await inference.invoke(
        role,
        system="sys",
        user=user,
        response_model=Answer,
        run_id=run,
        target=ModelTarget(adapter, "m"),
        settings=get_settings(),
    )


async def _rows(database: asyncpg.Pool) -> list[dict[str, Any]]:
    rows = await database.fetch("SELECT * FROM inference_attempts ORDER BY created_at")
    return [dict(row) for row in rows]


def _reserve_usd(adapter: FakeAdapter, user: str, price: Decimal) -> Decimal:
    settings = get_settings()
    tokens_in, tokens_out = inference.estimate_tokens(
        ModelTarget(adapter, "m"), "sys", user, Answer, settings
    )
    return (Decimal(tokens_in + tokens_out) * price / Decimal(1_000_000)).quantize(
        Decimal("0.000001")
    )


async def test_concurrent_reservations_never_exceed_the_daily_budget(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    price = Decimal(1000)  # USD per million tokens, input and output alike
    _env(
        monkeypatch,
        MODEL_PRICING_JSON=json.dumps({"m": {"input_per_mtok": 1000, "output_per_mtok": 1000}}),
        INFERENCE_CACHE_TTL_HOURS="0",
    )
    adapter = FakeAdapter(delay=0.2, usage=None)  # unknown usage: charged at the reservation
    users = [f"question {n:02d}" for n in range(10)]
    each = _reserve_usd(adapter, users[0], price)
    monkeypatch.setenv("MODEL_DAILY_BUDGET_USD", str(each * 3 + each / 2))
    get_settings.cache_clear()

    results = await asyncio.gather(*(_call(adapter, u) for u in users), return_exceptions=True)

    succeeded = [r for r in results if isinstance(r, inference.Outcome)]
    refused = [r for r in results if isinstance(r, inference.InferenceRefused)]
    assert len(succeeded) == 3 and len(refused) == 7 and adapter.calls == 3
    assert all(r.reason.startswith("DAILY_USD_BUDGET") for r in refused)
    charged = await database.fetchval(
        "SELECT sum(cost_usd) FROM inference_attempts WHERE state='SUCCEEDED'"
    )
    assert Decimal(charged) == each * 3
    assert {r["cost_basis"] for r in await _rows(database) if r["state"] == "SUCCEEDED"} == {
        "RESERVATION_UNKNOWN_USAGE"
    }


async def test_unpriced_model_is_refused_before_any_call(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(
        monkeypatch,
        MODEL_PRICING_JSON=json.dumps({"other": {"input_per_mtok": 1, "output_per_mtok": 1}}),
        MODEL_DAILY_BUDGET_USD="5",
    )
    adapter = FakeAdapter()
    with pytest.raises(inference.InferenceRefused, match="PRICE_UNKNOWN"):
        await _call(adapter, "q")
    assert adapter.calls == 0
    [row] = await _rows(database)
    assert row["state"] == "REFUSED" and row["cost_usd"] == 0


async def test_unreachable_ledger_fails_closed(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, INFERENCE_CACHE_TTL_HOURS="0")

    async def down(dsn: str | None = None) -> Any:
        raise ConnectionRefusedError("ledger down")

    monkeypatch.setattr(inference.db, "pool", down)
    adapter = FakeAdapter()
    with pytest.raises(ConnectionRefusedError):
        await _call(adapter, "q")
    assert adapter.calls == 0


async def test_daily_token_budget_needs_no_pricing(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeAdapter(usage=(900, 100))  # the first call uses 1000 tokens
    _env(monkeypatch, INFERENCE_CACHE_TTL_HOURS="0")
    tokens_in, tokens_out = inference.estimate_tokens(
        ModelTarget(adapter, "m"), "sys", "q1", Answer, get_settings()
    )
    _env(monkeypatch, MODEL_DAILY_TOKEN_BUDGET=str(tokens_in + tokens_out + 999))
    first = await _call(adapter, "q1")
    assert first.state == "SUCCEEDED"
    with pytest.raises(inference.InferenceRefused, match="DAILY_TOKEN_BUDGET"):
        await _call(adapter, "q2")
    assert adapter.calls == 1


async def test_actual_usage_is_priced(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(
        monkeypatch,
        MODEL_PRICING_JSON=json.dumps({"m": {"input_per_mtok": 2, "output_per_mtok": 10}}),
        MODEL_DAILY_BUDGET_USD="5",
    )
    outcome = await _call(FakeAdapter(usage=(1000, 500)), "q")
    assert outcome.cost_usd == Decimal("0.007000")
    [row] = await _rows(database)
    assert (row["input_tokens"], row["output_tokens"], row["total_tokens"]) == (1000, 500, 1500)
    assert row["cost_basis"] == "ACTUAL_USAGE" and row["provider_request_id"] == "req-1"


async def test_rate_limit_is_not_billed_but_timeout_is(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(
        monkeypatch,
        MODEL_PRICING_JSON=json.dumps({"m": {"input_per_mtok": 1000, "output_per_mtok": 1000}}),
        MODEL_DAILY_BUDGET_USD="100",
        INFERENCE_CACHE_TTL_HOURS="0",
    )
    request = httpx.Request("POST", "https://fake.test/v1/responses")
    limited = httpx.HTTPStatusError(
        "429", request=request, response=httpx.Response(429, request=request)
    )
    with pytest.raises(httpx.HTTPStatusError):
        await _call(FakeAdapter(error=limited), "a")
    with pytest.raises(httpx.ReadTimeout):
        await _call(FakeAdapter(error=httpx.ReadTimeout("slow", request=request)), "b")
    limited_row, timeout_row = await _rows(database)
    assert limited_row["error_class"] == "RATE_LIMITED" and limited_row["cost_usd"] == 0
    assert timeout_row["error_class"] == "TIMEOUT"
    assert timeout_row["cost_usd"] == timeout_row["reserved_usd"] > 0


async def test_identical_request_is_served_from_cache(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    adapter = FakeAdapter()
    first = await _call(adapter, "same")
    second = await _call(adapter, "same", run="run-2")
    assert adapter.calls == 1
    assert (first.state, second.state) == ("SUCCEEDED", "CACHE_HIT")
    assert second.output == first.output and second.telemetry()["total_tokens"] == 0
    assert [r["state"] for r in await _rows(database)] == ["SUCCEEDED", "CACHE_HIT"]


async def test_concurrent_identical_requests_make_one_provider_call(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    adapter = FakeAdapter(delay=0.6)
    results = await asyncio.gather(*(_call(adapter, "same", run=f"r{n}") for n in range(3)))
    assert adapter.calls == 1
    assert sorted(r.state for r in results) == ["SHARED_HIT", "SHARED_HIT", "SUCCEEDED"]
    assert await database.fetchval("SELECT count(*) FROM inference_flights") == 0


async def test_failed_flight_lets_the_next_caller_try(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    with pytest.raises(ValueError):
        await _call(FakeAdapter(error=ValueError("bad json")), "same")
    retry = await _call(FakeAdapter(), "same")
    assert retry.state == "SUCCEEDED"


async def test_circuit_opens_after_transient_failures_then_probes(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, INFERENCE_BREAKER_FAILURES="2", INFERENCE_CACHE_TTL_HOURS="0")
    request = httpx.Request("POST", "https://fake.test/v1/responses")
    broken = FakeAdapter(error=httpx.ConnectError("down", request=request))
    for user in ("a", "b"):
        with pytest.raises(httpx.ConnectError):
            await _call(broken, user)
    with pytest.raises(inference.InferenceUnavailable, match="CIRCUIT_OPEN"):
        await _call(broken, "c")
    assert broken.calls == 2
    key = next(iter(inference.breaker_state()))
    breaker = inference._breakers[key]
    assert breaker.opened_at is not None
    breaker.opened_at -= get_settings().inference_breaker_cooldown_seconds + 1  # cool-down over
    healthy = FakeAdapter()
    assert (await _call(healthy, "d")).state == "SUCCEEDED"  # the probe closes the circuit
    assert inference.breaker_state()[key]["open"] is False
    refused = [r for r in await _rows(database) if r["state"] == "REFUSED"]
    assert len(refused) == 1 and refused[0]["reason"].startswith("CIRCUIT_OPEN")


async def test_invalid_output_does_not_trip_the_breaker(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, INFERENCE_BREAKER_FAILURES="1", INFERENCE_CACHE_TTL_HOURS="0")
    with pytest.raises(ValueError):
        await _call(FakeAdapter(error=ValueError("schema")), "a")
    assert (await _call(FakeAdapter(), "b")).state == "SUCCEEDED"


async def test_stale_reservations_stay_charged(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch)
    await database.execute(
        """
        INSERT INTO inference_attempts(attempt_id, role, tier, provider, model, fingerprint,
            state, reserved_usd, reserved_tokens, created_at)
        VALUES(gen_random_uuid(), 'judge', 'specialist', 'p', 'm', 'f', 'RESERVED', 0.5, 900,
               now() - interval '2 hours')
        """
    )
    assert await inference.reconcile(30) == 1
    row = await database.fetchrow("SELECT state, cost_usd, cost_basis FROM inference_attempts")
    assert (row["state"], row["cost_usd"], row["cost_basis"]) == (
        "ABANDONED",
        Decimal("0.500000"),
        "RESERVATION_ABANDONED",
    )
    spend = await inference.spend_today()
    assert spend["usd"] == "0.500000" and spend["tokens"] == 900


async def test_premium_role_has_a_hard_daily_call_cap(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env(monkeypatch, PREMIUM_REVIEW_MAX_CALLS_24H="1", INFERENCE_CACHE_TTL_HOURS="0")
    adapter = FakeAdapter()
    assert (await _call(adapter, "a", role="premium_reviewer")).tier == "premium"
    with pytest.raises(inference.InferenceRefused, match="ROLE_CALL_CAP"):
        await _call(adapter, "b", role="premium_reviewer")
    assert adapter.calls == 1


async def test_per_run_budget(database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> None:
    price = Decimal(1000)
    _env(
        monkeypatch,
        MODEL_PRICING_JSON=json.dumps({"m": {"input_per_mtok": 1000, "output_per_mtok": 1000}}),
        INFERENCE_CACHE_TTL_HOURS="0",
    )
    adapter = FakeAdapter(usage=None)
    each = _reserve_usd(adapter, "q1", price)
    _env(monkeypatch, MODEL_RUN_BUDGET_USD=str(each * Decimal("1.5")))
    await _call(adapter, "q1", run="run-a")
    with pytest.raises(inference.InferenceRefused, match="RUN_USD_BUDGET"):
        await _call(adapter, "q2", run="run-a")
    assert (await _call(adapter, "q3", run="run-b")).state == "SUCCEEDED"
