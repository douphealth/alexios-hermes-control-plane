"""scripts/benchmark_inference.py --per-site on synthetic exports: a site whose evidence jumps is
re-analysed alone while a steady site is carried; counts are consistent with each other."""

import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_inference.py"
START = date(2026, 1, 1)
DAYS = 70
JUMP = 63  # day index from which jumpy.com doubles its clicks


@pytest.fixture(scope="module")
def bench() -> ModuleType:
    spec = importlib.util.spec_from_file_location("benchmark_inference", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["benchmark_inference"] = module
    spec.loader.exec_module(module)
    return module


def _site(root: Path, name: str, jump: bool) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    rows = ["date,clicks,impressions,position"]
    for day in range(DAYS):
        clicks = 2000 if jump and day >= JUMP else 200
        rows.append(f"{START + timedelta(days=day)},{clicks},5000,9.5")
    (folder / "daily.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    # No page rows: only the daily totals move, so the test isolates per-site materiality.
    (folder / "page_weekly.csv").write_text(
        "page,week_start,clicks,impressions,position\n", encoding="utf-8"
    )


def test_per_site_reanalyses_only_the_site_that_moved(bench: Any, tmp_path: Path) -> None:
    _site(tmp_path, "jumpy.com", jump=True)
    _site(tmp_path, "steady.com", jump=False)
    # A week-long window keeps age-based refreshes out of this short schedule.
    portfolio = bench.simulate(tmp_path, material_hours=168)
    result = bench.simulate_per_site(tmp_path, material_hours=168)
    runs = result["runs_with_model_calls"]
    assert result["model_calls"] == runs * bench.CALLS_PER_ANALYSIS
    partial = [e for e in result["timeline"] if e["outcome"] == "partial"]
    assert partial and all(e["fresh_sites"] == ["jumpy.com"] for e in partial)
    assert result["site_analyses"] == sum(len(e.get("fresh_sites", [])) for e in result["timeline"])
    assert result["site_analyses"] < portfolio["after"]["site_analyses"]
    assert result["specialist_context_bytes"] < portfolio["after"]["specialist_context_bytes"]
    assert sum(result["outcomes"].values()) == portfolio["simulated_daily_runs"]
    # The GSC window rolls daily, so carried GSC evidence ids are never current; probe ids are.
    carried = result["carried_site_runs"]
    assert carried == len(partial)
    assert result["carried_evidence_ids_current_by_kind"] == {
        "search_performance_summary": f"0/{carried}",
        "technical_health": f"{carried}/{carried}",
        "top_pages": f"0/{carried}",
    }
