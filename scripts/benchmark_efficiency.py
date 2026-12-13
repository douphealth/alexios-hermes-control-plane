"""FIXTURE BENCHMARK: efficiency of this branch versus the code it replaces.

Not production numbers. It measures, on local fixtures:
1. Model calls per portfolio run (activity doubles from tests/portfolio_fakes.py, Temporal
   time-skipping server) for the pre-change workflow (a git revision) and the current one.
2. Latency of a ledger read: a new PostgreSQL connection per call (the old activities) versus the
   shared pool (current), against a local PostgreSQL given by AHCP_TEST_DATABASE_URL.

  git show 3b3b7b8:src/alexios_hermes_control_plane/workflows/portfolio.py > /tmp/portfolio_old.py
  AHCP_TEST_DATABASE_URL=postgresql://... \
    python scripts/benchmark_efficiency.py /tmp/portfolio_old.py
"""

import asyncio
import importlib.util
import os
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import portfolio_fakes as fakes  # noqa: E402

from alexios_hermes_control_plane.workflows.portfolio import (  # noqa: E402
    PortfolioOptimizationWorkflow,
)

MODEL = ("run_specialist", "run_verifier", "run_judge")
SQL = "SELECT count(*) FROM pg_catalog.pg_class WHERE relname = $1"


def _load(path: str) -> Any:
    spec = importlib.util.spec_from_file_location("portfolio_legacy", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.PortfolioOptimizationWorkflow


async def model_calls(workflow_cls: Any, **scenario: Any) -> int:
    fakes.reset(**scenario)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="bench",
            workflows=[workflow_cls],
            activities=fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        await env.client.execute_workflow(
            "PortfolioOptimizationWorkflow",
            {"request": {"objective": "grow organic revenue", "mode": "READ_ONLY"}},
            id=f"bench-{uuid.uuid4()}",
            task_queue="bench",
        )
    return sum(1 for call in fakes.CALLS if call.split(":")[0] in MODEL)


async def db_latency(dsn: str, n: int = 200) -> tuple[float, float]:
    per_call: list[float] = []
    for _ in range(n):
        start = time.perf_counter()
        connection = await asyncpg.connect(dsn)
        try:
            await connection.fetchval(SQL, "runs")
        finally:
            await connection.close()
        per_call.append(time.perf_counter() - start)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
    pooled: list[float] = []
    try:
        for _ in range(n):
            start = time.perf_counter()
            async with pool.acquire() as connection:
                await connection.fetchval(SQL, "runs")
            pooled.append(time.perf_counter() - start)
    finally:
        await pool.close()
    return statistics.median(per_call) * 1000, statistics.median(pooled) * 1000


async def main(legacy_file: str) -> None:
    legacy = _load(legacy_file)
    prior = {"run_id": "earlier", "result": None}
    first = await _first_result()
    prior["result"] = first
    rows = [
        ("no evidence", {"evidence": []}),
        ("fresh evidence", {}),
        ("identical inputs", {"reuse": prior}),
    ]
    print("FIXTURE BENCHMARK (local doubles; not production numbers)")
    print(f"{'scenario':<18} {'model calls before':>18} {'after':>6}")
    for name, scenario in rows:
        before = await model_calls(legacy, **scenario)
        after = await model_calls(PortfolioOptimizationWorkflow, **scenario)
        print(f"{name:<18} {before:>18} {after:>6}")
    dsn = os.environ.get("AHCP_TEST_DATABASE_URL")
    if dsn:
        connect_ms, pooled_ms = await db_latency(dsn)
        print(
            f"ledger read median: new connection {connect_ms:.2f} ms, "
            f"shared pool {pooled_ms:.2f} ms (local PostgreSQL, n=200)"
        )


async def _first_result() -> dict[str, Any]:
    fakes.reset()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="bench",
            workflows=[PortfolioOptimizationWorkflow],
            activities=fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result: dict[str, Any] = await env.client.execute_workflow(
            "PortfolioOptimizationWorkflow",
            {"request": {"objective": "grow organic revenue", "mode": "READ_ONLY"}},
            id=f"bench-{uuid.uuid4()}",
            task_queue="bench",
        )
    return result


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
