"""Premium review: the last, scarcest tier of the inference pipeline (ported from PR #26).

Called only when deterministic triggers say a ranked decision is high-stakes or ambiguous, only
when enabled with a configured model, and only within the gateway's 24h call and token caps for
the premium_reviewer role. The reviewer can only drop an intervention or lower its confidence:
it never adds work, raises confidence or touches evidence. If it fails, the judge's ranking stands
(the review can only remove risk, so skipping it is the conservative outcome).
"""

import json
from copy import deepcopy
from typing import Any

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.schemas.common import JudgeOutput, PremiumReviewOutput
from alexios_hermes_control_plane.services.scoring import decision_score

PROMPT_VERSION = "premium-review-2026-12-13.1"
PROMPT = """
You are the scarce escalation reviewer of an evidence-led website growth system.
You receive ONLY an already-verified, already-ranked set of at most three interventions plus the
small evidence subset those interventions cite. Do not perform discovery, propose new work,
rewrite content, or repeat the specialist analysis.
Your sole job is to prevent expensive mistakes when deterministic rules found ambiguity or high
stakes. For each supplied intervention you may:
- KEEP it with confidence_multiplier 1.0 when the evidence and reasoning are adequate;
- KEEP it with confidence_multiplier between 0.5 and 0.99 when confidence should be discounted;
- DROP it when the evidence does not justify the action or its risk.
Never increase confidence. Never invent evidence, URLs, metrics, interventions or implementation
steps. Judge only from the supplied evidence. Keep reasons short and decision-useful.
""".strip()


def escalation_reasons(judge_output: JudgeOutput, settings: Settings) -> list[str]:
    """Deterministic reasons that justify a premium call; empty means no call."""
    interventions = judge_output.interventions
    if not interventions:
        return []
    reasons: set[str] = set()
    if any(item.risk.strip().upper().startswith("HIGH") for item in interventions):
        reasons.add("HIGH_RISK")
    if len(interventions) >= 2:
        first, second = interventions[0].decision_score, interventions[1].decision_score
        if (
            first is not None
            and second is not None
            and abs(first - second) <= settings.premium_ambiguity_score_gap
        ):
            reasons.add("AMBIGUOUS_TOP_DECISION")
    low = settings.premium_low_confidence_threshold
    for item in interventions:
        if item.impact >= settings.premium_high_impact_threshold and item.confidence < low:
            reasons.add("HIGH_IMPACT_LOW_CONFIDENCE")
        if (
            item.revenue_alignment >= settings.premium_high_revenue_threshold
            and item.confidence < low
        ):
            reasons.add("HIGH_REVENUE_LOW_CONFIDENCE")
    return sorted(reasons)


def apply_review(judge_output: JudgeOutput, review: PremiumReviewOutput) -> JudgeOutput:
    """Apply a bounded review: drop or discount only, then re-score and re-rank."""
    existing = {item.rank for item in judge_output.interventions}
    unknown = {item.rank for item in review.decisions} - existing
    if unknown:
        raise ValueError(f"premium review referenced unknown ranks: {sorted(unknown)}")
    by_rank = {item.rank: item for item in review.decisions}
    kept = []
    for intervention in judge_output.interventions:
        decision = by_rank.get(intervention.rank)
        if decision is not None and decision.verdict == "DROP":
            continue
        multiplier = decision.confidence_multiplier if decision is not None else 1.0
        confidence = round(intervention.confidence * min(1.0, multiplier), 4)
        score = decision_score(
            impact=intervention.impact,
            confidence=confidence,
            revenue_alignment=intervention.revenue_alignment,
            effort=intervention.effort,
            reversibility=intervention.reversibility,
            time_to_signal=intervention.time_to_signal,
        )
        kept.append(
            intervention.model_copy(update={"confidence": confidence, "decision_score": score})
        )
    ranked = sorted(kept, key=lambda item: item.decision_score or 0, reverse=True)
    return JudgeOutput(
        interventions=[item.model_copy(update={"rank": n}) for n, item in enumerate(ranked, 1)]
    )


def review_input(
    objective: str,
    judge_output: JudgeOutput,
    reasons: list[str],
    context: dict[str, Any],
    settings: Settings,
) -> str:
    """The reviewer's whole input: the ranked interventions and only the evidence they cite."""
    wanted = {eid for item in judge_output.interventions for eid in item.evidence_ids}
    evidence: list[dict[str, Any]] = []
    raw = context.get("evidence", [])
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or str(item.get("evidence_id")) not in wanted:
            continue
        copied = deepcopy(item)
        payload = copied.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
            rows = payload["rows"]
            payload["rows"] = rows[: settings.premium_evidence_row_limit]
            payload["rows_truncated"] = max(0, len(rows) - settings.premium_evidence_row_limit)
        evidence.append(copied)
        if len(evidence) >= settings.premium_max_evidence_items:
            break
    return json.dumps(
        {
            "objective": objective,
            "escalation_reasons": reasons,
            "interventions": judge_output.model_dump(mode="json")["interventions"],
            "evidence": evidence,
        },
        default=str,
        separators=(",", ":"),
    )
