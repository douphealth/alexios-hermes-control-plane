"""Durable autonomous cadence on Temporal Schedules.

The scheduler process no longer starts workflows itself. It reconciles Temporal Schedules
from configuration and Temporal fires them, so a scheduler restart or outage loses no cycle
within the catch-up window and can never start one twice:

* ``autonomous-growth``: AutonomousGrowthWorkflow every AUTONOMOUS_GROWTH_INTERVAL_HOURS, aligned
  to the epoch exactly like the previous bucketed workflow ids (no extra run in the interval in
  which this version is deployed). Overlap policy SKIP: a cycle still running when the next one
  is due makes Temporal skip the new one.
* ``autonomous-measurement``: OutcomeMeasurementWorkflow daily at AUTONOMOUS_MEASUREMENT_HOUR_UTC.
* ``daily-digest``: DailyDigestWorkflow daily at DAILY_DIGEST_HOUR_UTC (read-only; one Telegram
  message per UTC day per chat, deduplicated in digest_log).

Workflow ids are ``<schedule id>-<scheduled time>`` (Temporal appends the time), so each fire is
unique and auditable. Disabled automation, or a failed write-safety assertion, pauses the growth
and measurement schedules (fail closed) with the reason in the schedule note; history is kept.
The digest schedule has its own gate: it stays paused unless DAILY_DIGEST_ENABLED=true and
Telegram has a bot token and an allowlisted chat (services/digest.py, disabled_reason).

Besides the schedules, this process runs read-only housekeeping on its own clock: integration
probes (every 30 minutes), retention (daily) and the learning computation (services/calibration:
checked hourly, computed when the last OK run is 20 hours old). Learning runs as a background
task bounded by calibration.TIMEOUT_SECONDS, so it never holds up schedule reconciliation, and it
needs no Temporal workflow (none is changed).
"""

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleDescription,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.service import RPCError, RPCStatusCode

from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.services import calibration, integration_probes, retention
from alexios_hermes_control_plane.services import digest as daily_digest
from alexios_hermes_control_plane.workflows.autonomous import AutonomousGrowthWorkflow
from alexios_hermes_control_plane.workflows.digest import DailyDigestWorkflow
from alexios_hermes_control_plane.workflows.measurement import OutcomeMeasurementWorkflow

logger = logging.getLogger("ahcp.autonomous_scheduler")

GROWTH_SCHEDULE_ID = "autonomous-growth"
MEASUREMENT_SCHEDULE_ID = "autonomous-measurement"
DIGEST_SCHEDULE_ID = "daily-digest"
SCHEDULE_KINDS = {
    GROWTH_SCHEDULE_ID: "growth",
    MEASUREMENT_SCHEDULE_ID: "measurement",
    DIGEST_SCHEDULE_ID: "digest",
}
RECONCILE_SECONDS = 300
PURGE_SECONDS = 24 * 3600


@dataclass(frozen=True)
class DesiredSchedule:
    schedule_id: str
    schedule: Schedule
    config_digest: str
    paused_reason: str | None = None


def _digest(material: dict[str, Any]) -> str:
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def pause_reason(settings: Settings) -> str | None:
    """Why the schedules must be paused (fail closed), or None when they may fire."""
    if not settings.autonomous_growth_enabled:
        return "AUTONOMOUS_GROWTH_ENABLED=false"
    try:
        settings.assert_autonomous_write_safety()
    except RuntimeError as exc:
        return f"SAFETY_ASSERTION_FAILED: {exc}"
    return None


def desired_schedules(settings: Settings) -> list[DesiredSchedule]:
    """The schedules configuration asks for (pure: no I/O)."""
    reason = pause_reason(settings)
    hours = settings.autonomous_growth_interval_hours
    growth_args = {
        "objective": settings.autonomous_growth_objective,
        "mode": settings.autonomous_growth_mode,
        "notification_chat_id": settings.autonomous_notification_chat_id,
        "max_interventions": settings.autonomous_max_interventions_per_cycle,
        "max_mutations_per_site": settings.autonomous_max_mutations_per_site,
    }
    measurement_args = {"notification_chat_id": settings.autonomous_notification_chat_id}
    # Recipients and content are resolved by the activity from the worker's settings at send time.
    digest_args: dict[str, Any] = {}
    plans: list[tuple[str, Any, dict[str, Any], ScheduleIntervalSpec, timedelta, str | None]] = [
        (
            GROWTH_SCHEDULE_ID,
            AutonomousGrowthWorkflow.run,
            growth_args,
            ScheduleIntervalSpec(every=timedelta(hours=hours)),
            timedelta(hours=max(1, hours // 2)),
            reason,
        ),
        (
            MEASUREMENT_SCHEDULE_ID,
            OutcomeMeasurementWorkflow.run,
            measurement_args,
            ScheduleIntervalSpec(
                every=timedelta(days=1),
                offset=timedelta(hours=settings.autonomous_measurement_hour_utc),
            ),
            timedelta(hours=12),
            reason,
        ),
        (
            DIGEST_SCHEDULE_ID,
            DailyDigestWorkflow.run,
            digest_args,
            ScheduleIntervalSpec(
                every=timedelta(days=1),
                offset=timedelta(hours=settings.daily_digest_hour_utc),
            ),
            timedelta(hours=6),
            daily_digest.disabled_reason(settings),
        ),
    ]
    out: list[DesiredSchedule] = []
    for schedule_id, workflow, args, spec, catchup, paused in plans:
        digest = _digest(
            {
                "schedule": schedule_id,
                "args": args,
                "every": spec.every.total_seconds(),
                "offset": (spec.offset or timedelta()).total_seconds(),
                "catchup": catchup.total_seconds(),
                "task_queue": settings.temporal_task_queue,
                "paused": paused,
            }
        )
        note = f"config={digest}" + (f"; paused: {paused}" if paused else "")
        schedule = Schedule(
            action=ScheduleActionStartWorkflow(
                workflow,
                args,
                id=schedule_id,
                task_queue=settings.temporal_task_queue,
            ),
            spec=ScheduleSpec(intervals=[spec]),
            policy=SchedulePolicy(
                overlap=ScheduleOverlapPolicy.SKIP,
                catchup_window=catchup,
                pause_on_failure=False,
            ),
            state=ScheduleState(note=note, paused=paused is not None),
        )
        out.append(DesiredSchedule(schedule_id, schedule, digest, paused))
    return out


async def _describe(client: Client, schedule_id: str) -> ScheduleDescription | None:
    try:
        return await client.get_schedule_handle(schedule_id).describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        raise


def _replacement(schedule: Schedule) -> Any:
    def update(_: ScheduleUpdateInput) -> ScheduleUpdate:
        return ScheduleUpdate(schedule=schedule)

    return update


async def ensure_schedules(client: Client, settings: Settings) -> dict[str, str]:
    """Create or update the schedules to match configuration; returns id -> action taken."""
    actions: dict[str, str] = {}
    for desired in desired_schedules(settings):
        current = await _describe(client, desired.schedule_id)
        if current is None:
            try:
                await client.create_schedule(desired.schedule_id, desired.schedule)
                actions[desired.schedule_id] = "created"
                continue
            except ScheduleAlreadyRunningError:
                current = await _describe(client, desired.schedule_id)
        note = (current.schedule.state.note or "") if current else ""
        if note.split(";", 1)[0] == f"config={desired.config_digest}":
            actions[desired.schedule_id] = "unchanged"
            continue
        await client.get_schedule_handle(desired.schedule_id).update(_replacement(desired.schedule))
        actions[desired.schedule_id] = "updated"
    return actions


async def trigger_current_interval(client: Client, settings: Settings) -> bool:
    """Run the growth schedule now if the current interval has not run and nothing is running.

    Overlap SKIP still applies server-side. Returns whether a trigger was sent.
    """
    if pause_reason(settings) is not None:
        return False
    handle = client.get_schedule_handle(GROWTH_SCHEDULE_ID)
    description = await handle.describe()
    seconds = settings.autonomous_growth_interval_hours * 3600
    now = int(datetime.now(UTC).timestamp())
    bucket_start = datetime.fromtimestamp(now - now % seconds, UTC)
    ran_this_interval = any(
        action.scheduled_at >= bucket_start for action in description.info.recent_actions
    )
    if description.info.running_actions or ran_this_interval:
        return False
    await handle.trigger(overlap=ScheduleOverlapPolicy.SKIP)
    return True


async def _connect(settings: Settings) -> Client:
    return await Client.connect(settings.temporal_address, namespace=settings.temporal_namespace)


async def run_cycle() -> tuple[str | None, str | None]:
    """Operator entrypoint: reconcile schedules and make sure the current growth interval runs.

    Returns the schedule ids, or (None, None) when automation is disabled or unsafe.
    """
    settings = get_settings()
    client = await _connect(settings)
    await ensure_schedules(client, settings)
    if pause_reason(settings) is not None:
        return None, None
    if await trigger_current_interval(client, settings):
        logger.info("autonomous growth schedule triggered schedule_id=%s", GROWTH_SCHEDULE_ID)
    return GROWTH_SCHEDULE_ID, MEASUREMENT_SCHEDULE_ID


async def learning_pass(
    settings: Settings, task: "asyncio.Task[Any] | None", last_check: float
) -> tuple["asyncio.Task[Any] | None", float]:
    """Collect a finished learning task (logged) and start the next check when one is due."""
    if task is not None:
        if not task.done():
            return task, last_check
        if task.cancelled():
            logger.warning("learning refresh cancelled")
        elif task.exception() is not None:
            logger.error("learning refresh failed: %s", type(task.exception()).__name__)
        elif task.result() is not None:
            logger.info("learning refresh %s", task.result())
        task = None
    if time.monotonic() - last_check < calibration.CHECK_SECONDS and last_check > 0:
        return None, last_check
    return asyncio.create_task(calibration.refresh_if_due(settings)), time.monotonic()


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    logger.info(
        "autonomous scheduler started enabled=%s interval_hours=%s mode=%s",
        settings.autonomous_growth_enabled,
        settings.autonomous_growth_interval_hours,
        settings.autonomous_growth_mode,
    )
    client: Client | None = None
    last_purge = 0.0
    last_probe = 0.0
    learning_task: asyncio.Task[Any] | None = None
    last_learning = 0.0
    while True:
        learning_task, last_learning = await learning_pass(settings, learning_task, last_learning)
        if time.monotonic() - last_probe > integration_probes.PROBE_SECONDS:
            try:
                results = await integration_probes.run_all(settings)
                last_probe = time.monotonic()
                logger.info(
                    "integration probes %s",
                    {r["integration"] + "/" + r["scope"]: r["status"] for r in results},
                )
            except Exception:
                logger.exception("integration probes failed; retried next pass")
        if time.monotonic() - last_purge > PURGE_SECONDS:
            try:
                await retention.purge(settings)
                last_purge = time.monotonic()
            except Exception:
                logger.exception("retention purge failed; retried next pass")
        try:
            client = client or await _connect(settings)
            actions = await ensure_schedules(client, settings)
            paused = {d.schedule_id: d.paused_reason for d in desired_schedules(settings)}
            for schedule_id, action in actions.items():
                logger.info(
                    "autonomous %s schedule ensured schedule_id=%s action=%s paused=%s",
                    SCHEDULE_KINDS.get(schedule_id, schedule_id),
                    schedule_id,
                    action,
                    paused.get(schedule_id) or "false",
                )
        except Exception:
            client = None  # reconnect on the next pass
            logger.exception("autonomous scheduler reconcile failed")
        await asyncio.sleep(RECONCILE_SECONDS)


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
