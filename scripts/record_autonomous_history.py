"""Record an AutonomousGrowthWorkflow history for replay tests.

Runs a given version of workflows/autonomous.py (for example the pre-change file from git) on the
Temporal time-skipping test server with the activity doubles in tests/temporal_fakes.py, and
writes the event history as JSON. tests/test_autonomous_workflow.py replays such histories against
the current code to prove in-flight workflows stay deterministic.

  git show <rev>:src/alexios_hermes_control_plane/workflows/autonomous.py > /tmp/autonomous_old.py
  python scripts/record_autonomous_history.py /tmp/autonomous_old.py STAGING VALIDATED out.json
"""

import asyncio
import importlib.util
import sys
from pathlib import Path

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import temporal_fakes  # noqa: E402


async def main(module_file: str, mode: str, validation: str, out: str) -> None:
    spec = importlib.util.spec_from_file_location("autonomous_recorded", module_file)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    temporal_fakes.reset(validate=validation)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="replay",
            workflows=[module.AutonomousGrowthWorkflow, temporal_fakes.FakePortfolioWorkflow],
            activities=temporal_fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        workflow_id = "autonomous-legacy"  # replay tests rebuild child ids from it
        handle = await env.client.start_workflow(
            "AutonomousGrowthWorkflow",
            {"objective": "grow", "mode": mode, "max_interventions": 1},
            id=workflow_id,
            task_queue="replay",
        )
        result = await handle.result()
        history = await handle.fetch_history()
    Path(out).write_text(history.to_json(), encoding="utf-8")  # noqa: ASYNC240 - CLI script
    print(f"recorded {len(history.events)} events; receipts={result['mutation_receipts']}")


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
