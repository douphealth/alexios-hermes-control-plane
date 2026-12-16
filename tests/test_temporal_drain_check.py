import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "temporal_drain_check.py"
_spec = importlib.util.spec_from_file_location("temporal_drain_check", SCRIPT)
assert _spec and _spec.loader
drain = importlib.util.module_from_spec(_spec)
sys.modules["temporal_drain_check"] = drain
_spec.loader.exec_module(drain)


def _snapshot(open_ids: dict[str, list[str]], schedules: list[tuple[str, bool, str]]) -> object:
    snapshot = drain.Snapshot()
    snapshot.open_ids.update(open_ids)
    snapshot.schedules.extend(schedules)
    return snapshot


def test_empty_server_is_drained() -> None:
    drained, lines = drain.evaluate(_snapshot({}, []), set(), require_paused=True)
    assert drained
    assert lines[-1] == "RESULT: DRAINED"


def test_open_executions_block_and_are_counted_by_type() -> None:
    snapshot = _snapshot(
        {"AutonomousGrowthWorkflow": ["g-2", "g-1"], "OutcomeMeasurementWorkflow": ["m-1"]}, []
    )
    drained, lines = drain.evaluate(snapshot, set(), require_paused=False)
    assert not drained
    assert "Open workflow executions: 3 (blocking: 3)" in lines
    assert "  AutonomousGrowthWorkflow: 2" in lines
    assert lines.index("    - g-1") < lines.index("    - g-2")
    assert lines[-1] == "RESULT: NOT DRAINED - 3 open execution(s)"


def test_allowed_types_are_listed_but_do_not_block() -> None:
    snapshot = _snapshot({"OutcomeMeasurementWorkflow": ["m-1"]}, [])
    drained, lines = drain.evaluate(snapshot, {"OutcomeMeasurementWorkflow"}, require_paused=False)
    assert drained
    assert "  OutcomeMeasurementWorkflow: 1  [allowed]" in lines


def test_unpaused_schedule_blocks_only_when_required() -> None:
    schedules = [("autonomous-growth", False, "config=abc"), ("autonomous-measurement", True, "")]
    snapshot = _snapshot({}, schedules)
    assert drain.evaluate(snapshot, set(), require_paused=False)[0]
    drained, lines = drain.evaluate(snapshot, set(), require_paused=True)
    assert not drained
    assert "  autonomous-growth: paused=false  note='config=abc'" in lines
    assert lines[-1] == "RESULT: NOT DRAINED - unpaused schedule(s): autonomous-growth"
