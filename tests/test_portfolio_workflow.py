"""PortfolioOptimizationWorkflow: replay compatibility and model-call avoidance.

* Replay: histories recorded from earlier versions of the workflow
  (scripts/record_portfolio_history.py: v1 before analysis-efficiency-v1, v2 before
  per-site-analysis-v1) replay deterministically on the current code, and forcing the newest
  marker onto the v2 history fails replay (so the replay test is not vacuous).
* No evidence: no specialist, verifier or judge activity runs; the run says why.
* Identical inputs: an earlier fully successful analysis is reused explicitly.
* Per-site analysis: specialists and the verifier see only the changed sites; carried findings
  reach the judge with their verdicts and provenance; no change reuses; all changed = full run.
"""

import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import portfolio_fakes as fakes
import pytest
from temporal_fakes import intervention
from temporalio import workflow
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from alexios_hermes_control_plane.activities.ledger import ledger_prepare_analysis
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services.fingerprint import analysis_fingerprint
from alexios_hermes_control_plane.workflows.portfolio import PortfolioOptimizationWorkflow

FIXTURES = Path(__file__).parent / "fixtures"
MODEL_ACTIVITIES = ("run_specialist", "run_verifier", "run_judge")


def _history(fixture: str) -> WorkflowHistory:
    return WorkflowHistory.from_json(
        "portfolio-legacy", (FIXTURES / fixture).read_text(encoding="utf-8")
    )


def _replayer() -> Replayer:
    return Replayer(
        workflows=[PortfolioOptimizationWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    )


@pytest.mark.parametrize("fixture", sorted(p.name for p in FIXTURES.glob("portfolio_v*_*.json")))
async def test_legacy_histories_replay_on_current_code(fixture: str) -> None:
    await _replayer().replay_workflow(_history(fixture))


async def test_forcing_the_per_site_marker_on_an_older_history_fails_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The v2 history went from ledger_prepare_analysis straight to the specialists; with
    per-site-analysis-v1 forced on, the workflow schedules ledger_plan_site_analysis instead."""
    real = workflow.patched
    monkeypatch.setattr(
        workflow, "patched", lambda patch_id: patch_id == "per-site-analysis-v1" or real(patch_id)
    )
    with pytest.raises(workflow.NondeterminismError):
        await _replayer().replay_workflow(_history("portfolio_v2_full_analysis.json"))


async def run(**scenario: Any) -> dict[str, Any]:
    fakes.reset(**scenario)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="p",
            workflows=[PortfolioOptimizationWorkflow],
            activities=fakes.ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        result: dict[str, Any] = await env.client.execute_workflow(
            "PortfolioOptimizationWorkflow",
            {"request": {"objective": "grow organic revenue", "mode": "READ_ONLY"}},
            id=f"portfolio-{uuid.uuid4()}",
            task_queue="p",
        )
    return result


def model_calls() -> list[str]:
    return [c for c in fakes.CALLS if c.split(":")[0] in MODEL_ACTIVITIES]


async def test_no_evidence_calls_no_model() -> None:
    result = await run(evidence=[])
    assert model_calls() == []
    assert "ledger_prepare_analysis" not in fakes.CALLS
    assert result["status"] == "NEEDS_VERIFICATION_OR_DATA"
    assert result["interventions"] == []
    assert result["notes"][0].startswith("NO_EVIDENCE")
    assert "ledger_complete_run:NEEDS_VERIFICATION_OR_DATA" in fakes.CALLS


async def test_fresh_inputs_run_the_full_analysis() -> None:
    result = await run()
    assert "ledger_prepare_analysis" in fakes.CALLS
    assert "collect_index_engine_evidence" in fakes.CALLS
    assert "collect_ace_export_evidence" in fakes.CALLS
    assert "collect_engine_evidence" in fakes.CALLS
    assert "run_judge" in fakes.CALLS and "run_verifier" in fakes.CALLS
    assert any(c.startswith("run_specialist:") for c in fakes.CALLS)
    assert result["status"] == "DONE"
    assert "reused_from_run_id" not in result and "notes" not in result


OTHER_SITE = {
    **fakes.EVIDENCE[0],
    "evidence_id": "gsc:plantastichaven:page_summary:x",
    "site_id": "plantastichaven",
    "payload_hash": "def456",
}


def _carried(verification: str = "GROUNDED") -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "summary": "Carried forward from run portfolio-earlier for plantastichaven",
        "findings": [
            {
                "finding_id": "strategist:f9@portfolio-earlier",
                "category": "ctr",
                "title": "Title rewrite",
                "summary": "s",
                "impact": 5,
                "confidence": 0.7,
                "evidence_ids": [OTHER_SITE["evidence_id"]],
                "recommended_action": "rewrite",
                "verification": verification,
                "reused_from_run_id": "portfolio-earlier",
            }
        ],
        "evidence_ids": [OTHER_SITE["evidence_id"]],
        "assumptions": [],
        "error": None,
        "agent": "strategist",
        "model": "carried-forward",
        "prompt_version": "fixture",
        "provider_request_id": None,
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


PARTIAL_PLAN = {
    "mode": "PARTIAL",
    "fresh_sites": ["gearuptofit"],
    "reasons": {"gearuptofit": ["gearuptofit|page_summary: changed"]},
    "carried_sites": [
        {
            "site_id": "plantastichaven",
            "reused_from_run_id": "portfolio-earlier",
            "findings_carried": 1,
            "findings_dropped": 2,
        }
    ],
    "carried_results": [_carried()],
    "note": "PER_SITE_ANALYSIS: re-analysed 1 of 2 sites",
}


async def test_per_site_reanalyses_only_changed_sites_and_carries_the_rest() -> None:
    result = await run(evidence=[fakes.EVIDENCE[0], OTHER_SITE], plan=PARTIAL_PLAN)
    assert "ledger_plan_site_analysis" in fakes.CALLS
    seen = fakes.SCENARIO["seen"]
    for role in ("diagnostician", "strategist", "chief_of_staff"):
        context = seen[f"specialist:{role}"]
        assert [e["site_id"] for e in context["evidence"]] == ["gearuptofit"]
        assert "Per-site analysis" in context["evidence_note"]
    verified_ids = [f["finding_id"] for p in seen["verifier"] for f in p["findings"]]
    assert verified_ids and not any("@" in fid for fid in verified_ids)  # carried: not re-verified
    payloads, judge_context = seen["judge"]
    assert {e["site_id"] for e in judge_context["evidence"]} == {"gearuptofit", "plantastichaven"}
    carried = [f for p in payloads for f in p["findings"] if f.get("reused_from_run_id")]
    assert carried == _carried()["findings"]  # verdict and provenance preserved
    assert result["status"] == "DONE"
    assert result["notes"] == ["PER_SITE_ANALYSIS: re-analysed 1 of 2 sites"]
    assert result["site_analysis"] == {
        "fresh_sites": ["gearuptofit"],
        "carried_sites": PARTIAL_PLAN["carried_sites"],
        "reasons": PARTIAL_PLAN["reasons"],
    }
    stored = [r for r in result["specialist_results"] if r["model"] == "carried-forward"]
    assert stored[0]["findings"][0]["reused_from_run_id"] == "portfolio-earlier"
    fresh = [r for r in result["specialist_results"] if r["model"] != "carried-forward"]
    assert all("reused_from_run_id" not in f for r in fresh for f in r["findings"])
    assert "reused_from_run_id" not in result


async def test_per_site_no_change_reuses_the_latest_analysis_whole() -> None:
    first = await run()
    plan = {
        "mode": "REUSE",
        "reused_from_run_id": "portfolio-latest",
        "result": first,
        "note": "REUSED_ANALYSIS: no site's evidence changed materially",
    }
    result = await run(plan=plan)
    assert model_calls() == []
    assert result["reused_from_run_id"] == "portfolio-latest"
    assert result["notes"] == [plan["note"]]
    assert result["interventions"] == first["interventions"]


@pytest.mark.parametrize("plan", [None, "fail", {"mode": "FULL", "reasons": {}}])
async def test_per_site_every_site_changed_or_plan_unavailable_runs_the_full_analysis(
    plan: Any,
) -> None:
    result = await run(evidence=[fakes.EVIDENCE[0], OTHER_SITE], plan=plan)
    for role in ("diagnostician", "strategist", "chief_of_staff"):
        context = fakes.SCENARIO["seen"][f"specialist:{role}"]
        assert len(context["evidence"]) == 2
        assert "Per-site" not in context["evidence_note"]
    assert len(model_calls()) == 5
    assert "site_analysis" not in result and "notes" not in result
    assert result["status"] == "DONE"


async def test_identical_inputs_reuse_prior_analysis_explicitly() -> None:
    first = await run()
    prior = {"run_id": "portfolio-earlier", "result": first}
    result = await run(reuse=prior)
    assert model_calls() == []
    assert result["reused_from_run_id"] == "portfolio-earlier"
    assert result["notes"][0].startswith("REUSED_ANALYSIS")
    assert result["interventions"] == first["interventions"]
    assert result["run_id"] != "portfolio-earlier"


def _context(**overrides: Any) -> dict[str, Any]:
    context: dict[str, Any] = {
        "sites": [{"key": "gearuptofit", "url": "https://gearuptofit.com"}],
        "operating_rules": ["rule"],
        "feedback_memory": [],
        "outcome_memory": [],
        "evidence_note": "note",
        "evidence": [dict(item) for item in fakes.EVIDENCE],
        "recent_runs": [{"run_id": "x"}],
    }
    context.update(overrides)
    return context


def _fp(context: dict[str, Any], **kw: Any) -> str:
    args: dict[str, Any] = {
        "objective": "grow",
        "mode": "READ_ONLY",
        "context": context,
        "prompt_version": "v1",
        "routing": {"judge": "a:b:c"},
    }
    args.update(kw)
    return analysis_fingerprint(**args)


def test_fingerprint_ignores_timestamps_and_history_but_not_inputs() -> None:
    base = _fp(_context())
    moved = _context(recent_runs=[])
    moved["evidence"][0]["observed_at"] = "2027-01-01T00:00:00+00:00"
    assert _fp(moved) == base
    changed = _context()
    changed["evidence"][0]["payload_hash"] = "different"
    assert _fp(changed) != base
    assert _fp(_context(), routing={"judge": "a:other:c"}) != base
    assert _fp(_context(), mode="STAGING") != base
    assert _fp(_context(), prompt_version="v2") != base
    assert _fp(_context(evidence_note="connector error")) != base


async def _insert_run(
    pool: asyncpg.Pool, run_id: str, fingerprint: str, result: dict[str, Any], age_hours: int = 1
) -> None:
    await pool.execute(
        "INSERT INTO runs(run_id, objective, mode, status, result_json, input_fingerprint,"
        " completed_at) VALUES($1,'grow','READ_ONLY',$2,$3::jsonb,$4,"
        " now() - make_interval(hours => $5))",
        run_id,
        result["status"],
        json.dumps(result),
        fingerprint,
        age_hours,
    )


def _agent(status: str = "SUCCESS") -> dict[str, Any]:
    return {
        "status": status,
        "summary": "s",
        "agent": "strategist",
        "model": "m",
        "prompt_version": "p",
    }


async def test_prepare_analysis_reuses_only_clean_recent_originals(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    get_settings.cache_clear()
    context = _context()
    await database.execute(
        "INSERT INTO runs(run_id, objective, mode, status) "
        "VALUES('now','grow','READ_ONLY','RUNNING')"
    )
    first = await ledger_prepare_analysis("now", "grow", "READ_ONLY", context)
    fingerprint = first["fingerprint"]
    assert first["result"] is None
    stored = await database.fetchval("SELECT input_fingerprint FROM runs WHERE run_id='now'")
    assert stored == fingerprint

    good = {"status": "DONE", "interventions": [intervention()], "specialist_results": [_agent()]}
    await _insert_run(database, "stale", fingerprint, good, age_hours=48)
    await _insert_run(
        database, "degraded", fingerprint, {**good, "specialist_results": [_agent("FAILED")]}
    )
    await _insert_run(database, "copy", fingerprint, {**good, "reused_from_run_id": "x"})
    assert (await ledger_prepare_analysis("now", "grow", "READ_ONLY", context))["result"] is None

    await _insert_run(database, "clean", fingerprint, good, age_hours=2)
    match = await ledger_prepare_analysis("now", "grow", "READ_ONLY", context)
    assert match["reused_from_run_id"] == "clean"

    monkeypatch.setenv("ANALYSIS_REUSE_MAX_AGE_HOURS", "0")
    get_settings.cache_clear()
    assert (await ledger_prepare_analysis("now", "grow", "READ_ONLY", context))["result"] is None


def test_pricing_is_never_guessed() -> None:
    from decimal import Decimal

    from alexios_hermes_control_plane.services.pricing import cost_usd, parse_pricing

    pricing = parse_pricing('{"m": {"input_per_mtok": 1.25, "output_per_mtok": 10}}')
    assert cost_usd("m", 1000, 200, pricing) == Decimal("0.003250")
    assert cost_usd("unpriced", 1000, 200, pricing) is None
    assert cost_usd("m", None, 200, pricing) is None
    for bad in (
        '["m"]',
        '{"m": {"input_per_mtok": 1}}',
        '{"m": {"input_per_mtok": -1, "output_per_mtok": 1}}',
    ):
        with pytest.raises(ValueError):
            parse_pricing(bad)


async def test_agent_cost_recorded_only_when_priced(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alexios_hermes_control_plane.activities.ledger import ledger_record_agent_result

    monkeypatch.setenv(
        "MODEL_PRICING_JSON", '{"priced": {"input_per_mtok": 2, "output_per_mtok": 8}}'
    )
    get_settings.cache_clear()
    await database.execute(
        "INSERT INTO runs(run_id, objective, mode, status) VALUES('r','grow','READ_ONLY','RUNNING')"
    )
    base = {**_agent(), "input_tokens": 500_000, "output_tokens": 100_000}
    await ledger_record_agent_result("r", {**base, "model": "priced"})
    await ledger_record_agent_result("r", {**base, "model": "unpriced"})
    rows = await database.fetch("SELECT model, cost_usd FROM agent_results ORDER BY id")
    assert [(r["model"], r["cost_usd"]) for r in rows] == [
        ("priced", Decimal("1.800000")),
        ("unpriced", None),
    ]


async def test_exhausted_budget_calls_no_model() -> None:
    budget = {"limit_usd": "5.00", "spent_usd": "5.20", "exhausted": True}
    result = await run(budget=budget)
    assert model_calls() == []
    assert result["notes"][0].startswith("BUDGET_EXHAUSTED")
    assert result["interventions"] == []


def test_budget_without_pricing_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from alexios_hermes_control_plane.config import Settings

    monkeypatch.delenv("MODEL_PRICING_JSON", raising=False)
    with pytest.raises(ValueError, match="MODEL_PRICING_JSON"):
        Settings(model_daily_budget_usd=5.0)


async def test_evidence_lineage_and_budget_state(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_PRICING_JSON", '{"m": {"input_per_mtok": 1, "output_per_mtok": 1}}')
    monkeypatch.setenv("MODEL_DAILY_BUDGET_USD", "1.0")
    get_settings.cache_clear()
    for run_id in ("a", "b"):
        await database.execute(
            "INSERT INTO runs(run_id, objective, mode, status) "
            "VALUES($1,'grow','READ_ONLY','DONE')",
            run_id,
        )
    first = await ledger_prepare_analysis("a", "grow", "READ_ONLY", _context())
    assert first["evidence_stored"] == 1
    assert first["budget"] == {
        "limit_usd": "1.0",
        "spent_usd": "0",
        "limit_tokens": None,
        "spent_tokens": 0,
        "exhausted": False,
        "note": None,
    }
    await database.execute(
        "INSERT INTO agent_results(run_id, agent, model, prompt_version, result_json, cost_usd)"
        " VALUES('a','strategist','m','p','{}'::jsonb, 1.25)"
    )
    second = await ledger_prepare_analysis("b", "grow", "READ_ONLY", _context())
    assert second["budget"]["exhausted"] is True
    assert second["budget"]["note"].startswith("BUDGET_EXHAUSTED: model spend today 1.25")
    assert await database.fetchval("SELECT count(*) FROM evidence_items") == 1
    links = await database.fetch("SELECT run_id FROM run_evidence ORDER BY run_id")
    assert [r["run_id"] for r in links] == ["a", "b"]
    stored = await database.fetchrow("SELECT source, site_id, payload FROM evidence_items")
    assert stored["source"] == "google_search_console" and stored["site_id"] == "gearuptofit"
