import json
from copy import deepcopy
from typing import Any

from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models.registry import ModelRegistry
from alexios_hermes_control_plane.prompts import PROMPT_VERSION, ROLE_PROMPTS, SPECIALIST_ROLES
from alexios_hermes_control_plane.schemas.common import (
    AgentResult,
    JudgeOutput,
    SpecialistOutput,
    VerifierOutput,
)
from alexios_hermes_control_plane.services import grounding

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
    """Return a small role-specific model context while preserving evidence provenance."""
    compact: dict[str, Any] = {
        "sites": deepcopy(context.get("sites", [])),
        "mode": context.get("mode", "READ_ONLY"),
        "evidence_note": context.get("evidence_note", ""),
        "operating_rules": deepcopy(context.get("operating_rules", [])),
    }

    raw_evidence = context.get("evidence", [])
    evidence: list[dict[str, Any]] = []
    if isinstance(raw_evidence, list):
        evidence = [item for item in raw_evidence if isinstance(item, dict)]

    if role in {"chief_of_staff", "judge"}:
        compact["evidence"] = [_evidence_summary(item) for item in evidence]
    else:
        allowed_kinds = _ROLE_EVIDENCE_KINDS.get(role)
        if allowed_kinds is not None:
            evidence = [item for item in evidence if str(item.get("kind")) in allowed_kinds]
        row_limit = _ROLE_ROW_LIMITS.get(role, 8)
        compact["evidence"] = [_compact_evidence_item(item, row_limit) for item in evidence]

    if role == "strategist":
        compact["recent_runs"] = _bounded_list(context, "recent_runs", 3)
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 10)
    elif role == "chief_of_staff":
        compact["recent_runs"] = _bounded_list(context, "recent_runs", 5)
        compact["feedback_memory"] = _bounded_list(context, "feedback_memory", 10)
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 15)
    elif role == "judge":
        compact["outcome_memory"] = _bounded_list(context, "outcome_memory", 10)

    return compact


def _eligible_specialist_results(
    specialist_results: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Verifier-cleared findings only (GROUNDED, or PARTIAL at half confidence), with
    role-namespaced unique ids and only evidence ids present in the run context."""
    index = grounding.EvidenceIndex.from_context(context or {})
    eligible, _rejected = grounding.eligible_findings(deepcopy(specialist_results), index)
    return eligible


def _force_unverified(output: SpecialistOutput) -> SpecialistOutput:
    """Specialists may propose findings, but only the independent verifier can ground them."""
    copied = output.model_copy(deep=True)
    copied.findings = [
        finding.model_copy(update={"verification": "UNVERIFIED"}) for finding in copied.findings
    ]
    return copied


@activity.defn
async def run_specialist(role: str, objective: str, context: dict[str, Any]) -> dict[str, Any]:
    if role not in SPECIALIST_ROLES:
        raise ValueError(f"Unsupported specialist role: {role}")
    registry = ModelRegistry.shared(get_settings())
    target = registry.get(role)
    model_context = _compact_context_for_role(role, context)
    invocation = await target.adapter.invoke_structured(
        model=target.model,
        system=ROLE_PROMPTS[role],
        user=(f"Objective: {objective}\nContext JSON: {_compact_json(model_context)}"),
        response_model=SpecialistOutput,
        prompt_cache_key=f"ahcp:{role}:{PROMPT_VERSION}",
    )
    typed_output = SpecialistOutput.model_validate(invocation.output)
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
        model=target.model,
        prompt_version=PROMPT_VERSION,
        provider_request_id=invocation.provider_request_id,
        latency_ms=invocation.latency_ms,
        input_tokens=invocation.input_tokens,
        output_tokens=invocation.output_tokens,
        total_tokens=invocation.total_tokens,
    )
    return result.model_dump(mode="json")


@activity.defn
async def run_verifier(
    objective: str, specialist_results: list[dict[str, Any]], context: dict[str, Any]
) -> dict[str, Any]:
    """Independent grounding check; returns verdicts without mutating findings."""
    registry = ModelRegistry.shared(get_settings())
    target = registry.get("verifier")
    model_context = _compact_context_for_role("verifier", context)
    invocation = await target.adapter.invoke_structured(
        model=target.model,
        system=ROLE_PROMPTS["verifier"],
        user=(
            f"Objective: {objective}\n"
            f"Context JSON: {_compact_json(model_context)}\n"
            f"Specialist results: {_compact_json(specialist_results)}"
        ),
        response_model=VerifierOutput,
        prompt_cache_key=f"ahcp:verifier:{PROMPT_VERSION}",
    )
    output = VerifierOutput.model_validate(invocation.output)
    telemetry = {
        "agent": "verifier",
        "model": target.model,
        "prompt_version": PROMPT_VERSION,
        "provider_request_id": invocation.provider_request_id,
        "latency_ms": invocation.latency_ms,
        "input_tokens": invocation.input_tokens,
        "output_tokens": invocation.output_tokens,
        "total_tokens": invocation.total_tokens,
    }
    return {"verifier_output": output.model_dump(mode="json"), "telemetry": telemetry}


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
            "telemetry": {
                "agent": "judge",
                "model": "not-invoked",
                "prompt_version": PROMPT_VERSION,
                "provider_request_id": None,
                "latency_ms": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
        }

    registry = ModelRegistry.shared(get_settings())
    target = registry.get("judge")
    model_context = _compact_context_for_role("judge", context)
    invocation = await target.adapter.invoke_structured(
        model=target.model,
        system=ROLE_PROMPTS["judge"],
        user=(
            f"Objective: {objective}\n"
            f"Context JSON: {_compact_json(model_context)}\n"
            f"Eligible specialist results: {_compact_json(eligible_results)}"
        ),
        response_model=JudgeOutput,
        prompt_cache_key=f"ahcp:judge:{PROMPT_VERSION}",
    )
    judge_output = JudgeOutput.model_validate(invocation.output)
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
    return {
        "judge_output": JudgeOutput(interventions=reranked).model_dump(mode="json"),
        "grounding": {**grounded.summary(), "rejected_findings": rejected_findings},
        "telemetry": {
            "agent": "judge",
            "model": target.model,
            "prompt_version": PROMPT_VERSION,
            "provider_request_id": invocation.provider_request_id,
            "latency_ms": invocation.latency_ms,
            "input_tokens": invocation.input_tokens,
            "output_tokens": invocation.output_tokens,
            "total_tokens": invocation.total_tokens,
        },
    }
