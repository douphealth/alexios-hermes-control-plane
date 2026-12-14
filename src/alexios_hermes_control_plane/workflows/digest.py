"""DailyDigestWorkflow: one short Telegram digest per UTC day (services/digest.py).

Started by the `daily-digest` Temporal Schedule (autonomous_scheduler.py) at
DAILY_DIGEST_HOUR_UTC. The UTC day is the workflow's start time, so a retry or a catch-up fire
later the same day dedupes against the same digest_log row.
"""

from datetime import UTC, timedelta
from typing import Any, cast

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from alexios_hermes_control_plane.activities.digest import send_daily_digest


@workflow.defn
class DailyDigestWorkflow:
    @workflow.run
    async def run(self, input_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        day = workflow.now().astimezone(UTC).date().isoformat()
        return cast(
            dict[str, Any],
            await workflow.execute_activity(
                send_daily_digest,
                args=[{"day": day, "workflow_id": workflow.info().workflow_id}],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=30),
                    maximum_attempts=3,
                ),
            ),
        )
