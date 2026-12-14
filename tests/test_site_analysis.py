"""Per-site incremental analysis (services/site_analysis.py, ledger_plan_site_analysis).

* Each site is compared with its own latest original analysis; only changed sites are re-analysed.
* Unchanged sites' findings are carried only when every cited evidence id is still current, keep
  their verifier verdict and carry reused_from_run_id; everything else is dropped and counted.
* A run that carried sites is never reused whole by the immaterial-change path (no drift creep);
  with no site changed the newest original analysis is reused; shared context changes mean FULL.
* Carried findings pass the same deterministic grounding gate as fresh ones.
"""

import copy
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest

from alexios_hermes_control_plane.activities.ledger import (
    ledger_complete_run,
    ledger_create_run,
    ledger_plan_site_analysis,
    ledger_prepare_analysis,
)
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Intervention
from alexios_hermes_control_plane.services import grounding, site_analysis
from alexios_hermes_control_plane.services.materiality import (
    material_changes,
    signature,
    site_material_changes,
    sites_of,
)

A, B = "alpha.com", "beta.com"


def _summary(site: str, clicks: float, version: str) -> dict[str, Any]:
    return {
        "evidence_id": f"{site}:summary:{version}",
        "source": "google_search_console",
        "site_id": site,
        "kind": "search_performance_summary",
        "summary": f"{site} totals",
        "payload": {"current": {"clicks": clicks, "impressions": 20000.0, "position": 8.0}},
    }


def _tech(site: str) -> dict[str, Any]:
    return {
        "evidence_id": f"{site}:tech",
        "source": "live_http_probe",
        "site_id": site,
        "kind": "technical_health",
        "summary": f"{site} probe",
        "payload": {"robots": {"status": 200}, "url": f"https://{site}/guide/"},
    }


def _context(a: dict[str, Any], b: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    context: dict[str, Any] = {
        "sites": [{"site_id": A}, {"site_id": B}],
        "operating_rules": ["rule"],
        "feedback_memory": [],
        "outcome_memory": [],
        "evidence_note": "GSC final data.",
        "evidence": [a, _tech(A), b, _tech(B)],
        "recent_runs": [],
    }
    context.update(overrides)
    return context


def _finding(fid: str, evidence: list[str], verdict: str = "GROUNDED") -> dict[str, Any]:
    return {
        "finding_id": fid,
        "category": "ctr",
        "title": fid,
        "summary": "s",
        "impact": 6,
        "confidence": 0.8,
        "evidence_ids": evidence,
        "recommended_action": "act",
        "verification": verdict,
    }


def _agent(role: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "summary": role,
        "findings": findings,
        "evidence_ids": sorted({e for f in findings for e in f["evidence_ids"]}),
        "assumptions": [],
        "error": None,
        "agent": role,
        "model": "m",
        "prompt_version": "p",
    }


async def _analyse(
    run_id: str, context: dict[str, Any], specialist_results: list[dict[str, Any]] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Prepare and plan a run like the workflow; complete it with the given analysis."""
    await ledger_create_run(run_id, "grow", "READ_ONLY")
    prepared = await ledger_prepare_analysis(run_id, "grow", "READ_ONLY", context)
    plan = await ledger_plan_site_analysis(run_id, "grow", "READ_ONLY", context)
    if specialist_results is not None:
        result: dict[str, Any] = {
            "run_id": run_id,
            "mode": "READ_ONLY",
            "status": "DONE",
            "interventions": [],
            "specialist_results": specialist_results,
        }
        if plan["mode"] == "PARTIAL":
            result["specialist_results"] = specialist_results + plan["carried_results"]
            result["site_analysis"] = {
                "fresh_sites": plan["fresh_sites"],
                "carried_sites": plan["carried_sites"],
                "reasons": plan["reasons"],
            }
        await ledger_complete_run(run_id, "DONE", result)
    return prepared, plan


@pytest.fixture
def no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    get_settings.cache_clear()


async def test_only_changed_sites_are_reanalysed_and_carried_findings_stay_grounded(
    database: asyncpg.Pool, no_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANALYSIS_PER_SITE_ENABLED", "true")  # off by default
    get_settings.cache_clear()
    # r1: nothing to compare with -> full analysis of both sites.
    first = _context(_summary(A, 1000, "v1"), _summary(B, 1000, "v1"))
    _, plan = await _analyse(
        "r1",
        first,
        [
            _agent(
                "strategist",
                [
                    _finding("strategist:a", [f"{A}:summary:v1"]),
                    _finding("strategist:b", [f"{B}:summary:v1"]),
                ],
            ),
            _agent(
                "diagnostician",
                [
                    _finding("diagnostician:tech", [f"{B}:tech"], "PARTIAL"),
                    _finding("diagnostician:both", [f"{A}:summary:v1", f"{B}:summary:v1"]),
                ],
            ),
        ],
    )
    assert plan["mode"] == "FULL"
    assert plan["reasons"] == {A: [site_analysis.NO_ORIGINAL], B: [site_analysis.NO_ORIGINAL]}

    # r2: alpha doubles its clicks (material); beta moves 15% (immaterial) with a new window id.
    second = _context(_summary(A, 2000, "v2"), _summary(B, 1150, "v2"))
    _, plan = await _analyse(
        "r2", second, [_agent("strategist", [_finding("strategist:a2", [f"{A}:summary:v2"])])]
    )
    assert plan["mode"] == "PARTIAL"
    assert plan["fresh_sites"] == [A]
    assert plan["carried_sites"] == [
        {"site_id": B, "reused_from_run_id": "r1", "findings_carried": 1, "findings_dropped": 2}
    ]
    [carried] = plan["carried_results"]
    assert carried["agent"] == "diagnostician" and carried["model"] == "carried-forward"
    assert carried["findings"] == [
        {
            **_finding("diagnostician:tech", [f"{B}:tech"], "PARTIAL"),
            "finding_id": "diagnostician:tech@r1",
            "reused_from_run_id": "r1",
        }
    ]
    assert "dropped 2" in plan["note"]

    # The judge's gate treats the carried PARTIAL finding exactly like a fresh one.
    index = grounding.EvidenceIndex.from_context(second)
    eligible, rejected = grounding.eligible_findings(copy.deepcopy([carried]), index)
    assert rejected == [] and eligible[0]["findings"][0]["confidence"] == 0.4
    target = Intervention.model_validate(
        {
            "rank": 1,
            "title": "Fix robots",
            "target": f"https://{B}/guide/",
            "action": "a",
            "impact": 5,
            "confidence": 0.9,
            "revenue_alignment": 5,
            "effort": 3,
            "risk": "low",
            "reversibility": 8,
            "time_to_signal": 5,
            "evidence_ids": [f"{B}:tech"],
            "expected_signal": "s",
        }
    )
    grounded = grounding.ground_interventions([target], eligible, index, second["sites"])
    [accepted] = grounded.interventions
    assert accepted.finding_ids == ["diagnostician:tech@r1"]
    assert accepted.confidence == 0.4 and accepted.production_eligible is False

    # r3: nothing moved against each site's own original -> the newest analysis (r2) is reused
    # whole. The immaterial-change path must not reuse r2 itself: it carried beta.
    third = _context(_summary(A, 2050, "v2b"), _summary(B, 1180, "v2b"))
    prepared, plan = await _analyse("r3", third)
    assert prepared["result"] is None
    assert plan["mode"] == "REUSE"
    assert plan["reused_from_run_id"] == "r2"
    assert plan["origins"] == {A: "r2", B: "r1"}

    # r4: beta is 13% above r2 but 30% above its own original (r1): material, no creep.
    fourth = _context(_summary(A, 2000, "v2"), _summary(B, 1300, "v4"))
    _, plan = await _analyse("r4", fourth)
    assert plan["mode"] == "PARTIAL" and plan["fresh_sites"] == [B]
    assert plan["carried_sites"] == [
        {"site_id": A, "reused_from_run_id": "r2", "findings_carried": 1, "findings_dropped": 0}
    ]
    assert plan["carried_results"][0]["findings"][0]["finding_id"] == "strategist:a2@r2"

    # Anything the specialists see for every site changed -> every site is re-analysed.
    _, plan = await _analyse("r5", {**fourth, "operating_rules": ["new rule"]})
    assert plan["mode"] == "FULL"

    monkeypatch.setenv("ANALYSIS_PER_SITE_ENABLED", "false")
    get_settings.cache_clear()
    _, plan = await _analyse("r6", fourth)
    assert plan == {"mode": "FULL", "note": "per-site analysis disabled"}


def _sig(context: dict[str, Any]) -> dict[str, Any]:
    return signature(
        objective="grow", mode="READ_ONLY", context=context, prompt_version="p", routing={}
    )


def test_site_materiality_compares_only_that_sites_evidence() -> None:
    old = _sig(_context(_summary(A, 1000, "v1"), _summary(B, 1000, "v1")))
    new = _sig(_context(_summary(A, 3000, "v2"), _summary(B, 1010, "v2")))
    assert sites_of(new) == [A, B]
    assert material_changes(old, new)  # portfolio level: alpha makes the whole run material
    assert site_material_changes(old, new, A)
    assert site_material_changes(old, new, B) == []
    rules = _sig(_context(_summary(A, 1000, "v1"), _summary(B, 1000, "v1"), operating_rules=[]))
    assert site_material_changes(old, rules, B) == [
        "portfolio context differs (inputs other than this site's evidence)"
    ]
    fewer = _context(_summary(A, 1000, "v1"), _summary(B, 1000, "v1"))
    fewer["evidence"] = [e for e in fewer["evidence"] if e["evidence_id"] != f"{B}:tech"]
    assert site_material_changes(old, _sig(fewer), B) == [
        f"{B}|technical_health: appeared or disappeared"
    ]
    assert site_material_changes(old, _sig(fewer), A) == []
    legacy = {k: v for k, v in old.items() if k != "shared_hash"}
    assert site_material_changes(legacy, new, B)  # stored before per-site: never a baseline


def test_carry_never_guesses() -> None:
    origin = {
        "specialist_results": [
            _agent(
                "strategist",
                [
                    _finding("strategist:none", []),
                    _finding("strategist:ok", [f"{B}:tech"]),
                    {**_finding("strategist:old", [f"{B}:tech"]), "reused_from_run_id": "r0"},
                ],
            ),
            {
                **_agent("strategist", [_finding("strategist:copy", [f"{B}:tech"])]),
                "model": "carried-forward",
            },
        ]
    }
    carry = site_analysis.carry_findings(
        "r1", origin, {B}, {f"{B}:tech"}, {f"{B}:tech": B, f"{A}:tech": A}
    )
    assert [f["finding_id"] for r in carry.results for f in r["findings"]] == ["strategist:ok@r1"]
    assert carry.carried == {B: 1} and carry.dropped == {B: 0}
    # Evidence no longer current: dropped and counted.
    gone = site_analysis.carry_findings("r1", origin, {B}, set(), {f"{B}:tech": B})
    assert gone.results == [] and gone.dropped == {B: 1}


def test_scoped_context_keeps_portfolio_evidence_and_context() -> None:
    context = _context(_summary(A, 1000, "v1"), _summary(B, 1000, "v1"))
    context["evidence"].append({"evidence_id": "portfolio", "kind": "x", "summary": "s"})
    scoped = site_analysis.scoped_context(context, [A])
    assert [e["evidence_id"] for e in scoped["evidence"]] == [
        f"{A}:summary:v1",
        f"{A}:tech",
        "portfolio",
    ]
    assert scoped["sites"] == context["sites"] and scoped["operating_rules"] == ["rule"]
    assert scoped["evidence_note"].startswith("GSC final data. Per-site analysis")
    assert len(context["evidence"]) == 5  # the run's own context is untouched


def test_a_model_cannot_label_its_own_finding_as_carried() -> None:
    from alexios_hermes_control_plane.activities.agents import _force_unverified
    from alexios_hermes_control_plane.schemas.common import SpecialistOutput

    claimed = SpecialistOutput.model_validate(
        {
            "status": "SUCCESS",
            "summary": "s",
            "findings": [{**_finding("x", [f"{A}:tech"]), "reused_from_run_id": "r1"}],
        }
    )
    [finding] = _force_unverified(claimed).findings
    assert finding.verification == "UNVERIFIED" and finding.reused_from_run_id is None
    assert "reused_from_run_id" not in finding.model_dump(mode="json")
