"""Record a PortfolioOptimizationWorkflow history for replay tests.

Runs a given version of workflows/portfolio.py (for example the pre-change file from git) on the
Temporal time-skipping test server with the activity doubles in tests/portfolio_fakes.py and
writes the event history as JSON. tests/test_portfolio_workflow.py replays such histories against
the current code to prove in-flight workflows stay deterministic.

  git show <rev>:src/alexios_hermes_control_plane/workflows/portfolio.py > /tmp/portfolio_old.py
  python scripts/record_portfolio_history.py /tmp/portfolio_old.py with_evidence out.json
"""

import asyncio
import importlib.util
import sys
from pathlib import Path

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import portfolio_fakes  # noqa: E402


async def main(module_file: str, scenario: str, out: str) -> None:
    spec = importlib.util.spec_from_file_location("portfolio_recorded", module_file)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if scenario == "no_evidence":
        portfolio_fakes.reset(evidence=[])
    else:
        portfolio_fakes.reset()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="replay",
            workflows=[module.PortfolioOptimizationWorkflow],
            activities=portfolio_fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            "PortfolioOptimizationWorkflow",
            {"request": {"objective": "grow organic revenue", "mode": "READ_ONLY"}},
            id="portfolio-legacy",
            task_queue="replay",
        )
        result = await handle.result()
        history = await handle.fetch_history()
    Path(out).write_text(history.to_json(), encoding="utf-8")  # noqa: ASYNC240 - CLI script
    print(f"recorded {len(history.events)} events; status={result['status']}")


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:4]))
