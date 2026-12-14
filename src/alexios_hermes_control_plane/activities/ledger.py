import asyncio
from decimal import Decimal
from typing import Any

from temporalio import activity

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.models.registry import ModelRegistry
from alexios_hermes_control_plane.prompts import PROMPT_VERSION
from alexios_hermes_control_plane.services import (
    dispatch,
    inference,
    learning,
    opportunities,
    pathways,
)
from alexios_hermes_control_plane.services.fingerprint import analysis_fingerprint
from alexios_hermes_control_plane.services.ledger import Ledger
from alexios_hermes_control_plane.services.materiality import signature
from alexios_hermes_control_plane.services.ownership import Ownership
from alexios_hermes_control_plane.services.pricing import cost_usd, parse_pricing

# Bounds inside ledger_prepare_analysis (30 s start-to-close): a fresh read of the ownership
# contract, and reading the engines' edit logs for completion.
OWNERSHIP_SECONDS = 5.0
DISPATCH_SECONDS = 10.0


async def _get_ledger() -> Ledger:
    """A ledger over the process-wide pool for this event loop (no pool per activity)."""
    return Ledger(get_settings().database_url, pool=await db.pool())


@activity.defn
async def ledger_create_run(run_id: str, objective: str, mode: str) -> None:
    await (await _get_ledger()).create_run(run_id, objective, mode)


@activity.defn
async def ledger_record_agent_result(run_id: str, result: dict[str, Any]) -> None:
    pricing = parse_pricing(get_settings().model_pricing_json)
    cost = cost_usd(
        str(result.get("model", "")),
        result.get("input_tokens"),
        result.get("output_tokens"),
        pricing,
    )
    if cost is not None:
        result = {**result, "cost_usd": str(cost)}
    await (await _get_ledger()).record_agent_result(run_id, result)


@activity.defn
async def ledger_complete_run(run_id: str, status: str, result: dict[str, Any]) -> None:
    await (await _get_ledger()).complete_run(run_id, status, result)


@activity.defn
async def ledger_recent_runs(limit: int) -> list[dict[str, Any]]:
    return await (await _get_ledger()).recent_runs(limit)


@activity.defn
async def ledger_recent_feedback(limit: int) -> list[dict[str, Any]]:
    return await (await _get_ledger()).recent_feedback(limit)


@activity.defn
async def ledger_record_feedback(
    run_id: str, intervention_rank: int, verdict: str, outcome_note: str | None
) -> None:
    await (await _get_ledger()).record_feedback(run_id, intervention_rank, verdict, outcome_note)


@activity.defn
async def ledger_prepare_analysis(
    run_id: str, objective: str, mode: str, context: dict[str, Any]
) -> dict[str, Any]:
    """Fingerprint this run's model inputs and find an analysis it may reuse, and check budgets.

    Reuse order: an earlier run with identical inputs (ANALYSIS_REUSE_MAX_AGE_HOURS), then an
    original analysis whose evidence differs only immaterially from today's
    (services/materiality.py, ANALYSIS_MATERIALITY_MAX_AGE_HOURS). The match is returned to the
    workflow, which records reused_from_run_id and the basis in the run's notes; 0 disables
    either kind of reuse.
    """
    settings = get_settings()
    routing = ModelRegistry.shared(settings).routing()
    fingerprint = analysis_fingerprint(
        objective=objective,
        mode=mode,
        context=context,
        prompt_version=PROMPT_VERSION,
        routing=routing,
    )
    material = signature(
        objective=objective,
        mode=mode,
        context=context,
        prompt_version=PROMPT_VERSION,
        routing=routing,
    )
    ledger = await _get_ledger()
    await ledger.set_fingerprint(run_id, fingerprint, material)
    stored = await ledger.store_evidence(run_id, list(context.get("evidence", [])))
    detection = await _record_opportunities(list(context.get("evidence", [])))
    match = None
    note = None
    if settings.analysis_reuse_max_age_hours > 0:
        match = await ledger.reusable_run(
            fingerprint, run_id, settings.analysis_reuse_max_age_hours
        )
        if match:
            note = (
                f"REUSED_ANALYSIS: model inputs identical to run {match[0]} "
                f"(fingerprint {fingerprint[:16]}); no model calls."
            )
    if match is None and settings.analysis_materiality_max_age_hours > 0:
        near = await ledger.immaterial_match(
            material, run_id, settings.analysis_materiality_max_age_hours
        )
        if near:
            match = (near[0], near[1])
            note = (
                f"REUSED_ANALYSIS: evidence changed only immaterially since run {near[0]} "
                "(totals and top-5 pages/queries within 20% or the absolute floors, positions "
                "within 1-2, top-5 sets and technical/index state unchanged); no model calls."
            )
    budget = await _budget_state(settings)
    return {
        "fingerprint": fingerprint,
        "material_fingerprint": material["context_hash"],
        "evidence_stored": stored,
        "reused_from_run_id": match[0] if match else None,
        "result": match[1] if match else None,
        "reuse_note": note,
        "budget": budget,
        "opportunities": detection,
    }


async def _record_opportunities(evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic RECOVERY/GROWTH/MONETIZATION detection on this run's stored evidence, then
    routing of authorized opportunities to the engine that owns them (services/dispatch.py).

    Neither blocks the analysis: a failure is reported in the result and logged. Each network
    step is bounded (the activity has 30 seconds in all).
    """
    settings = get_settings()
    try:
        detected, covered = pathways.detect(evidence)
        owners = await _ownership(settings, evidence, any(o.get("scope") for o in detected))
        counts: dict[str, Any] = await opportunities.record_detected(
            detected, covered, owners=owners, holdout_fraction=settings.holdout_fraction
        )
        counts["lifecycle"] = await learning.advance_from_outcomes()
    except Exception as exc:  # noqa: BLE001 - detection is advisory to this run
        activity.logger.warning("opportunity detection failed: %s", type(exc).__name__)
        return {"error": type(exc).__name__}
    counts["detected"] = len(detected)
    counts["ownership_version"] = owners.version if owners is not None else None
    counts["dispatch"] = await _dispatch(settings, evidence, owners)
    return counts


async def _ownership(
    settings: Settings, evidence: list[dict[str, Any]], fetch: bool
) -> Ownership | None:
    try:
        return await asyncio.wait_for(
            dispatch.ownership_for_run(settings, evidence, fetch=fetch), OWNERSHIP_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 - unknown ownership leaves owner_engine None
        activity.logger.warning("ownership contract not read: %s", type(exc).__name__)
        return None


async def _dispatch(
    settings: Settings, evidence: list[dict[str, Any]], owners: Ownership | None
) -> dict[str, Any]:
    try:
        routed = await dispatch.route(settings, evidence, owners)
        done = await asyncio.wait_for(dispatch.complete(settings), DISPATCH_SECONDS)
    except Exception as exc:  # noqa: BLE001 - routing is advisory to this run
        activity.logger.warning("opportunity dispatch failed: %s", type(exc).__name__)
        return {"error": type(exc).__name__}
    return {**routed, **done}


async def _budget_state(settings: Settings) -> dict[str, Any] | None:
    """Today's charged model spend against the daily caps (reservations in flight included)."""
    if settings.model_daily_budget_usd is None and settings.model_daily_token_budget is None:
        return None
    spend = await inference.spend_today()
    notes = []
    if settings.model_daily_budget_usd is not None:
        limit = Decimal(str(settings.model_daily_budget_usd))
        if Decimal(spend["usd"]) >= limit:
            notes.append(f"model spend today {spend['usd']} USD >= limit {limit} USD")
    tokens_limit = settings.model_daily_token_budget
    if tokens_limit is not None and spend["tokens"] >= tokens_limit:
        notes.append(f"model tokens today {spend['tokens']} >= limit {tokens_limit}")
    return {
        "limit_usd": (
            str(settings.model_daily_budget_usd)
            if settings.model_daily_budget_usd is not None
            else None
        ),
        "spent_usd": spend["usd"],
        "limit_tokens": settings.model_daily_token_budget,
        "spent_tokens": spend["tokens"],
        "exhausted": bool(notes),
        "note": ("BUDGET_EXHAUSTED: " + "; ".join(notes) + "; no model calls.") if notes else None,
    }
