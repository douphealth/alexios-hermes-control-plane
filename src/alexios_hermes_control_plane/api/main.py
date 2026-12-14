"""HTTP API. Every /v1 route needs a scoped bearer token or an operator console session
(api/security.py, api/web.py); POSTs that start work accept a principal-scoped Idempotency-Key;
requests are rate limited and audited; errors and audit details are redacted. /healthz is public
and reveals no configuration. /console serves the operator console page."""

import asyncio
import hmac
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, get_args

import uvicorn
from fastapi import Body, FastAPI, Header, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.api import web
from alexios_hermes_control_plane.api.body_limit import BodyLimit
from alexios_hermes_control_plane.api.security import (
    Principal,
    audit,
    client_address,
    idempotency_abandon,
    idempotency_claim,
    idempotency_complete,
    request_digest,
    require,
    scope_key,
)
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import PortfolioRunRequest, RunMode
from alexios_hermes_control_plane.services import (
    controls,
    inference,
    integration_health,
    learning,
    opportunities,
    system_status,
)
from alexios_hermes_control_plane.services.capabilities import capabilities
from alexios_hermes_control_plane.services.ledger import Ledger
from alexios_hermes_control_plane.services.redaction import install_log_redaction, redact
from alexios_hermes_control_plane.services.telegram import (
    TelegramClient,
    parse_feedback_command,
    parse_portfolio_command,
)
from alexios_hermes_control_plane.services.temporal import WorkflowService, temporal_ready

logger = logging.getLogger("ahcp.api")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    install_log_redaction()
    try:
        yield
    finally:
        await db.close_pools()


app = FastAPI(title="Alexios Hermes Control Plane", version="0.5.0", lifespan=lifespan)
MAX_BODY_BYTES = 256 * 1024
app.add_middleware(BodyLimit, max_bytes=MAX_BODY_BYTES)
RUN_ID = r"^[A-Za-z0-9._:-]{1,128}$"
_AUDITED_PREFIXES = ("/v1/", "/telegram/", "/console/session")
RUNS_READ = require("runs:read")
RUNS_WRITE = require("runs:write")
FEEDBACK_WRITE = require("feedback:write")
CONTROLS_READ = require("controls:read")
CONTROLS_WRITE = require("controls:write")
Verdict = Literal["ADOPTED", "REJECTED", "EXECUTED_VERIFIED", "EXECUTED_NO_SIGNAL", "PARTIAL"]


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intervention_rank: int = Field(ge=1, le=3)
    verdict: Verdict
    outcome_note: str | None = Field(default=None, max_length=2000)


class FlagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool
    reason: str = Field(min_length=3, max_length=500)


class AuthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: str = Field(min_length=3, max_length=255)
    url_prefix: str | None = Field(default=None, max_length=2000)
    mutation_types: list[str] = Field(default_factory=lambda: ["TITLE"], max_length=2)
    max_mutations: int = Field(ge=1, le=20)
    expires_in_hours: int = Field(default=24, ge=1, le=72)
    reason: str = Field(min_length=3, max_length=500)


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resolution: controls.Resolution
    note: str = Field(min_length=3, max_length=1000)


@app.middleware("http")
async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    request_id = request.headers.get("x-request-id", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", request_id):
        request_id = uuid.uuid4().hex
    request.state.request_id = request_id
    request.state.principal = None
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
        response: Response = JSONResponse({"detail": "Request body too large"}, status_code=413)
    else:
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - never leak internals; log redacted
            logger.error("unhandled %s %s: %s", request.method, request.url.path, redact(exc))
            response = JSONResponse(
                {"detail": "Internal error", "request_id": request_id}, status_code=500
            )
    response.headers["X-Request-ID"] = request_id
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if web.is_console_path(request.url.path):
        response.headers.update(web.CONSOLE_HEADERS)
    if request.url.path.startswith(_AUDITED_PREFIXES):
        route = request.scope.get("route")
        try:
            await audit(
                request_id,
                request.state.principal,
                request.method,
                getattr(route, "path", request.url.path),
                response.status_code,
                client_address(request),
            )
        except Exception as exc:  # noqa: BLE001 - the request already happened; record failure
            logger.error("audit write failed for %s: %s", request_id, redact(exc))
    return response


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        {"detail": redact(exc.detail), "request_id": getattr(request.state, "request_id", None)},
        status_code=exc.status_code,
        headers=exc.headers,
    )


app.include_router(web.router)


@app.get("/healthz")
async def healthz() -> dict[str, object]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(response: Response) -> dict[str, object]:
    settings = get_settings()

    async def database() -> bool:
        try:
            return bool(await (await db.pool()).fetchval("SELECT 1") == 1)
        except Exception:  # noqa: BLE001 - readiness reports, never raises
            return False

    database_ok, temporal_ok = await asyncio.gather(
        asyncio.wait_for(database(), 3.0),
        asyncio.wait_for(temporal_ready(settings), 3.0),
        return_exceptions=True,
    )
    checks = {"database": database_ok is True, "temporal": temporal_ok is True}
    ready = all(checks.values())
    response.status_code = 200 if ready else 503
    return {"status": "ready" if ready else "not_ready", **checks}


async def _ledger() -> Ledger:
    return Ledger(get_settings().database_url, pool=await db.pool())


@app.post("/v1/runs/portfolio", status_code=status.HTTP_202_ACCEPTED)
async def start_portfolio_run(
    body: PortfolioRunRequest,
    principal: Principal = RUNS_WRITE,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    scoped = None
    if idempotency_key:
        scoped = scope_key(principal, "runs.portfolio", idempotency_key)
        replay = await idempotency_claim(scoped, request_digest(body.model_dump(mode="json")))
        if replay is not None:
            return {**replay, "idempotent_replay": True}
    try:
        run_id = await WorkflowService(get_settings()).start_portfolio_run(
            body, idempotency_key=scoped
        )
    except PermissionError as exc:
        if scoped:
            await idempotency_abandon(scoped)
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except BaseException:
        if scoped:
            await idempotency_abandon(scoped)
        raise
    result = {"run_id": run_id, "status": "STARTED"}
    if scoped:
        await idempotency_complete(scoped, 202, result)
    return result


@app.get("/v1/runs/{run_id}")
async def get_run(
    run_id: str = Path(pattern=RUN_ID), principal: Principal = RUNS_READ
) -> dict[str, object]:
    result = await (await _ledger()).get_run(run_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return result


@app.post("/v1/runs/{run_id}/feedback", status_code=status.HTTP_202_ACCEPTED)
async def submit_feedback(
    payload: FeedbackRequest,
    run_id: str = Path(pattern=RUN_ID),
    principal: Principal = FEEDBACK_WRITE,
) -> dict[str, str]:
    """Operator verdict on a chosen intervention; feeds the memory future runs ingest."""
    ledger = await _ledger()
    if await ledger.get_run(run_id) is None:
        raise HTTPException(status_code=404, detail="Run not found")
    await ledger.record_feedback(
        run_id, payload.intervention_rank, payload.verdict, payload.outcome_note or None
    )
    return {"run_id": run_id, "status": "RECORDED"}


def _context(request: Request) -> dict[str, Any]:
    return {"request_id": request.state.request_id, "client_ip": client_address(request)}


@app.get("/v1/controls")
async def get_controls(principal: Principal = CONTROLS_READ) -> dict[str, Any]:
    return {
        **await controls.snapshot(),
        "production_writes_enabled": get_settings().allow_production_writes,
    }


@app.put("/v1/controls/kill-switch")
async def set_kill_switch(
    request: Request, payload: FlagRequest, principal: Principal = CONTROLS_WRITE
) -> dict[str, Any]:
    return await controls.set_flag(
        "global", payload.paused, payload.reason, principal.name, _context(request)
    )


@app.put("/v1/controls/sites/{site}")
async def set_site_pause(
    request: Request,
    payload: FlagRequest,
    site: str = Path(min_length=3, max_length=255),
    principal: Principal = CONTROLS_WRITE,
) -> dict[str, Any]:
    try:
        return await controls.set_flag(
            site, payload.paused, payload.reason, principal.name, _context(request)
        )
    except controls.ControlError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/v1/controls/authorizations", status_code=status.HTTP_201_CREATED)
async def create_authorization(
    request: Request,
    payload: AuthorizationRequest,
    principal: Principal = CONTROLS_WRITE,
) -> dict[str, Any]:
    """A bounded, expiring production budget. It does not enable production writes by itself:
    ALLOW_PRODUCTION_WRITES must also be true and every write still needs a reservation."""
    try:
        return await controls.create_authorization(
            **payload.model_dump(), actor=principal.name, context=_context(request)
        )
    except ValueError as exc:  # ControlError is a ValueError
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.delete("/v1/controls/authorizations/{authorization_id}")
async def revoke_authorization(
    request: Request,
    authorization_id: int = Path(ge=1),
    principal: Principal = CONTROLS_WRITE,
) -> dict[str, Any]:
    revoked = await controls.revoke_authorization(
        authorization_id, principal.name, _context(request)
    )
    if not revoked:
        raise HTTPException(status_code=404, detail="No active authorization with that id")
    return {"id": authorization_id, "revoked": True}


@app.get("/v1/writes")
async def list_writes(
    state: str | None = Query(default=None, pattern=r"^[A-Z_]{3,30}$"),
    limit: int = Query(default=50, ge=1, le=500),
    principal: Principal = CONTROLS_READ,
) -> dict[str, Any]:
    return {"writes": await controls.list_intents(state, limit)}


@app.post("/v1/writes/{mutation_id}/resolve")
async def resolve_write(
    request: Request,
    payload: ResolveRequest,
    mutation_id: str = Path(pattern=RUN_ID),
    principal: Principal = CONTROLS_WRITE,
) -> dict[str, Any]:
    try:
        return await controls.resolve_intent(
            mutation_id, payload.resolution, payload.note, principal.name, _context(request)
        )
    except controls.ControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/v1/capabilities")
async def list_capabilities(principal: Principal = RUNS_READ) -> dict[str, Any]:
    """Integration contracts and whether this process holds their configuration.

    With credential isolation the API process holds no integration secrets, so `configured` here
    describes the API process only; /v1/integrations/health reports what a real probe verified
    from the worker side."""
    return {
        "capabilities": capabilities(get_settings()),
        "scope": "configuration visible to the API process",
        "verified_status": "/v1/integrations/health",
    }


@app.get("/v1/console/summary")
async def console_summary(principal: Principal = RUNS_READ) -> dict[str, Any]:
    """One read for an operator console: what needs a decision now, measured results, spend
    and verified integration health. Every number comes from a stored record; missing data is
    reported as missing, never as zero."""
    settings = get_settings()
    ledger = await _ledger()
    recent, control_state, writes = await asyncio.gather(
        ledger.recent_runs(10), controls.snapshot(), controls.list_intents(None, 200)
    )
    health, spend, open_items, results = await asyncio.gather(
        integration_health.snapshot(),
        inference.spend_today(),
        opportunities.listing(opportunities.OPEN, 200),
        outcome_results(40),
    )
    unresolved = set(control_state["unresolved_states"])
    attention = [w for w in writes if w["state"] in unresolved]
    # A holdout is never offered for authorization nor worked on (services/opportunities.py).
    missions = [
        o
        for o in open_items
        if o["state"] in ("PRIORITIZED", "AUTHORIZED", "EXECUTING") and not o["holdout"]
    ]
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "blockers": _blockers(settings, control_state, attention, health, spend),
        "top_missions": missions[:3],
        "approvals": [o for o in open_items if o["state"] == "PRIORITIZED" and not o["holdout"]],
        "opportunities": open_items,
        "results": results,
        "model_spend": {
            **spend,
            "limit_usd": (
                str(settings.model_daily_budget_usd)
                if settings.model_daily_budget_usd is not None
                else None
            ),
            "limit_tokens": settings.model_daily_token_budget,
        },
        "integration_health": health,
        "recent_runs": recent,
        "controls": control_state,
        "attention": attention,
        "production_writes_enabled": settings.allow_production_writes,
        "capabilities": capabilities(settings),
    }


def _blockers(
    settings: Any,
    control_state: dict[str, Any],
    attention: list[dict[str, Any]],
    health: list[dict[str, Any]],
    spend: dict[str, Any],
) -> list[dict[str, str]]:
    """Deterministic, record-backed blockers for the default view."""
    out: list[dict[str, str]] = []
    for flag in control_state.get("flags", []):
        if flag.get("paused") and flag.get("scope") == "global":
            out.append(
                {
                    "code": "KILL_SWITCH_ON",
                    "severity": "CRITICAL",
                    "detail": f"All writes paused: {flag.get('reason') or 'no reason given'}",
                }
            )
    for write in attention:
        out.append(
            {
                "code": "UNRESOLVED_WRITE",
                "severity": "CRITICAL",
                "detail": f"{write.get('mutation_id')} is {write.get('state')} on "
                f"{write.get('target_url') or write.get('site_id')}",
            }
        )
    for item in health:
        if item["status"] in ("FAILED", "DEGRADED"):
            out.append(
                {
                    "code": f"INTEGRATION_{item['status']}",
                    "severity": "CRITICAL" if item["status"] == "FAILED" else "WARNING",
                    "detail": f"{item['integration']} ({item['scope']}): "
                    f"{item.get('detail') or ''}",
                }
            )
    if not health:
        out.append(
            {
                "code": "INTEGRATION_HEALTH_UNKNOWN",
                "severity": "WARNING",
                "detail": "No integration probe has run yet (ahcp-probe-integrations).",
            }
        )
    limit = settings.model_daily_budget_usd
    if limit is not None and float(spend["usd"]) >= float(limit):
        out.append(
            {
                "code": "MODEL_BUDGET_EXHAUSTED",
                "severity": "WARNING",
                "detail": f"{spend['usd']} USD of {limit} USD spent today.",
            }
        )
    return out


async def outcome_results(limit: int) -> list[dict[str, Any]]:
    """Measured 7/14/28-day windows of executed changes, as stored (no derived claims)."""
    rows = await (await db.pool()).fetch(
        """
        SELECT m.mutation_id, a.site_id, a.target_url, a.mutation_type, a.rolled_back,
               m.window_days, m.status, m.baseline_status, m.period_start, m.period_end,
               m.clicks, m.impressions, m.ctr, m.position,
               m.baseline_clicks, m.baseline_impressions, m.baseline_ctr, m.baseline_position,
               m.delta_json, m.measured_at
          FROM autonomous_measurements m
          JOIN autonomous_mutations a USING (mutation_id)
         ORDER BY m.measured_at DESC
         LIMIT $1
        """,
        limit,
    )
    out = []
    for row in rows:
        item = dict(row)
        for key in ("period_start", "period_end", "measured_at"):
            item[key] = item[key].isoformat() if item[key] else None
        if isinstance(item.get("delta_json"), str):
            item["delta_json"] = json.loads(item["delta_json"])
        out.append(item)
    return out


class OpportunityDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["AUTHORIZED", "REJECTED"]
    note: str = Field(min_length=3, max_length=1000)


@app.get("/v1/opportunities")
async def list_opportunities(
    state: str | None = Query(default=None, max_length=200),
    site: str | None = Query(default=None, max_length=255),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = RUNS_READ,
) -> dict[str, Any]:
    """Opportunities by priority. Each carries its ownership `scope`, the `owner_engine` of that
    scope (null when unknown or unowned), how it was handed over (`dispatch_state`,
    `dispatch_ref`, `completed_ref`; services/dispatch.py) and whether it is a measurement
    `holdout` (never authorized)."""
    states = tuple(s for s in state.split(",") if s) if state else None
    if states and not set(states) <= set(opportunities.TRANSITIONS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown state")
    return {"opportunities": await opportunities.listing(states, limit, site)}


@app.get("/v1/opportunities/{opportunity_id}")
async def get_opportunity(
    opportunity_id: str = Path(min_length=3, max_length=128), principal: Principal = RUNS_READ
) -> dict[str, Any]:
    rows = [
        o for o in await opportunities.listing(None, 500) if o["opportunity_id"] == opportunity_id
    ]
    if not rows:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "opportunity not found")
    return {**rows[0], "history": await opportunities.history(opportunity_id)}


@app.post("/v1/opportunities/{opportunity_id}/decision")
async def decide_opportunity(
    payload: OpportunityDecision,
    opportunity_id: str = Path(min_length=3, max_length=128),
    principal: Principal = CONTROLS_WRITE,
) -> dict[str, Any]:
    """A person's decision on a prioritized opportunity. AUTHORIZED approves the mission for
    planning; it never authorizes a production write by itself. When another engine owns the
    work, Hermes hands it to that engine at its next analysis run and writes nothing itself.
    AUTHORIZED is refused (409) for a measurement holdout."""
    try:
        return await opportunities.decide(
            opportunity_id, payload.decision, principal.name, payload.note
        )
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "opportunity not found") from exc
    except opportunities.InvalidTransition as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@app.get("/v1/integrations/health")
async def get_integration_health(principal: Principal = RUNS_READ) -> dict[str, Any]:
    return {"integrations": await integration_health.snapshot()}


@app.get("/v1/system/status")
async def get_system_status(principal: Principal = RUNS_READ) -> dict[str, Any]:
    """What is running now and what happened last, from ledger rows only."""
    return await system_status.snapshot(get_settings())


@app.get("/v1/learning")
async def get_learning(principal: Principal = RUNS_READ) -> dict[str, Any]:
    """Execution success and measured impact by intervention, site and opportunity code, with
    90% intervals and the method's limits (no matched control yet)."""
    return await learning.report()


async def _claim_telegram_update(update_id: int, update: dict[str, Any]) -> bool:
    """Telegram retries webhooks: each update_id is processed once."""
    claimed = await (await db.pool()).fetchval(
        "INSERT INTO api_idempotency(scope_key, request_sha256, status_code, response_json) "
        "VALUES($1,$2,202,'{}'::jsonb) ON CONFLICT (scope_key) DO NOTHING RETURNING scope_key",
        f"telegram:update:{update_id}",
        request_digest(update),
    )
    return claimed is not None


@app.post("/telegram/webhook", status_code=status.HTTP_202_ACCEPTED)
async def telegram_webhook(
    request: Request,
    update: Annotated[dict[str, Any], Body()],
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, str]:
    settings = get_settings()
    try:
        settings.assert_secure_telegram_config()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not hmac.compare_digest(
        (x_telegram_bot_api_secret_token or "").encode(),
        (settings.telegram_webhook_secret or "").encode(),
    ):
        raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")

    update_id = update.get("update_id")
    message = update.get("message") or {}
    user = message.get("from") or {}
    user_id = user.get("id")
    chat_id = (message.get("chat") or {}).get("id")
    text = str(message.get("text") or "").strip()[:4000]

    if not isinstance(user_id, int) or not isinstance(chat_id, int):
        return {"status": "IGNORED"}
    if user_id not in settings.allowed_telegram_users:
        raise HTTPException(status_code=403, detail="Telegram user not allowed")
    request.state.principal = f"telegram:{user_id}"
    if not text:
        return {"status": "IGNORED"}
    if isinstance(update_id, int) and not await _claim_telegram_update(update_id, update):
        return {"status": "DUPLICATE"}

    telegram = TelegramClient(settings.telegram_bot_token or "")
    objective = parse_portfolio_command(text)
    if objective is not None:
        idempotency_key = f"telegram:{update_id}" if isinstance(update_id, int) else None
        run_id = await WorkflowService(settings).start_portfolio_run(
            PortfolioRunRequest(objective=objective, mode=RunMode.READ_ONLY),
            notification_chat_id=chat_id,
            idempotency_key=idempotency_key,
        )
        await telegram.send_message(
            chat_id,
            f"Portfolio run started: {run_id}\nMode: READ_ONLY\n"
            "No production writes are permitted.",
        )
        return {"status": "STARTED", "run_id": run_id}

    feedback = parse_feedback_command(text)
    if feedback is not None:
        run_prefix, rank, verdict_note = feedback
        verdict = verdict_note.split(maxsplit=1)[0].upper() if verdict_note.strip() else ""
        if verdict not in get_args(Verdict):
            await telegram.send_message(
                chat_id, f"Verdict must be one of: {', '.join(get_args(Verdict))}"
            )
            return {"status": "IGNORED"}
        ledger = await _ledger()
        matched_run_id = await ledger.find_run_by_prefix(run_prefix)
        if matched_run_id is None:
            await telegram.send_message(
                chat_id,
                f"No run found matching '{run_prefix}'. "
                "Use the run id from the completion message.",
            )
            return {"status": "IGNORED"}
        note = verdict_note.split(maxsplit=1)[1].strip()[:2000] if " " in verdict_note else None
        await ledger.record_feedback(matched_run_id, rank, verdict, note or None)
        await telegram.send_message(
            chat_id,
            f"Feedback recorded for {matched_run_id} (rank {rank}). Future runs will factor it in.",
        )
        return {"status": "RECORDED"}

    return {"status": "IGNORED"}


def run() -> None:
    settings = get_settings()
    install_log_redaction()
    uvicorn.run(
        "alexios_hermes_control_plane.api.main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=False,
        proxy_headers=True,
        forwarded_allow_ips=settings.api_trusted_proxies,
    )
