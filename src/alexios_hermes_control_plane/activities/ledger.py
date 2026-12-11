from decimal import Decimal
from typing import Any

from temporalio import activity

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models.registry import ModelRegistry
from alexios_hermes_control_plane.prompts import PROMPT_VERSION
from alexios_hermes_control_plane.services.fingerprint import analysis_fingerprint
from alexios_hermes_control_plane.services.ledger import Ledger
from alexios_hermes_control_plane.services.pricing import cost_usd, parse_pricing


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
    """Fingerprint this run's model inputs and find an identical, fully successful analysis.

    The match is returned to the workflow, which reuses it explicitly (reused_from_run_id is
    recorded on the run); nothing is reused when reuse is disabled or no clean match exists.
    """
    settings = get_settings()
    fingerprint = analysis_fingerprint(
        objective=objective,
        mode=mode,
        context=context,
        prompt_version=PROMPT_VERSION,
        routing=ModelRegistry.shared(settings).routing(),
    )
    ledger = await _get_ledger()
    await ledger.set_fingerprint(run_id, fingerprint)
    stored = await ledger.store_evidence(run_id, list(context.get("evidence", [])))
    match = None
    if settings.analysis_reuse_max_age_hours > 0:
        match = await ledger.reusable_run(
            fingerprint, run_id, settings.analysis_reuse_max_age_hours
        )
    budget: dict[str, Any] | None = None
    if settings.model_daily_budget_usd is not None:
        spent = await ledger.model_spend_today()
        limit = Decimal(str(settings.model_daily_budget_usd))
        budget = {"limit_usd": str(limit), "spent_usd": str(spent), "exhausted": spent >= limit}
    return {
        "fingerprint": fingerprint,
        "evidence_stored": stored,
        "reused_from_run_id": match[0] if match else None,
        "result": match[1] if match else None,
        "budget": budget,
    }
