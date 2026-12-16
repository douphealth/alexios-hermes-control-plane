"""Activity and child-workflow doubles registered under the production names, for workflow tests
and for recording replay fixtures. Behaviour is driven by the module-level SCENARIO dict."""

from typing import Any

from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError

TARGET = "https://gearuptofit.com/best-running-shoes/"
CALLS: list[str] = []
CANDIDATE_MODES: list[str | None] = []  # the mode each candidate-guard call received
SCENARIO: dict[str, Any] = {}


def reset(**scenario: Any) -> None:
    CALLS.clear()
    CANDIDATE_MODES.clear()
    SCENARIO.clear()
    SCENARIO.update(scenario)


def intervention(production_eligible: bool = True) -> dict[str, Any]:
    return {
        "rank": 1,
        "title": "Rewrite title for CTR",
        "target": TARGET,
        "action": "rewrite title",
        "impact": 7,
        "confidence": 0.7,
        "revenue_alignment": 7,
        "effort": 2,
        "risk": "low",
        "reversibility": 9,
        "time_to_signal": 6,
        "evidence_ids": ["e1"],
        "expected_signal": "CTR up",
        "decision_score": 70.0,
        "finding_ids": ["strategist:f1"],
        "production_eligible": production_eligible,
        "grounding": [] if production_eligible else ["PARTIAL_SUPPORT_NOT_PRODUCTION_ELIGIBLE"],
    }


MUTATION = {
    "mutation_id": "mutation-abc",
    "site_id": "gearuptofit.com",
    "target_url": TARGET,
    "post_id": 7,
    "mutation_type": "TITLE",
    "value": "Best Running Shoes (2026): 9 Picks",
    "reason": "CTR below position benchmark",
    "evidence_ids": ["e1"],
}
SNAPSHOT = {
    "site_id": "gearuptofit.com",
    "post_id": 7,
    "post_type": "posts",
    "url": TARGET,
    "slug": "best-running-shoes",
    "status": "publish",
    "title_raw": "Best Running Shoes",
    "content_raw": "<p>x</p>",
}
RECEIPT = {
    "mutation_id": "mutation-abc",
    "site_id": "gearuptofit.com",
    "post_id": 7,
    "post_type": "posts",
    "target_url": TARGET,
    "status": "APPLIED",
    "before_sha256": "0" * 64,
    "after_sha256": "1" * 64,
    "backup_path": "/tmp/backup.json",
}


@workflow.defn(name="PortfolioOptimizationWorkflow")
class FakePortfolioWorkflow:
    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        eligible = bool(SCENARIO.get("production_eligible", True))
        return {
            "run_id": "run-1",
            "mode": "READ_ONLY",
            "status": "DONE",
            "interventions": [intervention(eligible)],
            "specialist_results": [],
        }


def _record(name: str) -> None:
    CALLS.append(name)


@activity.defn(name="wordpress_resolve_site")
async def resolve_site(target: str) -> dict[str, Any]:
    _record("wordpress_resolve_site")
    return {"site_id": "gearuptofit.com", "paused": False}


@activity.defn(name="mutation_target_eligible")
async def target_eligible(site_id: str, target: str, days: int) -> dict[str, Any]:
    _record("mutation_target_eligible")
    return {"eligible": True}


@activity.defn(name="mutation_candidate_eligible")
async def candidate_eligible(
    mutation: dict[str, Any], days: int, mode: str | None = None
) -> dict[str, Any]:
    _record("mutation_candidate_eligible")
    CANDIDATE_MODES.append(mode)
    refusal = SCENARIO.get("candidate_refusal")
    if refusal and mode == "PRODUCTION_APPROVED":
        return {"eligible": False, "reason": refusal}
    return {"eligible": True}


@activity.defn(name="wordpress_read_target")
async def read_target(site_id: str, target: str) -> dict[str, Any]:
    _record("wordpress_read_target")
    return SNAPSHOT


@activity.defn(name="wordpress_read_target_v2")
async def read_target_v2(site_id: str, target: str, mode: str) -> dict[str, Any]:
    _record("wordpress_read_target_v2")
    return {**SNAPSHOT, "mode": "STAGING" if mode == "STAGING" else "PRODUCTION_APPROVED"}


@activity.defn(name="run_implementer")
async def implementer(intervention: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    _record("run_implementer")
    return {"plan": {"summary": "title rewrite", "mutations": [MUTATION]}, "telemetry": {}}


@activity.defn(name="capture_gsc_baselines")
async def baselines(site_id: str, target: str) -> dict[str, Any]:
    _record("capture_gsc_baselines")
    return {"28d": {"status": "OK", "clicks": 10}}


@activity.defn(name="wordpress_apply_mutation")
async def apply_v1(mutation: dict[str, Any], snapshot: dict[str, Any], mode: str) -> dict[str, Any]:
    _record("wordpress_apply_mutation")
    return RECEIPT


@activity.defn(name="wordpress_validate_mutation")
async def validate_v1(mutation: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    _record("wordpress_validate_mutation")
    status = SCENARIO.get("validate", "VALIDATED")
    return {**receipt, "status": status, "validation_error": None if status == "VALIDATED" else "x"}


@activity.defn(name="wordpress_rollback_mutation")
async def rollback_v1(receipt: dict[str, Any]) -> dict[str, Any]:
    _record("wordpress_rollback_mutation")
    return {**receipt, "status": "ROLLED_BACK", "rolled_back": True}


@activity.defn(name="record_autonomous_mutation")
async def record(
    workflow_id: str, mutation: dict[str, Any], receipt: dict[str, Any], baseline: dict[str, Any]
) -> None:
    _record(f"record_autonomous_mutation:{receipt['status']}")


@activity.defn(name="notify_telegram")
async def notify(chat_id: int, message: str) -> None:
    _record("notify_telegram")


@activity.defn(name="list_unresolved_writes")
async def list_unresolved(limit: int) -> list[dict[str, Any]]:
    _record("list_unresolved_writes")
    return list(SCENARIO.get("stale", []))


@activity.defn(name="reserve_write")
async def reserve(request: dict[str, Any]) -> dict[str, Any]:
    _record("reserve_write")
    refusal = SCENARIO.get("reserve_refusal")
    if refusal:
        return {"reserved": False, "reason": refusal, "mutation_id": MUTATION["mutation_id"]}
    return {"reserved": True, "fencing_token": 42, "lease_seconds": 900, "reason": "RESERVED"}


@activity.defn(name="wordpress_apply_reserved")
async def apply_reserved(
    mutation: dict[str, Any], snapshot: dict[str, Any], mode: str, token: int
) -> dict[str, Any]:
    _record("wordpress_apply_reserved")
    outcome = SCENARIO.get("apply", "APPLIED")
    if outcome == "RAISE":
        raise ApplicationError("worker lost the response", non_retryable=False)
    return {**RECEIPT, "status": outcome, "fencing_token": token}


@activity.defn(name="wordpress_reconcile_intent")
async def reconcile(mutation_id: str) -> dict[str, Any]:
    _record(f"wordpress_reconcile_intent:{mutation_id}")
    state = SCENARIO.get("reconcile", "APPLIED")
    result: dict[str, Any] = {"mutation_id": mutation_id, "state": state, "detail": "reconciled"}
    if state == "APPLIED":
        result["receipt"] = RECEIPT
    return result


@activity.defn(name="wordpress_validate_reserved")
async def validate_reserved(
    mutation: dict[str, Any], receipt: dict[str, Any], snapshot: dict[str, Any], mode: str
) -> dict[str, Any]:
    _record("wordpress_validate_reserved")
    status = SCENARIO.get("validate", "VALIDATED")
    error = None if status == "VALIDATED" else "CANONICAL_CHANGED"
    return {**receipt, "status": status, "validation_error": error}


@activity.defn(name="wordpress_rollback_reserved")
async def rollback_reserved(
    mutation: dict[str, Any], receipt: dict[str, Any], mode: str
) -> dict[str, Any]:
    _record("wordpress_rollback_reserved")
    status = SCENARIO.get("rollback", "ROLLED_BACK")
    if status == "RAISE":
        raise ApplicationError("WordPress unreachable", non_retryable=True)
    return {**receipt, "status": status, "rolled_back": status == "ROLLED_BACK"}


@activity.defn(name="mark_write_outcome")
async def mark(mutation_id: str, state: str, detail: str | None) -> bool:
    _record(f"mark_write_outcome:{state}")
    return True


@activity.defn(name="release_write")
async def release(mutation_id: str, token: int) -> dict[str, Any]:
    _record("release_write")
    return {"mutation_id": mutation_id, "leases_released": 2}


ACTIVITIES = [
    resolve_site,
    target_eligible,
    candidate_eligible,
    read_target,
    read_target_v2,
    implementer,
    baselines,
    apply_v1,
    validate_v1,
    rollback_v1,
    record,
    notify,
    list_unresolved,
    reserve,
    apply_reserved,
    reconcile,
    validate_reserved,
    rollback_reserved,
    mark,
    release,
]
