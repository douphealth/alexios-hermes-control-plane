"""Inference gateway: the only path from an activity to a model provider.

Per call, in order:
1. Cache: a validated output for the identical request (role, provider, model, effort, prompts,
   output schema) is reused while fresh. Recorded as CACHE_HIT, cost 0.
2. Circuit breaker per provider and model: after repeated transient failures (timeouts, 429, 5xx,
   connection errors) calls are refused for a cool-down, then one probe is let through.
3. Single-flight across processes: one in-flight provider call per request fingerprint; identical
   concurrent requests wait for its cached output (SHARED_HIT).
4. Budget reservation in one serialized PostgreSQL transaction, before the call: daily USD, daily
   tokens, per-run USD and per-role 24h caps. It fails closed: an unpriced model under a USD
   budget, an exceeded cap or an unreachable database means no call.
5. The provider call, then accounting: actual usage priced from MODEL_PRICING_JSON (input tokens
   the provider served from its prompt cache at cached_input_per_mtok, which defaults to the full
   input price; reservations always assume no cache); unknown usage is charged at the
   reservation; a request the provider rejected before work (4xx) costs 0.
Every step writes one row to inference_attempts. Reservations a crashed worker left behind stay
charged (ABANDONED) and never silently free budget.
"""

import asyncio
import hashlib
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.models.base import Invocation
from alexios_hermes_control_plane.models.registry import ModelRegistry, ModelTarget
from alexios_hermes_control_plane.services.pricing import Price, parse_pricing, usd

logger = logging.getLogger("ahcp.inference")

FINGERPRINT_VERSION = "inference-v1"
_BUDGET_LOCK = 7_342_001  # pg_advisory_xact_lock key serializing budget reservations
_CHARGED = ("RESERVED", "SUCCEEDED", "FAILED", "ABANDONED")
_DAY_START = "date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
# Conservative token estimate for budget reservations: UTF-8 bytes / 3 (English text and JSON
# average about 4 bytes per token), plus a fixed per-request overhead.
_BYTES_PER_TOKEN = 3
_REQUEST_OVERHEAD_TOKENS = 64
_FLIGHT_POLL_SECONDS = 0.5

TIERS = {
    "verifier": "small",
    "diagnostician": "small",
    "chief_of_staff": "small",
    "strategist": "specialist",
    "implementer": "specialist",
    "judge": "specialist",
    "premium_reviewer": "premium",
}


class InferenceRefused(Exception):
    """A budget or policy refusal: retrying will not help until the budget window moves."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InferenceUnavailable(Exception):
    """A transient refusal (open circuit, single-flight wait exceeded): retry later."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Outcome[T: BaseModel]:
    output: T
    state: str
    attempt_id: str
    model: str
    provider: str
    tier: str
    invocation: Invocation[T] | None = None
    cost_usd: Decimal | None = None

    def telemetry(self) -> dict[str, Any]:
        """Token fields as the ledger stores them: cached outputs cost no new tokens."""
        inv = self.invocation
        fresh = inv is not None and self.state == "SUCCEEDED"
        return {
            "model": self.model,
            "provider_request_id": inv.provider_request_id if fresh and inv else None,
            "latency_ms": inv.latency_ms if fresh and inv else 0,
            "input_tokens": inv.input_tokens if fresh and inv else 0,
            "output_tokens": inv.output_tokens if fresh and inv else 0,
            "total_tokens": inv.total_tokens if fresh and inv else 0,
            "inference": {
                "attempt_id": self.attempt_id,
                "state": self.state,
                "tier": self.tier,
                "cost_usd": str(self.cost_usd) if self.cost_usd is not None else None,
            },
        }


# --- request identity --------------------------------------------------------------------------


def provider_label(target: ModelTarget) -> str:
    adapter = target.adapter
    base = str(getattr(adapter, "base_url", "") or getattr(adapter, "provider_base_url", ""))
    host = urlsplit(base).hostname or "default"
    return f"{type(adapter).__name__}@{host}"


def request_fingerprint(
    target: ModelTarget, role: str, system: str, user: str, response_model: type[BaseModel]
) -> str:
    material = {
        "v": FINGERPRINT_VERSION,
        "role": role,
        "provider": provider_label(target),
        "model": target.model,
        "effort": getattr(target.adapter, "reasoning_effort", None),
        "system": system,
        "user": user,
        "schema": response_model.__name__,
        "schema_json": response_model.model_json_schema(),
    }
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def estimate_tokens(
    target: ModelTarget, system: str, user: str, response_model: type[BaseModel], settings: Settings
) -> tuple[int, int]:
    """(input, output) tokens to reserve for one invocation, including adapter-level repeats."""
    schema = json.dumps(response_model.model_json_schema(), separators=(",", ":"))
    size = len(system.encode()) + len(user.encode()) + len(schema.encode())
    calls = int(getattr(target.adapter, "calls_per_invoke", 1))
    input_tokens = (math.ceil(size / _BYTES_PER_TOKEN) + _REQUEST_OVERHEAD_TOKENS) * calls
    cap = getattr(target.adapter, "max_tokens", None)
    output_cap = int(cap) if isinstance(cap, int) else settings.model_output_token_reserve
    return input_tokens, output_cap * calls


def price_for(model: str, pricing: dict[str, Price]) -> Price | None:
    return pricing.get(model)


def _usd(
    input_tokens: int, output_tokens: int, price: Price, cached_input_tokens: int | None = None
) -> Decimal:
    return usd(input_tokens, output_tokens, price, cached_input_tokens)


# --- circuit breaker (per worker process) -------------------------------------------------------


@dataclass
class _Breaker:
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False
    last_error: str | None = None


_breakers: dict[str, _Breaker] = {}


def breaker_state() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    return {
        key: {
            "failures": b.failures,
            "open": b.opened_at is not None,
            "open_for_seconds": round(now - b.opened_at) if b.opened_at is not None else None,
            "last_error": b.last_error,
        }
        for key, b in _breakers.items()
    }


def _breaker_admit(key: str, settings: Settings) -> None:
    breaker = _breakers.setdefault(key, _Breaker())
    if breaker.opened_at is None:
        return
    if time.monotonic() - breaker.opened_at < settings.inference_breaker_cooldown_seconds:
        raise InferenceUnavailable(f"CIRCUIT_OPEN: {key} ({breaker.last_error})")
    if breaker.probing:
        raise InferenceUnavailable(f"CIRCUIT_HALF_OPEN: {key} probe in flight")
    breaker.probing = True


def _breaker_record(
    key: str, *, ok: bool, transient: bool, error: str | None, settings: Settings
) -> None:
    breaker = _breakers.setdefault(key, _Breaker())
    was_probe = breaker.probing
    breaker.probing = False
    if ok:
        breaker.failures = 0
        breaker.opened_at = None
        breaker.last_error = None
        return
    if not transient:
        return
    breaker.failures += 1
    breaker.last_error = error
    if was_probe or breaker.failures >= settings.inference_breaker_failures:
        breaker.opened_at = time.monotonic()


def reset_breakers() -> None:
    _breakers.clear()


# --- failure classification ---------------------------------------------------------------------


def classify(exc: BaseException) -> tuple[str, bool, bool]:
    """(error_class, possibly_billed, transient). A request the provider refused before doing
    any work (4xx, failed connect) is not billed; anything else may have been."""
    status = getattr(exc, "status_code", None)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    name = type(exc).__name__
    if isinstance(status, int):
        if status == 429:
            return "RATE_LIMITED", False, True
        if 400 <= status < 500:
            return f"HTTP_{status}", False, False
        return f"HTTP_{status}", True, True
    if isinstance(exc, httpx.ConnectError) or name == "APIConnectionError":
        return "CONNECT_FAILED", False, True
    if isinstance(exc, httpx.TimeoutException | asyncio.TimeoutError) or name == "APITimeoutError":
        return "TIMEOUT", True, True
    if isinstance(exc, httpx.TransportError):
        return "TRANSPORT", True, True
    return f"INVALID_OUTPUT:{name}", True, False


# --- persistence --------------------------------------------------------------------------------


async def _record(
    *,
    attempt_id: str,
    run_id: str | None,
    role: str,
    tier: str,
    provider: str,
    model: str,
    fingerprint: str,
    state: str,
    reason: str | None = None,
    reserved_usd: Decimal | None = None,
    reserved_tokens: int = 0,
    connection: Any = None,
) -> None:
    executor = connection or await db.pool()
    await executor.execute(
        """
        INSERT INTO inference_attempts(
            attempt_id, run_id, role, tier, provider, model, fingerprint, state, reason,
            reserved_usd, reserved_tokens, cost_usd, finished_at
        ) VALUES($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,
                 CASE WHEN $8 IN ('REFUSED','CACHE_HIT','SHARED_HIT','SKIPPED') THEN 0 END,
                 CASE WHEN $8 = 'RESERVED' THEN NULL ELSE now() END)
        """,
        attempt_id,
        run_id,
        role,
        tier,
        provider,
        model,
        fingerprint,
        state,
        reason,
        reserved_usd,
        reserved_tokens,
    )


async def record_skip(role: str, reason: str, run_id: str | None = None) -> None:
    """A deterministic routing decision that avoided a model call (for savings measurement)."""
    await _record(
        attempt_id=str(uuid.uuid4()),
        run_id=run_id,
        role=role,
        tier=TIERS.get(role, "specialist"),
        provider="none",
        model="not-invoked",
        fingerprint="-",
        state="SKIPPED",
        reason=reason[:500],
    )


async def _cached(fingerprint: str) -> dict[str, Any] | None:
    connection_pool = await db.pool()
    value = await connection_pool.fetchval(
        "SELECT output_json FROM inference_cache WHERE fingerprint=$1 AND expires_at > now()",
        fingerprint,
    )
    if value is None:
        return None
    return value if isinstance(value, dict) else json.loads(value)


async def _store_cache(
    fingerprint: str, role: str, model: str, output: BaseModel, attempt_id: str, ttl_hours: int
) -> None:
    connection_pool = await db.pool()
    await connection_pool.execute(
        """
        INSERT INTO inference_cache(fingerprint, role, model, output_json, attempt_id, expires_at)
        VALUES($1,$2,$3,$4::jsonb,$5::uuid, now() + make_interval(hours => $6))
        ON CONFLICT (fingerprint) DO UPDATE SET output_json=EXCLUDED.output_json,
            attempt_id=EXCLUDED.attempt_id, created_at=now(), expires_at=EXCLUDED.expires_at
        """,
        fingerprint,
        role,
        model,
        output.model_dump_json(),
        attempt_id,
        ttl_hours,
    )


async def _claim_flight(fingerprint: str, holder: str, seconds: float) -> bool:
    connection_pool = await db.pool()
    claimed = await connection_pool.fetchval(
        """
        INSERT INTO inference_flights(fingerprint, holder, expires_at)
        VALUES($1, $2::uuid, now() + make_interval(secs => $3))
        ON CONFLICT (fingerprint) DO UPDATE
            SET holder=EXCLUDED.holder, expires_at=EXCLUDED.expires_at
            WHERE inference_flights.expires_at < now()
        RETURNING holder::text
        """,
        fingerprint,
        holder,
        float(seconds),
    )
    return bool(claimed == holder)


async def _release_flight(fingerprint: str, holder: str) -> None:
    connection_pool = await db.pool()
    await connection_pool.execute(
        "DELETE FROM inference_flights WHERE fingerprint=$1 AND holder=$2::uuid",
        fingerprint,
        holder,
    )


# --- budget reservation -------------------------------------------------------------------------

# Model spend recorded per agent result before the gateway existed (and still recorded alongside
# it). Counting the larger of the two never under-counts a day that straddles the upgrade.
_LEGACY_SPEND_TODAY = f"""
    SELECT coalesce(sum(cost_usd), 0) FROM agent_results WHERE created_at >= {_DAY_START}
"""


@dataclass
class _Reservation:
    usd: Decimal | None
    tokens: int
    price: Price | None
    caps: dict[str, Any] = field(default_factory=dict)


def role_caps(role: str, settings: Settings) -> tuple[int | None, int | None]:
    if role == "premium_reviewer":
        return settings.premium_review_max_calls_24h, settings.premium_review_max_tokens_24h
    return None, None


async def _reserve(
    *,
    attempt_id: str,
    run_id: str | None,
    role: str,
    tier: str,
    provider: str,
    model: str,
    fingerprint: str,
    input_tokens: int,
    output_tokens: int,
    settings: Settings,
) -> _Reservation:
    pricing = parse_pricing(settings.model_pricing_json)
    price = price_for(model, pricing)
    tokens = input_tokens + output_tokens
    usd = _usd(input_tokens, output_tokens, price) if price is not None else None
    usd_budgets = settings.model_daily_budget_usd is not None or (
        settings.model_run_budget_usd is not None and run_id is not None
    )
    max_calls, max_tokens = role_caps(role, settings)
    connection_pool = await db.pool()
    refusal: str | None = None
    async with connection_pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1)", _BUDGET_LOCK)
        await connection.execute(
            """
            UPDATE inference_attempts
               SET state='ABANDONED', cost_usd=reserved_usd, cost_basis='RESERVATION_ABANDONED',
                   finished_at=now(), reason=coalesce(reason, 'stale reservation')
             WHERE state='RESERVED' AND created_at < now() - make_interval(mins => $1)
            """,
            settings.inference_stale_reservation_minutes,
        )
        if usd_budgets and usd is None:
            refusal = f"PRICE_UNKNOWN: no MODEL_PRICING_JSON entry for {model}; USD budget set"
        if refusal is None and settings.model_daily_budget_usd is not None and usd is not None:
            spent = Decimal(
                str(
                    await connection.fetchval(
                        f"""
                        SELECT coalesce(sum(coalesce(cost_usd, reserved_usd, 0)), 0)
                          FROM inference_attempts
                         WHERE created_at >= {_DAY_START} AND state = ANY($1::text[])
                        """,
                        list(_CHARGED),
                    )
                )
            )
            spent = max(spent, Decimal(str(await connection.fetchval(_LEGACY_SPEND_TODAY))))
            limit = Decimal(str(settings.model_daily_budget_usd))
            if spent + usd > limit:
                refusal = f"DAILY_USD_BUDGET: spent+reserved {spent} + {usd} > {limit}"
        if refusal is None and settings.model_daily_token_budget is not None:
            used = int(
                await connection.fetchval(
                    f"""
                    SELECT coalesce(sum(coalesce(total_tokens, reserved_tokens)), 0)
                      FROM inference_attempts
                     WHERE created_at >= {_DAY_START} AND state = ANY($1::text[])
                    """,
                    list(_CHARGED),
                )
            )
            if used + tokens > settings.model_daily_token_budget:
                refusal = (
                    f"DAILY_TOKEN_BUDGET: {used} + {tokens} > {settings.model_daily_token_budget}"
                )
        if (
            refusal is None
            and settings.model_run_budget_usd is not None
            and run_id is not None
            and usd is not None
        ):
            run_spent = Decimal(
                str(
                    await connection.fetchval(
                        """
                        SELECT coalesce(sum(coalesce(cost_usd, reserved_usd, 0)), 0)
                          FROM inference_attempts
                         WHERE run_id=$1 AND state = ANY($2::text[])
                        """,
                        run_id,
                        list(_CHARGED),
                    )
                )
            )
            run_limit = Decimal(str(settings.model_run_budget_usd))
            if run_spent + usd > run_limit:
                refusal = f"RUN_USD_BUDGET: {run_spent} + {usd} > {run_limit}"
        if refusal is None and (max_calls is not None or max_tokens is not None):
            row = await connection.fetchrow(
                """
                SELECT count(*) AS calls,
                       coalesce(sum(coalesce(total_tokens, reserved_tokens)), 0) AS tokens
                  FROM inference_attempts
                 WHERE role=$1 AND created_at > now() - interval '24 hours'
                   AND state = ANY($2::text[])
                """,
                role,
                list(_CHARGED),
            )
            if max_calls is not None and int(row["calls"]) >= max_calls:
                refusal = f"ROLE_CALL_CAP: {role} {row['calls']}/{max_calls} in 24h"
            elif max_tokens is not None and int(row["tokens"]) + tokens > max_tokens:
                refusal = f"ROLE_TOKEN_CAP: {role} {row['tokens']} + {tokens} > {max_tokens}"
        await _record(
            attempt_id=attempt_id,
            run_id=run_id,
            role=role,
            tier=tier,
            provider=provider,
            model=model,
            fingerprint=fingerprint,
            state="REFUSED" if refusal else "RESERVED",
            reason=refusal,
            reserved_usd=usd,
            reserved_tokens=tokens,
            connection=connection,
        )
    if refusal is not None:
        raise InferenceRefused(refusal)
    return _Reservation(usd=usd, tokens=tokens, price=price)


async def _settle_success(
    attempt_id: str, reservation: _Reservation, invocation: Invocation[Any]
) -> Decimal | None:
    known = isinstance(invocation.input_tokens, int) and isinstance(invocation.output_tokens, int)
    if known and reservation.price is not None:
        cost: Decimal | None = _usd(
            int(invocation.input_tokens or 0),
            int(invocation.output_tokens or 0),
            reservation.price,
            invocation.cached_input_tokens,
        )
        basis = "ACTUAL_USAGE"
    elif known:
        cost, basis = None, "UNPRICED"
    else:
        cost, basis = reservation.usd, "RESERVATION_UNKNOWN_USAGE"
    total = invocation.total_tokens
    if total is None and known:
        total = int(invocation.input_tokens or 0) + int(invocation.output_tokens or 0)
    connection_pool = await db.pool()
    await connection_pool.execute(
        """
        UPDATE inference_attempts
           SET state='SUCCEEDED', input_tokens=$2, cached_input_tokens=$3, output_tokens=$4,
               total_tokens=$5, cost_usd=$6, cost_basis=$7, latency_ms=$8,
               provider_request_id=$9, cache_write_tokens=$10, finished_at=now()
         WHERE attempt_id=$1::uuid
        """,
        attempt_id,
        invocation.input_tokens,
        invocation.cached_input_tokens,
        invocation.output_tokens,
        total if known else None,
        cost,
        basis,
        invocation.latency_ms,
        invocation.provider_request_id,
        invocation.cache_write_tokens,
    )
    return cost


async def settled_cost(provider_request_id: str) -> tuple[bool, Decimal | None]:
    """(found, cost) of the successful attempt that made this provider request: the gateway's
    price, cached input included. Not found means the caller prices the tokens itself."""
    connection_pool = await db.pool()
    row = await connection_pool.fetchrow(
        """
        SELECT cost_usd FROM inference_attempts
         WHERE provider_request_id = $1 AND state = 'SUCCEEDED'
         ORDER BY finished_at DESC LIMIT 1
        """,
        provider_request_id,
    )
    if row is None:
        return False, None
    return True, Decimal(str(row["cost_usd"])) if row["cost_usd"] is not None else None


async def _settle_failure(
    attempt_id: str, reservation: _Reservation, error_class: str, billed: bool, detail: str
) -> None:
    connection_pool = await db.pool()
    await connection_pool.execute(
        """
        UPDATE inference_attempts
           SET state='FAILED', error_class=$2, reason=$3,
               cost_usd=$4, total_tokens=$5, cost_basis=$6, finished_at=now()
         WHERE attempt_id=$1::uuid
        """,
        attempt_id,
        error_class,
        detail[:500],
        reservation.usd if billed else Decimal(0),
        None if billed else 0,
        "RESERVATION_FAILED_CALL" if billed else "NOT_BILLED",
    )


# --- the gateway --------------------------------------------------------------------------------


def _run_id() -> str | None:
    try:
        from temporalio import activity

        return activity.info().workflow_id
    except RuntimeError:
        return None


async def invoke[T: BaseModel](
    role: str,
    *,
    system: str,
    user: str,
    response_model: type[T],
    prompt_cache_key: str | None = None,
    run_id: str | None = None,
    target: ModelTarget | None = None,
    settings: Settings | None = None,
) -> Outcome[T]:
    settings = settings or get_settings()
    target = target or ModelRegistry.shared(settings).get(role)
    run_id = run_id if run_id is not None else _run_id()
    tier = TIERS.get(role, "specialist")
    provider = provider_label(target)
    fingerprint = request_fingerprint(target, role, system, user, response_model)
    common: dict[str, Any] = {
        "run_id": run_id,
        "role": role,
        "tier": tier,
        "provider": provider,
        "model": target.model,
        "fingerprint": fingerprint,
    }
    cache_on = settings.inference_cache_ttl_hours > 0

    async def from_cache(state: str) -> Outcome[T] | None:
        cached = await _cached(fingerprint)
        if cached is None:
            return None
        attempt_id = str(uuid.uuid4())
        await _record(attempt_id=attempt_id, state=state, **common)
        return Outcome(
            response_model.model_validate(cached), state, attempt_id, target.model, provider, tier
        )

    if cache_on and (hit := await from_cache("CACHE_HIT")) is not None:
        return hit

    breaker_key = f"{provider}:{target.model}"
    attempt_id = str(uuid.uuid4())
    flight_seconds = float(getattr(target.adapter, "timeout", 180.0)) + 30.0
    holder = attempt_id
    if cache_on:
        deadline = time.monotonic() + flight_seconds + 5.0
        while not await _claim_flight(fingerprint, holder, flight_seconds):
            if (shared := await from_cache("SHARED_HIT")) is not None:
                return shared
            if time.monotonic() > deadline:
                raise InferenceUnavailable("SINGLE_FLIGHT_WAIT_EXCEEDED")
            await asyncio.sleep(_FLIGHT_POLL_SECONDS)
        # The holder before us may have finished between our cache read and our claim.
        if (shared := await from_cache("SHARED_HIT")) is not None:
            await _release_flight(fingerprint, holder)
            return shared
    try:
        try:
            _breaker_admit(breaker_key, settings)
        except InferenceUnavailable as exc:
            await _record(attempt_id=attempt_id, state="REFUSED", reason=exc.reason, **common)
            raise
        input_tokens, output_tokens = estimate_tokens(
            target, system, user, response_model, settings
        )
        try:
            reservation = await _reserve(
                attempt_id=attempt_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                settings=settings,
                **common,
            )
        except BaseException:
            _breakers.get(breaker_key, _Breaker()).probing = False
            raise
        try:
            invocation: Invocation[T] = await target.adapter.invoke_structured(  # type: ignore[assignment]
                model=target.model,
                system=system,
                user=user,
                response_model=response_model,
                prompt_cache_key=prompt_cache_key,
            )
            output = response_model.model_validate(invocation.output)
        except BaseException as exc:
            error_class, billed, transient = classify(exc)
            _breaker_record(
                breaker_key, ok=False, transient=transient, error=error_class, settings=settings
            )
            await asyncio.shield(
                _settle_failure(attempt_id, reservation, error_class, billed, str(exc))
            )
            raise
        _breaker_record(breaker_key, ok=True, transient=False, error=None, settings=settings)
        cost = await _settle_success(attempt_id, reservation, invocation)
        if cache_on:
            await _store_cache(
                fingerprint,
                role,
                target.model,
                output,
                attempt_id,
                settings.inference_cache_ttl_hours,
            )
        return Outcome(
            output, "SUCCEEDED", attempt_id, target.model, provider, tier, invocation, cost
        )
    finally:
        if cache_on:
            await asyncio.shield(_release_flight(fingerprint, holder))


# --- reporting ----------------------------------------------------------------------------------


async def spend_today() -> dict[str, Any]:
    """Charged model spend and tokens since UTC midnight (reservations in flight included).

    `unpriced_calls` counts charged calls with no price, so `usd` excludes their cost."""
    connection_pool = await db.pool()
    row = await connection_pool.fetchrow(
        f"""
        SELECT coalesce(sum(coalesce(cost_usd, reserved_usd, 0))
                        FILTER (WHERE state = ANY($1::text[])), 0) AS usd,
               coalesce(sum(coalesce(total_tokens, reserved_tokens))
                        FILTER (WHERE state = ANY($1::text[])), 0) AS tokens,
               count(*) FILTER (WHERE state = 'SUCCEEDED') AS calls,
               count(*) FILTER (WHERE state IN ('CACHE_HIT', 'SHARED_HIT', 'SKIPPED')) AS avoided,
               count(*) FILTER (WHERE state = 'REFUSED') AS refused,
               count(*) FILTER (WHERE state = 'FAILED') AS failed,
               count(*) FILTER (WHERE state = ANY($1::text[])
                                  AND coalesce(cost_usd, reserved_usd) IS NULL) AS unpriced,
               count(*) FILTER (WHERE state = 'SUCCEEDED' AND input_tokens IS NOT NULL
                                  AND cached_input_tokens IS NOT NULL) AS cache_reported,
               sum(input_tokens) FILTER (WHERE state = 'SUCCEEDED' AND input_tokens IS NOT NULL
                                  AND cached_input_tokens IS NOT NULL) AS cache_basis_input,
               sum(least(cached_input_tokens, input_tokens))
                   FILTER (WHERE state = 'SUCCEEDED' AND input_tokens IS NOT NULL
                             AND cached_input_tokens IS NOT NULL) AS cached_input
          FROM inference_attempts
         WHERE created_at >= {_DAY_START}
        """,
        list(_CHARGED),
    )
    legacy = Decimal(str(await connection_pool.fetchval(_LEGACY_SPEND_TODAY)))
    # Cached share only over calls whose provider reported cached tokens: a provider that does
    # not report them is missing data, not a 0% cache hit. None when no call reported them.
    basis = int(row["cache_basis_input"] or 0)
    cached = int(row["cached_input"] or 0)
    return {
        "usd": str(max(Decimal(str(row["usd"])), legacy)),
        "tokens": int(row["tokens"]),
        "calls": int(row["calls"]),
        "avoided": int(row["avoided"]),
        "refused": int(row["refused"]),
        "failed": int(row["failed"]),
        # Charged calls without a price: they add tokens but no USD.
        "unpriced_calls": int(row["unpriced"]),
        "cache_reported_calls": int(row["cache_reported"]),
        "cached_input_tokens": cached if row["cache_reported"] else None,
        "cached_input_share": round(cached / basis, 4) if basis > 0 else None,
    }


async def reconcile(stale_minutes: int | None = None) -> int:
    """Label reservations a crashed worker left open as ABANDONED (they stay charged)."""
    minutes = stale_minutes or get_settings().inference_stale_reservation_minutes
    connection_pool = await db.pool()
    result = await connection_pool.execute(
        """
        UPDATE inference_attempts
           SET state='ABANDONED', cost_usd=reserved_usd, cost_basis='RESERVATION_ABANDONED',
               finished_at=now(), reason=coalesce(reason, 'stale reservation')
         WHERE state='RESERVED' AND created_at < now() - make_interval(mins => $1)
        """,
        minutes,
    )
    await connection_pool.execute("DELETE FROM inference_cache WHERE expires_at < now()")
    await connection_pool.execute("DELETE FROM inference_flights WHERE expires_at < now()")
    return int(result.split()[-1]) if result else 0
