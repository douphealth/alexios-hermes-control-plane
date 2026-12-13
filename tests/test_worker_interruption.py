"""Temporal interruption and recovery: a worker stopped mid-analysis loses no work and repeats none.

Worker A runs PortfolioOptimizationWorkflow until its model activities are in flight, then gets a
stop request (what SIGTERM does in production, worker.run_until_stopped). It stops polling, lets the
in-flight calls finish and report, and exits. Worker B (same task queue) finishes the same run from
its history: the run is created once, evidence is collected once and every model call runs once.
"""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import portfolio_fakes as fakes
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from alexios_hermes_control_plane.worker import run_until_stopped
from alexios_hermes_control_plane.workflows.portfolio import PortfolioOptimizationWorkflow

IN_FLIGHT = asyncio.Event()


@activity.defn(name="run_specialist")
async def slow_specialist(role: str, objective: str, context: dict[str, Any]) -> dict[str, Any]:
    IN_FLIGHT.set()
    await asyncio.sleep(1)  # still running when the stop request arrives
    result: dict[str, Any] = await fakes.specialist(role, objective, context)
    return result


def _worker(client: Any, activities: list[Any]) -> Worker:
    return Worker(
        client,
        task_queue="interrupt",
        workflows=[PortfolioOptimizationWorkflow],
        activities=activities,
        workflow_runner=UnsandboxedWorkflowRunner(),
        graceful_shutdown_timeout=timedelta(seconds=30),
    )


async def test_stopped_worker_drains_and_another_worker_finishes_the_run() -> None:
    fakes.reset()
    IN_FLIGHT.clear()
    stop = asyncio.Event()
    activities_a = [a for a in fakes.ACTIVITIES if a is not fakes.specialist] + [slow_specialist]
    # A real (dev) server: it moves the workflow off worker A's sticky queue once A stops polling,
    # as production does; the time-skipping test server does not.
    async with await WorkflowEnvironment.start_local() as env:
        worker_a = asyncio.create_task(run_until_stopped(_worker(env.client, activities_a), stop))
        handle = await env.client.start_workflow(
            "PortfolioOptimizationWorkflow",
            {"request": {"objective": "grow organic revenue", "mode": "READ_ONLY"}},
            id=f"portfolio-{uuid.uuid4()}",
            task_queue="interrupt",
        )
        await asyncio.wait_for(IN_FLIGHT.wait(), timeout=30)
        assert not any(c.startswith("run_specialist:") for c in fakes.CALLS)
        stop.set()
        await asyncio.wait_for(worker_a, timeout=60)  # returns only after the drain
        drained = [c for c in fakes.CALLS if c.startswith("run_specialist:")]
        assert drained, "in-flight model calls finished and reported before worker A exited"
        assert "ledger_complete_run:DONE" not in fakes.CALLS

        async with _worker(env.client, fakes.ACTIVITIES):
            result: dict[str, Any] = await asyncio.wait_for(handle.result(), timeout=60)

    assert result["status"] == "DONE"
    for name in ("ledger_create_run", "collect_gsc_evidence", "collect_ace_export_evidence"):
        assert fakes.CALLS.count(name) == 1, (name, fakes.CALLS)
    specialist_calls = [c for c in fakes.CALLS if c.startswith("run_specialist:")]
    assert len(specialist_calls) == len(set(specialist_calls)), specialist_calls
    assert specialist_calls == drained, "worker B re-ran no model call"
    assert fakes.CALLS.count("ledger_complete_run:DONE") == 1


async def test_fatal_worker_error_is_not_swallowed() -> None:
    class Broken:
        async def run(self) -> None:
            raise RuntimeError("worker failed")

        async def shutdown(self) -> None:
            raise AssertionError("not reached")

    try:
        await run_until_stopped(Broken(), asyncio.Event())  # type: ignore[arg-type]
    except RuntimeError as error:
        assert str(error) == "worker failed"
    else:
        raise AssertionError("expected the worker error")
