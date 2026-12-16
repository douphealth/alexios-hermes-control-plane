"""Adaptive routing: deterministic skips, premium escalation policy, incremental evidence."""

import copy
import json
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest

from alexios_hermes_control_plane.activities import agents
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.schemas.common import (
    Intervention,
    JudgeOutput,
    PremiumReviewDecision,
    PremiumReviewOutput,
)
from alexios_hermes_control_plane.services import inference, materiality, premium_review
from alexios_hermes_control_plane.services.ledger import Ledger


def _intervention(rank: int, **changes: Any) -> Intervention:
    base: dict[str, Any] = {
        "rank": rank,
        "title": f"Fix {rank}",
        "target": f"https://gearuptofit.com/p{rank}/",
        "action": "rewrite the title",
        "impact": 6,
        "confidence": 0.9,
        "revenue_alignment": 5,
        "effort": 3,
        "risk": "low",
        "reversibility": 9,
        "time_to_signal": 5,
        "evidence_ids": ["e1"],
        "expected_signal": "CTR up",
        "decision_score": 80.0 - rank * 20,
    }
    base.update(changes)
    return Intervention(**base)


# --- deterministic routing ------------------------------------------------------------------


async def test_specialist_without_its_evidence_is_not_called(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_BASE_URL", "https://glm.invalid/v1")
    monkeypatch.setenv("GLM_API_KEY", "test-key")
    get_settings.cache_clear()

    async def no_call(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a model was called")

    monkeypatch.setattr(inference, "invoke", no_call)
    context = {"evidence": [{"evidence_id": "ie_1", "kind": "index_health", "payload": {}}]}
    result = await agents.run_specialist("diagnostician", "grow", context)
    assert result["status"] == "NEEDS_DATA" and result["model"] == "not-invoked"
    assert result["summary"].startswith("ROUTED_SKIP")
    row = await database.fetchrow("SELECT state, role, reason FROM inference_attempts")
    assert (row["state"], row["role"]) == ("SKIPPED", "diagnostician")


async def test_verifier_with_no_findings_is_not_called(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLM_FLASH_BASE_URL", "https://glm.invalid/v1")
    monkeypatch.setenv("GLM_FLASH_API_KEY", "test-key")
    get_settings.cache_clear()

    async def no_call(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a model was called")

    monkeypatch.setattr(inference, "invoke", no_call)
    result = await agents.run_verifier("grow", [{"agent": "strategist", "findings": []}], {})
    assert result["verifier_output"] == {"verdicts": []}
    assert result["telemetry"]["model"] == "not-invoked"


async def test_reuse_accepts_routed_skips_but_never_failures(database: asyncpg.Pool) -> None:
    ledger = Ledger(get_settings().database_url, pool=database)
    routed = {"status": "NEEDS_DATA", "model": "not-invoked"}
    for run_id, agent in (("old", routed), ("broken", {"status": "FAILED", "model": "m"})):
        result = {"specialist_results": [{"status": "SUCCESS", "model": "m"}, agent]}
        await database.execute(
            "INSERT INTO runs(run_id, objective, mode, status, result_json, completed_at, "
            "input_fingerprint) VALUES($1,'o','READ_ONLY','DONE',$2::jsonb, now(), $3)",
            run_id,
            json.dumps(result),
            f"fp-{run_id}",
        )
    match = await ledger.reusable_run("fp-old", "new", 72)
    assert match is not None and match[0] == "old"
    assert await ledger.reusable_run("fp-broken", "new", 72) is None


async def test_immaterial_match_compares_against_the_original_analysis(
    database: asyncpg.Pool,
) -> None:
    ledger = Ledger(get_settings().database_url, pool=database)
    original = _sig(_context())
    result = {"specialist_results": [{"status": "SUCCESS", "model": "m"}]}
    await database.execute(
        "INSERT INTO runs(run_id, objective, mode, status, result_json, completed_at) "
        "VALUES('orig','grow','READ_ONLY','DONE',$1::jsonb, now() - interval '1 hour')",
        json.dumps(result),
    )
    await ledger.set_fingerprint("orig", "exact-1", original)
    near = await ledger.immaterial_match(_sig(_context(clicks=1080)), "today", 72)
    assert near is not None and near[0] == "orig"
    assert await ledger.immaterial_match(_sig(_context(clicks=700)), "today", 72) is None
    assert await ledger.immaterial_match(_sig(_context(clicks=1080)), "today", 0) is None


# --- premium escalation -----------------------------------------------------------------------


def test_escalation_triggers_are_deterministic() -> None:
    settings = Settings()
    calm = JudgeOutput(interventions=[_intervention(1), _intervention(2)])
    assert premium_review.escalation_reasons(calm, settings) == []
    risky = JudgeOutput(
        interventions=[
            _intervention(1, risk="HIGH: changes the money page", decision_score=70.0),
            _intervention(2, impact=9, confidence=0.6, decision_score=66.0),
        ]
    )
    assert premium_review.escalation_reasons(risky, settings) == [
        "AMBIGUOUS_TOP_DECISION",
        "HIGH_IMPACT_LOW_CONFIDENCE",
        "HIGH_RISK",
    ]


def test_review_can_only_drop_or_discount() -> None:
    judged = JudgeOutput(interventions=[_intervention(1), _intervention(2), _intervention(3)])
    review = PremiumReviewOutput(
        decisions=[
            PremiumReviewDecision(rank=1, verdict="DROP", reason="evidence is a single day"),
            PremiumReviewDecision(rank=2, verdict="KEEP", confidence_multiplier=0.5, reason="x"),
        ],
        summary="tightened",
    )
    reviewed = premium_review.apply_review(judged, review)
    assert [i.title for i in reviewed.interventions] == ["Fix 3", "Fix 2"] or [
        i.title for i in reviewed.interventions
    ] == ["Fix 2", "Fix 3"]
    assert {i.rank for i in reviewed.interventions} == {1, 2}
    by_title = {i.title: i for i in reviewed.interventions}
    assert by_title["Fix 2"].confidence == 0.45 and by_title["Fix 3"].confidence == 0.9
    with pytest.raises(ValueError, match="unknown ranks"):
        premium_review.apply_review(
            JudgeOutput(interventions=[_intervention(1)]),
            PremiumReviewOutput(
                decisions=[PremiumReviewDecision(rank=3, verdict="DROP", reason="x")],
                summary="s",
            ),
        )


def test_review_input_carries_only_cited_evidence() -> None:
    judged = JudgeOutput(interventions=[_intervention(1)])
    context = {
        "evidence": [
            {"evidence_id": "e1", "payload": {"rows": list(range(20))}},
            {"evidence_id": "e2", "payload": {"secret_of_other_sites": True}},
        ]
    }
    payload = json.loads(
        premium_review.review_input("grow", judged, ["HIGH_RISK"], context, Settings())
    )
    assert [item["evidence_id"] for item in payload["evidence"]] == ["e1"]
    assert payload["evidence"][0]["payload"]["rows_truncated"] == 16


async def test_premium_refusal_keeps_the_judge_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREMIUM_REVIEW_ENABLED", "true")
    monkeypatch.setenv("PREMIUM_REVIEW_MODEL", "premium-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    get_settings.cache_clear()

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise inference.InferenceRefused("ROLE_CALL_CAP: premium_reviewer 2/2 in 24h")

    monkeypatch.setattr(inference, "invoke", refuse)
    judged = JudgeOutput(interventions=[_intervention(1, risk="high"), _intervention(2)])
    final, info = await agents._premium_review("grow", judged, {})
    assert final == judged and info["invoked"] is False
    assert info["skip_reason"].startswith("ROLE_CALL_CAP")


async def test_premium_review_applies_a_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREMIUM_REVIEW_ENABLED", "true")
    monkeypatch.setenv("PREMIUM_REVIEW_MODEL", "premium-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    get_settings.cache_clear()
    review = PremiumReviewOutput(
        decisions=[PremiumReviewDecision(rank=1, verdict="DROP", reason="thin evidence")],
        summary="dropped one",
    )

    async def answer(role: str, **kwargs: Any) -> inference.Outcome[Any]:
        assert role == "premium_reviewer"
        return inference.Outcome(review, "SUCCEEDED", "a1", "premium-model", "p", "premium")

    monkeypatch.setattr(inference, "invoke", answer)
    judged = JudgeOutput(interventions=[_intervention(1, risk="high"), _intervention(2)])
    final, info = await agents._premium_review("grow", judged, {})
    assert [i.title for i in final.interventions] == ["Fix 2"] and info["invoked"] is True


async def test_premium_disabled_by_default() -> None:
    get_settings.cache_clear()
    judged = JudgeOutput(interventions=[_intervention(1, risk="high")])
    final, info = await agents._premium_review("grow", judged, {})
    assert final == judged and info["skip_reason"] == "PREMIUM_DISABLED"


def test_premium_needs_a_model() -> None:
    with pytest.raises(ValueError, match="PREMIUM_REVIEW_MODEL"):
        Settings(premium_review_enabled=True)


# --- incremental evidence (materiality) -------------------------------------------------------


def _context(clicks: float = 1000, top: tuple[str, ...] = ("/a/", "/b/")) -> dict[str, Any]:
    summary = {
        "window": {"current": ["2026-11-01", "2026-11-28"]},
        "current": {
            "clicks": clicks,
            "impressions": 50000,
            "ctr": clicks / 50000,
            "position": 12.4,
        },
        "previous": {"clicks": 1000, "impressions": 50000, "ctr": 0.02, "position": 12.6},
        "delta": {"clicks_pct": (clicks - 1000) / 10, "impressions_pct": 0.0, "ctr_pct": 0.0},
    }
    rows = [
        {"page": page, "clicks": 100 - n, "impressions": 900, "ctr": 0.1, "position": 4.2}
        for n, page in enumerate(top)
    ]
    return {
        "sites": [{"site_id": "gearuptofit.com"}],
        "evidence_note": "Index Engine summary (2026-11-29T05:00:00Z) for 1 sites.",
        "evidence": [
            {
                "evidence_id": "gsc_1",
                "site_id": "gearuptofit.com",
                "kind": "search_performance_summary",
                "payload": summary,
            },
            {
                "evidence_id": "gsc_2",
                "site_id": "gearuptofit.com",
                "kind": "top_pages",
                "payload": {"rows": rows},
            },
            {
                "evidence_id": "tech_1",
                "site_id": "gearuptofit.com",
                "kind": "technical_health",
                "payload": {"robots": {"status": 200}, "probes": [{"status": 200}]},
            },
        ],
    }


def _sig(context: dict[str, Any]) -> dict[str, Any]:
    return materiality.signature(
        objective="grow", mode="READ_ONLY", context=context, prompt_version="p", routing={}
    )


def _changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    return materiality.material_changes(_sig(old), _sig(new))


def test_daily_noise_is_immaterial() -> None:
    noisy = _context(clicks=1150)  # +15%
    noisy["evidence"][0]["evidence_id"] = "gsc_other_window"
    noisy["evidence"][0]["payload"]["window"] = {"current": ["2026-11-02", "2026-11-29"]}
    noisy["evidence"][1]["payload"]["rows"].reverse()  # order within the top rows is noise
    noisy["evidence_note"] = "Index Engine summary (2026-11-30T05:00:00Z) for 1 sites."
    assert _changes(_context(), noisy) == []


def test_real_changes_are_material() -> None:
    base = _context()
    assert _changes(base, _context(clicks=700)) == [
        "gearuptofit.com|search_performance_summary clicks 1000.0 -> 700.0"
    ]
    assert _changes(base, _context(top=("/a/", "/c/"))) == [
        "gearuptofit.com|top_pages: top 5 changed"
    ]
    broken = _context()
    broken["evidence"][2]["payload"]["robots"]["status"] = 503
    assert _changes(base, broken) == ["gearuptofit.com|technical_health: changed"]
    unavailable = _context()
    unavailable["evidence_note"] += " Connector errors: gsc: 403"
    assert _changes(base, unavailable)[0].startswith("context differs")
    fewer = copy.deepcopy(base)
    fewer["evidence"].pop()
    assert _changes(base, fewer)[0].startswith("context differs")


def test_small_counts_need_an_absolute_move() -> None:
    small = _context(clicks=10)
    assert _changes(small, _context(clicks=25)) == []  # +150% but only 15 clicks
    assert _changes(small, _context(clicks=40)) != []


def test_position_noise_floors() -> None:
    base = _context()
    few = copy.deepcopy(base)
    few["evidence"][0]["payload"]["current"]["impressions"] = 40
    jumpy = copy.deepcopy(few)
    jumpy["evidence"][0]["payload"]["current"]["position"] = 4.0  # 12.4 -> 4.0 on 40 impressions
    assert _changes(few, jumpy) == []
    deep = copy.deepcopy(base)
    deep["evidence"][0]["payload"]["current"]["position"] = 50.0
    drift = copy.deepcopy(deep)
    drift["evidence"][0]["payload"]["current"]["position"] = 53.0  # within 10% at position 50
    assert _changes(deep, drift) == []
    slide = copy.deepcopy(base)
    slide["evidence"][0]["payload"]["current"]["position"] = 14.0  # 12.4 -> 14.0 on 50k imps
    assert _changes(base, slide) == [
        "gearuptofit.com|search_performance_summary position 12.4 -> 14.0"
    ]
