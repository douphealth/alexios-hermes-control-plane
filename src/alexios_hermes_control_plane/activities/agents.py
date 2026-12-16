import json
from copy import deepcopy
from typing import Any

from pydantic import BaseModel
from temporalio import activity
from temporalio.exceptions import ApplicationError

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models.registry import ModelRegistry
from alexios_hermes_control_plane.prompts import PROMPT_VERSION, ROLE_PROMPTS, SPECIALIST_ROLES
from alexios_hermes_control_plane.schemas.common import (
    AgentResult,
    AgentStatus,
    JudgeOutput,
    PremiumReviewOutput,
    SpecialistOutput,
    VerifierOutput,
)
from alexios_hermes_control_plane.services import grounding, inference, premium_review

_ROLE_ROW_LIMITS = {
    "diagnostician": 10,
    "strategist": 12,
    "verifier": 12,
}
_ROLE_EVIDENCE_KINDS = {
    "diagnostician": {"search_performance_summary", "top_pages", "technical_health"},
    "strategist": {
        "search_performance_summary",
        "top_pages",
        "top_queries",
        "technical_health",
    },
    "verifier": {
        "search_performance_summary",
        "top_pages",
        "top_queries",
        "technical_health",
    },
}


def _compact_json(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _evidence_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "evidence_id": item.get("evidence_id"),
        "site_id": item.get("site_id"),
        "kind": item.get("kind"),
        "summary": item.get("summary"),
        "period_start": item.get("period_start"),
        "period_end": item.get("period_end"),
        "payload_hash": item.get("payload_hash"),
    }


def _compact_evidence_item(item: dict[str, Any], row_limit: int) -> dict[str, Any]:
    compact = deepcopy(item)
    payload = compact.get("payload")
    if isinstance(payload, dict):
        rows = payload.get("rows")
        if isinstance(rows, list):
            payload["rows"] = rows[:row_limit]
            payload["rows_truncated"] = max(0, len(rows) - row_limit)
    return compact


def _bounded_list(context: dict[str, Any], key: str, limit: int) -> list[Any]:
    value = context.get(key, [])
    return deepcopy(value[:limit]) if isinstance(value, list) else []


def _compact_context_for_role(role: str, context: dict[str, Any]) -> dict[str, Any]:
    """Return a small role-specific model context while preserving evidence provenance.

    Keys are ordered from stable to run-specific (portfolio and rules, then memory, then this
    run's evidence note and evidence) so consecutive requests share the longest possible prefix
    for provider prompt caching; the content is the same in any order."""
    compact: dict[str, Any] = {
        "sites": deepcopy(context.get("sites", [])),
        "mode": context.get("mode", "READ_ONLY"),
        "operating_rules": deepcopy(context.get("operating_rules", [])),
    }

    if role == "strategist":
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 10)
        compact["recent_runs"] = _bounded_list(context, "recent_runs", 3)
    elif role == "chief_of_staff":
        compact["feedback_memory"] = _bounded_list(context, "feedback_memory", 10)
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 15)
        compact["recent_runs"] = _bounded_list(context, "recent_runs", 5)
    elif role == "judge":
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 10)

    raw_evidence = context.get("evidence", [])
    evidence: list[dict[str, Any]] = []
    if isinstance(raw_evidence, list):
        evidence = [item for item in raw_evidence if isinstance(item, dict)]

    compact["evidence_note"] = context.get("evidence_note", "")
    if role in {"chief_of_staff", "judge"}:
        compact["evidence"] = [_evidence_summary(item) for item in evidence]
    else:
        allowed_kinds = _ROLE_EVIDENCE_KINDS.get(role)
        if allowed_kinds is not None:
            evidence = [item for item in evidence if str(item.get("kind")) in allowed_kinds]
        row_limit = _ROLE_ROW_LIMITS.get(role, 8)
        compact["evidence"] = [_compact_evidence_item(item, row_limit) for item in evidence]

    return compact


def _request(objective: str, model_context: dict[str, Any], *tail: tuple[str, Any]) -> str:
    """The user message: the objective, then the context JSON (stable keys first, evidence last),
    then run-specific results. Instructions and the output schema precede it in every adapter."""
    parts = [f"Objective: {objective}", f"Context JSON: {_compact_json(model_context)}"]
    parts.extend(f"{label}: {_compact_json(value)}" for label, value in tail)
    return "\n".join(parts)


def _eligible_specialist_results(
    specialist_results: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Verifier-cleared findings only (GROUNDED, or PARTIAL at half confidence), with
    role-namespaced unique ids and only evidence ids present in the run context."""
    index = grounding.EvidenceIndex.from_context(context or {})
    eligible, _rejected = grounding.eligible_findings(deepcopy(specialist_results), index)
    return eligible


async def _infer[T: BaseModel](
    role: str, system: str, user: str, response_model: type[T], cache_key: str
) -> inference.Outcome[T]:
    """Every model call goes through the inference gateway (cache, breaker, single-flight,
    budget reservation, accounting). A budget refusal is final for this activity attempt."""
    try:
        return await inference.invoke(
            role,
            system=system,
            user=user,
            response_model=response_model,
            prompt_cache_key=cache_key,
        )
    except inference.InferenceRefused as exc:
        raise ApplicationError(
            f"INFERENCE_REFUSED: {exc.reason}", type="InferenceRefused", non_retryable=True
        ) from exc


def _not_invoked(agent: str) -> dict[str, Any]:
    return {
        "agent": agent,
        "model": "not-invoked",
        "prompt_version": PROMPT_VERSION,
        "provider_request_id": None,
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def _force_unverified(output: SpecialistOutput) -> SpecialistOutput:
    """Specialists may propose findings, but only the independent verifier can ground them, and
    only the control plane labels a finding as carried forward from an earlier run."""
    copied = output.model_copy(deep=True)
    copied.findings = [
        finding.model_copy(update={"verification": "UNVERIFIED", "reused_from_run_id": None})
        for finding in copied.findings
    ]
    return copied


@activity.defn
async def run_specialist(role: str, objective: str, context: dict[str, Any]) -> dict[str, Any]:
    if role not in SPECIALIST_ROLES:
        raise ValueError(f"Unsupported specialist role: {role}")
    ModelRegistry.shared(get_settings()).get(role)  # unconfigured role: fail as before
    model_context = _compact_context_for_role(role, context)
    if role in _ROLE_EVIDENCE_KINDS and not model_context.get("evidence"):
        # Deterministic route: nothing this role reads exists, so a call could only guess.
        reason = f"ROUTED_SKIP: no {sorted(_ROLE_EVIDENCE_KINDS[role])} evidence for {role}"
        await inference.record_skip(role, reason)
        return AgentResult(
            status=AgentStatus.NEEDS_DATA,
            summary=reason,
            **_not_invoked(role),
        ).model_dump(mode="json")
    outcome = await _infer(
        role,
        ROLE_PROMPTS[role],
        _request(objective, model_context),
        SpecialistOutput,
        f"ahcp:{role}:{PROMPT_VERSION}",
    )
    typed_output = outcome.output
    output = _force_unverified(typed_output)
    namespaced = grounding.namespace_findings(
        role, [finding.model_dump(mode="json") for finding in output.findings]
    )
    output.findings = [
        finding.model_copy(update={"finding_id": item["finding_id"]})
        for finding, item in zip(output.findings, namespaced, strict=True)
    ]
    result = AgentResult(
        **output.model_dump(),
        agent=role,
        prompt_version=PROMPT_VERSION,
        **_ledger_fields(outcome),
    )
    return result.model_dump(mode="json")


def _ledger_fields(outcome: inference.Outcome[Any]) -> dict[str, Any]:
    fields = outcome.telemetry()
    fields.pop("inference")
    return fields


@activity.defn
async def run_verifier(
    objective: str, specialist_results: list[dict[str, Any]], context: dict[str, Any]
) -> dict[str, Any]:
    """Independent grounding check; returns verdicts without mutating findings."""
    ModelRegistry.shared(get_settings()).get("verifier")
    findings = sum(
        len(item.get("findings") or [])
        for item in specialist_results
        if isinstance(item, dict) and isinstance(item.get("findings") or [], list)
    )
    if findings == 0:
        await inference.record_skip("verifier", "ROUTED_SKIP: no findings to verify")
        return {
            "verifier_output": VerifierOutput(verdicts=[]).model_dump(mode="json"),
            "telemetry": _not_invoked("verifier"),
        }
    model_context = _compact_context_for_role("verifier", context)
    outcome = await _infer(
        "verifier",
        ROLE_PROMPTS["verifier"],
        _request(objective, model_context, ("Specialist results", specialist_results)),
        VerifierOutput,
        f"ahcp:verifier:{PROMPT_VERSION}",
    )
    telemetry = {"agent": "verifier", "prompt_version": PROMPT_VERSION, **outcome.telemetry()}
    return {"verifier_output": outcome.output.model_dump(mode="json"), "telemetry": telemetry}


@activity.defn
async def run_judge(
    objective: str,
    specialist_results: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Final judge with deterministic evidence eligibility and decision scoring."""
    from alexios_hermes_control_plane.services.scoring import decision_score

    index = grounding.EvidenceIndex.from_context(context)
    eligible_results, rejected_findings = grounding.eligible_findings(
        deepcopy(specialist_results), index
    )
    eligible_count = sum(
        len(findings)
        for item in eligible_results
        if isinstance((findings := item.get("findings", [])), list)
    )
    if eligible_count == 0:
        return {
            "judge_output": JudgeOutput(interventions=[]).model_dump(mode="json"),
            "grounding": {"accepted": 0, "rejected": [], "rejected_findings": rejected_findings},
            "telemetry": _not_invoked("judge"),
            "premium": {"invoked": False, "skip_reason": "NO_ELIGIBLE_FINDINGS"},
        }

    ModelRegistry.shared(get_settings()).get("judge")
    model_context = _compact_context_for_role("judge", context)
    outcome = await _infer(
        "judge",
        ROLE_PROMPTS["judge"],
        _request(objective, model_context, ("Eligible specialist results", eligible_results)),
        JudgeOutput,
        f"ahcp:judge:{PROMPT_VERSION}",
    )
    judge_output = outcome.output
    sites = context.get("sites", [])
    grounded = grounding.ground_interventions(
        judge_output.interventions,
        eligible_results,
        index,
        sites if isinstance(sites, list) else [],
    )
    scored = []
    for intervention in grounded.interventions:
        score = decision_score(
            impact=intervention.impact,
            confidence=intervention.confidence,
            revenue_alignment=intervention.revenue_alignment,
            effort=intervention.effort,
            reversibility=intervention.reversibility,
            time_to_signal=intervention.time_to_signal,
        )
        scored.append(intervention.model_copy(update={"decision_score": score}))
    ranked = sorted(scored, key=lambda item: item.decision_score or 0, reverse=True)
    reranked = [item.model_copy(update={"rank": index}) for index, item in enumerate(ranked, 1)]
    final, premium = await _premium_review(objective, JudgeOutput(interventions=reranked), context)
    return {
        "judge_output": final.model_dump(mode="json"),
        "grounding": {**grounded.summary(), "rejected_findings": rejected_findings},
        "telemetry": {"agent": "judge", "prompt_version": PROMPT_VERSION, **outcome.telemetry()},
        "premium": premium,
    }


async def _premium_review(
    objective: str, judge_output: JudgeOutput, context: dict[str, Any]
) -> tuple[JudgeOutput, dict[str, Any]]:
    """Premium tier, only when justified. It can only drop or discount, so any failure or
    refusal keeps the judge's ranking and is reported, never raised."""
    settings = get_settings()
    reasons = premium_review.escalation_reasons(judge_output, settings)
    info: dict[str, Any] = {"invoked": False, "reasons": reasons}
    if not settings.premium_review_enabled:
        return judge_output, {**info, "skip_reason": "PREMIUM_DISABLED"}
    if not reasons:
        return judge_output, {**info, "skip_reason": "NO_ESCALATION_TRIGGER"}
    if "premium_reviewer" not in ModelRegistry.shared(settings).configured_roles():
        return judge_output, {**info, "skip_reason": "PREMIUM_NOT_CONFIGURED"}
    try:
        outcome = await inference.invoke(
            "premium_reviewer",
            system=premium_review.PROMPT,
            user=premium_review.review_input(objective, judge_output, reasons, context, settings),
            response_model=PremiumReviewOutput,
            prompt_cache_key=f"ahcp:premium:{premium_review.PROMPT_VERSION}",
        )
        reviewed = premium_review.apply_review(judge_output, outcome.output)
    except inference.InferenceRefused as exc:
        return judge_output, {**info, "skip_reason": exc.reason}
    except Exception as exc:  # noqa: BLE001 - reported; the judge's ranking stands
        return judge_output, {
            **info,
            "skip_reason": "PREMIUM_REVIEW_FAILED",
            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
        }
    return reviewed, {
        **info,
        "invoked": True,
        "summary": outcome.output.summary,
        "decisions": [d.model_dump(mode="json") for d in outcome.output.decisions],
        **outcome.telemetry(),
    }
