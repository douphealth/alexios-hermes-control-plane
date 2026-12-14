"""Temporal Schedules for the autonomous cadence, on a real local Temporal dev server.

Covers: idempotent reconciliation (created -> unchanged -> updated), fail-closed pausing when
automation is disabled or unsafe, epoch-aligned intervals, overlap SKIP, and the operator
trigger that runs the current interval at most once.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from temporalio.client import ScheduleOverlapPolicy
from temporalio.testing import WorkflowEnvironment

from alexios_hermes_control_plane import autonomous_scheduler as sched
from alexios_hermes_control_plane.config import Settings


def settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "autonomous_growth_enabled": True,
        "autonomous_growth_mode": "READ_ONLY",
        "temporal_task_queue": f"q-{uuid.uuid4()}",  # no worker: nothing executes
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_desired_schedules_fail_closed_and_skip_overlap() -> None:
    enabled = {d.schedule_id: d for d in sched.desired_schedules(settings())}
    growth = enabled[sched.GROWTH_SCHEDULE_ID].schedule
    assert growth.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert growth.state.paused is False
    assert growth.spec.intervals[0].every == timedelta(hours=24)
    assert growth.spec.intervals[0].offset is None  # epoch-aligned like the old bucketed ids
    measurement = enabled[sched.MEASUREMENT_SCHEDULE_ID].schedule
    assert measurement.spec.intervals[0].offset == timedelta(hours=6)

    for unsafe in (
        settings(autonomous_growth_enabled=False),
        settings(autonomous_growth_mode="PRODUCTION_APPROVED", allow_production_writes=False),
    ):
        for desired in sched.desired_schedules(unsafe):
            assert desired.schedule.state.paused is True
            assert "paused:" in (desired.schedule.state.note or "")


@pytest.fixture
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_local() as environment:
        yield environment


async def test_reconcile_is_idempotent_and_tracks_config(env: WorkflowEnvironment) -> None:
    config = settings()
    assert set((await sched.ensure_schedules(env.client, config)).values()) == {"created"}
    assert set((await sched.ensure_schedules(env.client, config)).values()) == {"unchanged"}

    changed = settings(
        temporal_task_queue=config.temporal_task_queue, autonomous_growth_interval_hours=12
    )
    actions = await sched.ensure_schedules(env.client, changed)
    assert actions == {
        sched.GROWTH_SCHEDULE_ID: "updated",
        sched.MEASUREMENT_SCHEDULE_ID: "unchanged",
    }
    growth = await env.client.get_schedule_handle(sched.GROWTH_SCHEDULE_ID).describe()
    assert growth.schedule.spec.intervals[0].every == timedelta(hours=12)
    assert growth.schedule.policy.overlap == ScheduleOverlapPolicy.SKIP

    disabled = settings(
        temporal_task_queue=config.temporal_task_queue,
        autonomous_growth_interval_hours=12,
        autonomous_growth_enabled=False,
    )
    await sched.ensure_schedules(env.client, disabled)
    for schedule_id in (sched.GROWTH_SCHEDULE_ID, sched.MEASUREMENT_SCHEDULE_ID):
        state = (await env.client.get_schedule_handle(schedule_id).describe()).schedule.state
        assert state.paused is True and "AUTONOMOUS_GROWTH_ENABLED=false" in (state.note or "")
    assert await sched.trigger_current_interval(env.client, disabled) is False


async def test_operator_trigger_runs_current_interval_once(env: WorkflowEnvironment) -> None:
    config = settings()
    await sched.ensure_schedules(env.client, config)
    assert await sched.trigger_current_interval(env.client, config) is True
    handle = env.client.get_schedule_handle(sched.GROWTH_SCHEDULE_ID)
    description = await handle.describe()
    for _ in range(50):
        if description.info.running_actions or description.info.recent_actions:
            break
        description = await handle.describe()
    started = description.info.running_actions + [a.action for a in description.info.recent_actions]
    assert started, "trigger did not start a workflow"
    assert all(a.workflow_id.startswith("autonomous-growth-") for a in started)
    # The run is still pending (no worker), so a second trigger must not start another.
    assert await sched.trigger_current_interval(env.client, config) is False


def test_measurement_can_run_with_growth_writes_disabled() -> None:
    config = settings(
        autonomous_growth_enabled=False,
        autonomous_growth_mode="PRODUCTION_APPROVED",
        allow_production_writes=False,
        autonomous_measurement_enabled=True,
    )
    desired = {d.schedule_id: d.schedule for d in sched.desired_schedules(config)}
    assert desired[sched.GROWTH_SCHEDULE_ID].state.paused is True
    assert desired[sched.MEASUREMENT_SCHEDULE_ID].state.paused is False
