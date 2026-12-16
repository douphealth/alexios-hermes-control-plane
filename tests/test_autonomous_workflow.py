"""AutonomousGrowthWorkflow on the Temporal time-skipping server.

* Replay: histories recorded from earlier workflow code (tests/fixtures, made with
  scripts/record_autonomous_history.py) must replay deterministically on the current code:
  autonomous_v1_* before write reservations, autonomous_v2_* before the candidate guard received
  the run mode (patch "candidate-guard-mode"). A history recorded on the current code replays too.
* v2 path: writes go reserve -> apply once -> reconcile -> validate -> rollback -> release.
"""

import uuid
from pathlib import Path
from typing import Any

import pytest
import temporal_fakes as fakes
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from alexios_hermes_control_plane.workflows.autonomous import AutonomousGrowthWorkflow

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("fixture", sorted(p.name for p in FIXTURES.glob("autonomous_v*.json")))
async def test_legacy_histories_replay_on_current_code(fixture: str) -> None:
    history = WorkflowHistory.from_json(
        "autonomous-legacy", (FIXTURES / fixture).read_text(encoding="utf-8")
    )
    replayer = Replayer(
        workflows=[AutonomousGrowthWorkflow, fakes.FakePortfolioWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(history)  # raises on any nondeterminism


async def run(mode: str, **scenario: Any) -> dict[str, Any]:
    fakes.reset(**scenario)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="t",
            workflows=[AutonomousGrowthWorkflow, fakes.FakePortfolioWorkflow],
            activities=fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result: dict[str, Any] = await env.client.execute_workflow(
            "AutonomousGrowthWorkflow",
            {"objective": "grow", "mode": mode, "max_interventions": 1},
            id=f"wf-{uuid.uuid4().hex[:8]}",
            task_queue="t",
        )
    return result


def calls(prefix: str) -> list[str]:
    return [c for c in fakes.CALLS if c.startswith(prefix)]


async def test_staging_write_is_reserved_validated_released_and_not_measured() -> None:
    result = await run("STAGING")
    assert [r["status"] for r in result["mutation_receipts"]] == ["VALIDATED"]
    sequence = [
        c
        for c in fakes.CALLS
        if c.split(":")[0]
        in {
            "reserve_write",
            "wordpress_apply_reserved",
            "wordpress_validate_reserved",
            "mark_write_outcome",
            "release_write",
        }
    ]
    assert sequence == [
        "reserve_write",
        "wordpress_apply_reserved",
        "wordpress_validate_reserved",
        "mark_write_outcome:VALIDATED",
        "release_write",
    ]
    assert calls("record_autonomous_mutation") == []  # staging is never an outcome
    assert calls("wordpress_apply_mutation") == []  # legacy unreserved path unused
    assert result["unresolved_writes"] == []


async def test_lost_apply_is_never_retried_but_reconciled_by_reading() -> None:
    result = await run("STAGING", apply="RAISE", reconcile="APPLIED")
    assert calls("wordpress_apply_reserved") == ["wordpress_apply_reserved"]  # exactly once
    assert calls("wordpress_reconcile_intent") == ["wordpress_reconcile_intent:mutation-abc"]
    assert [r["status"] for r in result["mutation_receipts"]] == ["VALIDATED"]


async def test_unresolvable_write_is_reported_and_leases_released() -> None:
    result = await run("STAGING", apply="AMBIGUOUS", reconcile="AMBIGUOUS")
    assert calls("wordpress_validate_reserved") == []
    assert [u["state"] for u in result["unresolved_writes"]] == ["AMBIGUOUS"]
    assert calls("release_write") == ["release_write"]


async def test_failed_validation_rolls_back_the_field() -> None:
    result = await run("STAGING", validate="VALIDATION_FAILED")
    assert calls("mark_write_outcome") == ["mark_write_outcome:VALIDATION_FAILED"]
    [receipt] = result["mutation_receipts"]
    assert receipt["status"] == "ROLLED_BACK" and receipt["rolled_back"] is True
    assert receipt["validation_error"] == "CANONICAL_CHANGED"


async def test_failed_rollback_is_recorded_and_escalated() -> None:
    result = await run("STAGING", validate="VALIDATION_FAILED", rollback="RAISE")
    assert calls("mark_write_outcome") == [
        "mark_write_outcome:VALIDATION_FAILED",
        "mark_write_outcome:ROLLBACK_FAILED",
    ]
    assert [u["state"] for u in result["unresolved_writes"]] == ["ROLLBACK_FAILED"]


async def test_production_skips_interventions_that_are_not_production_eligible() -> None:
    result = await run("PRODUCTION_APPROVED", production_eligible=False)
    assert [s["reason"] for s in result["execution_skips"]] == ["NOT_PRODUCTION_ELIGIBLE"]
    assert calls("run_implementer") == [] and calls("reserve_write") == []


async def test_production_without_authorization_never_applies() -> None:
    result = await run("PRODUCTION_APPROVED", reserve_refusal="NO_PRODUCTION_AUTHORIZATION")
    assert [s["reason"] for s in result["execution_skips"]] == ["NO_PRODUCTION_AUTHORIZATION"]
    assert calls("wordpress_apply_reserved") == [] and calls("record_autonomous_mutation") == []
    assert calls("release_write") == []  # nothing was reserved


async def test_production_validated_write_is_recorded_for_outcome_measurement() -> None:
    result = await run("PRODUCTION_APPROVED")
    assert calls("record_autonomous_mutation") == ["record_autonomous_mutation:VALIDATED"]
    assert [r["status"] for r in result["mutation_receipts"]] == ["VALIDATED"]


async def test_stale_intents_are_reconciled_at_cycle_start() -> None:
    result = await run("STAGING", stale=[{"mutation_id": "old-1"}], reconcile="NOT_APPLIED")
    assert calls("wordpress_reconcile_intent")[0] == "wordpress_reconcile_intent:old-1"
    assert result["reconciled_writes"][0]["state"] == "NOT_APPLIED"


async def test_draft_mode_never_reserves_or_writes() -> None:
    result = await run("DRAFT")
    assert calls("reserve_write") == [] and calls("wordpress_apply") == []
    assert calls("list_unresolved_writes") == []
    assert len(result["implementation_plans"]) == 1


async def test_production_candidate_guard_gets_the_mode_and_skips_owned_writes_early() -> None:
    result = await run("PRODUCTION_APPROVED", candidate_refusal="OWNED_BY:aeo:content")
    assert fakes.CANDIDATE_MODES == ["PRODUCTION_APPROVED"]
    assert [s["reason"] for s in result["execution_skips"]] == ["OWNED_BY:aeo:content"]
    # Skipped before any baseline read, reservation, lock or write.
    assert calls("capture_gsc_baselines") == [] and calls("reserve_write") == []
    assert calls("wordpress_apply_reserved") == [] and result["mutation_receipts"] == []


async def test_staging_candidate_guard_gets_the_mode_and_still_writes() -> None:
    result = await run("STAGING", candidate_refusal="OWNED_BY:aeo:content")
    assert fakes.CANDIDATE_MODES == ["STAGING"]
    assert [r["status"] for r in result["mutation_receipts"]] == ["VALIDATED"]


async def test_a_history_recorded_on_the_current_code_replays() -> None:
    fakes.reset()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="t",
            workflows=[AutonomousGrowthWorkflow, fakes.FakePortfolioWorkflow],
            activities=fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            "AutonomousGrowthWorkflow",
            {"objective": "grow", "mode": "PRODUCTION_APPROVED", "max_interventions": 1},
            id=f"wf-{uuid.uuid4().hex[:8]}",
            task_queue="t",
        )
        await handle.result()
        history = await handle.fetch_history()
    markers = [
        e.marker_recorded_event_attributes.details["patch-data"].payloads[0].data
        for e in history.events
        if e.HasField("marker_recorded_event_attributes")
    ]
    assert any(b'"candidate-guard-mode"' in m for m in markers)
    replayer = Replayer(
        workflows=[AutonomousGrowthWorkflow, fakes.FakePortfolioWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(history)
