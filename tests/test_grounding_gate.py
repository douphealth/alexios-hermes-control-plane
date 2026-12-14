from typing import Any

from alexios_hermes_control_plane.activities.agents import _eligible_specialist_results
from alexios_hermes_control_plane.schemas.common import Intervention, JudgeOutput
from alexios_hermes_control_plane.services import grounding

PAGE = "https://gearuptofit.com/best-running-shoes/"
CONTEXT: dict[str, Any] = {
    "sites": [{"site": "gearuptofit.com"}, {"site": "plantastichaven.com"}],
    "evidence": [
        {
            "evidence_id": "e1",
            "source": "gsc",
            "summary": "top pages",
            "site_id": "gearuptofit.com",
            "payload": {"rows": [{"page": PAGE, "clicks": 3, "impressions": 900}]},
        },
        {
            "evidence_id": "e2",
            "source": "technical",
            "summary": "probes",
            "site_id": "gearuptofit.com",
            "payload": {"probes": [{"url": "https://gearuptofit.com/"}]},
        },
        {
            "evidence_id": "p1",
            "source": "gsc",
            "summary": "top pages",
            "site_id": "plantastichaven.com",
            "payload": {"rows": [{"page": "https://plantastichaven.com/monstera/"}]},
        },
    ],
}


def _finding(
    fid: str, verification: str, confidence: float = 0.8, evidence: list[str] | None = None
) -> dict[str, object]:
    return {
        "finding_id": fid,
        "category": "seo",
        "title": fid,
        "summary": "summary",
        "impact": 7,
        "confidence": confidence,
        "evidence_ids": evidence if evidence is not None else ["e1"],
        "recommended_action": "act",
        "verification": verification,
    }


def _intervention(**overrides: Any) -> Intervention:
    data: dict[str, Any] = {
        "rank": 1,
        "title": "Rewrite title for CTR",
        "target": PAGE,
        "action": "rewrite title",
        "impact": 7,
        "confidence": 0.9,
        "revenue_alignment": 7,
        "effort": 2,
        "risk": "low",
        "reversibility": 9,
        "time_to_signal": 6,
        "evidence_ids": ["e1"],
        "expected_signal": "CTR up",
    }
    data.update(overrides)
    return Intervention.model_validate(data)


def _ground(
    interventions: list[Intervention], findings: list[dict[str, object]]
) -> grounding.GroundingResult:
    index = grounding.EvidenceIndex.from_context(CONTEXT)
    eligible, _ = grounding.eligible_findings(
        [{"agent": "strategist", "findings": findings}], index
    )
    return grounding.ground_interventions(interventions, eligible, index, CONTEXT["sites"])


def test_grounding_gate_removes_unverified_and_ungrounded() -> None:
    result = _eligible_specialist_results(
        [
            {
                "agent": "strategist",
                "findings": [
                    _finding("grounded", "GROUNDED"),
                    _finding("partial", "PARTIAL"),
                    _finding("ungrounded", "UNGROUNDED"),
                    _finding("unverified", "UNVERIFIED"),
                ],
            }
        ],
        CONTEXT,
    )
    findings = result[0]["findings"]
    assert [item["finding_id"] for item in findings] == [
        "strategist:grounded",
        "strategist:partial",
    ]


def test_partial_finding_confidence_is_discounted() -> None:
    result = _eligible_specialist_results(
        [{"agent": "strategist", "findings": [_finding("partial", "PARTIAL", 0.8)]}], CONTEXT
    )
    assert result[0]["findings"][0]["confidence"] == 0.4


def test_grounding_gate_does_not_mutate_original_payload() -> None:
    original = [{"agent": "strategist", "findings": [_finding("partial", "PARTIAL", 0.8)]}]
    _eligible_specialist_results(original, CONTEXT)
    findings = original[0]["findings"]
    assert isinstance(findings, list)
    assert findings[0]["confidence"] == 0.8
    assert findings[0]["finding_id"] == "partial"


def test_findings_citing_only_invented_evidence_are_ineligible() -> None:
    index = grounding.EvidenceIndex.from_context(CONTEXT)
    eligible, rejected = grounding.eligible_findings(
        [
            {
                "agent": "diagnostician",
                "findings": [
                    _finding("a", "GROUNDED", evidence=["made-up"]),
                    _finding("b", "GROUNDED", evidence=["made-up", "e2"]),
                ],
            }
        ],
        index,
    )
    kept = eligible[0]["findings"]
    assert [f["finding_id"] for f in kept] == ["diagnostician:b"]
    assert kept[0]["evidence_ids"] == ["e2"]
    assert rejected == [{"finding_id": "diagnostician:a", "reason": "NO_KNOWN_EVIDENCE"}]


def test_finding_ids_are_unique_across_and_within_roles() -> None:
    index = grounding.EvidenceIndex.from_context(CONTEXT)
    eligible, _ = grounding.eligible_findings(
        [
            {"agent": "diagnostician", "findings": [_finding("f1", "GROUNDED")] * 2},
            {"agent": "strategist", "findings": [_finding("f1", "GROUNDED")]},
        ],
        index,
    )
    ids = [f["finding_id"] for payload in eligible for f in payload["findings"]]
    assert ids == ["diagnostician:f1", "diagnostician:f1~2", "strategist:f1"]
    assert len(ids) == len(set(ids))


def test_grounded_intervention_is_production_eligible_and_confidence_clamped() -> None:
    result = _ground([_intervention()], [_finding("f", "GROUNDED", 0.7)])
    [item] = result.interventions
    assert item.production_eligible is True
    assert item.confidence == 0.7  # judge said 0.9: clamped to the strongest supporting finding
    assert item.finding_ids == ["strategist:f"]
    assert any(p.startswith("CONFIDENCE_CLAMPED") for p in item.grounding)


def test_partial_support_never_authorizes_production() -> None:
    result = _ground([_intervention()], [_finding("f", "PARTIAL", 0.8)])
    [item] = result.interventions
    assert item.production_eligible is False
    assert item.confidence == 0.4
    assert "PARTIAL_SUPPORT_NOT_PRODUCTION_ELIGIBLE" in item.grounding


def test_mixed_grounded_and_partial_support_is_not_production_eligible() -> None:
    findings = [_finding("g", "GROUNDED"), _finding("p", "PARTIAL", evidence=["e1"])]
    [item] = _ground([_intervention()], findings).interventions
    assert item.production_eligible is False


def test_rejections_invented_target_unknown_evidence_cross_site_unsupported() -> None:
    findings = [_finding("f", "GROUNDED"), _finding("p", "GROUNDED", evidence=["p1"])]
    cases = {
        "TARGET_NOT_IN_CITED_EVIDENCE": _intervention(
            target="https://gearuptofit.com/invented-page/"
        ),
        "UNKNOWN_EVIDENCE_ID": _intervention(evidence_ids=["e1", "ghost"]),
        "NO_EVIDENCE": _intervention(evidence_ids=[]),
        "EVIDENCE_FROM_ANOTHER_SITE": _intervention(evidence_ids=["e1", "p1"]),
        "TARGET_SITE_NOT_IN_PORTFOLIO": _intervention(
            target="https://unknown-site.com/x/", evidence_ids=["e1"]
        ),
        "INVALID_TARGET": _intervention(target="the homepage"),
    }
    result = _ground(list(cases.values()), findings)
    assert result.interventions == []
    assert [r["reason"] for r in result.rejected] == list(cases)

    unsupported = _ground([_intervention(evidence_ids=["e2"], target="gearuptofit.com")], findings)
    assert [r["reason"] for r in unsupported.rejected] == ["NO_SUPPORTING_FINDING"]


def test_site_level_target_is_a_recommendation_not_executable() -> None:
    result = _ground(
        [_intervention(target="gearuptofit.com", evidence_ids=["e2"])],
        [_finding("f", "GROUNDED", evidence=["e2"])],
    )
    [item] = result.interventions
    assert item.production_eligible is False
    assert "SITE_LEVEL_TARGET_NOT_EXECUTABLE" in item.grounding


def test_grounding_fields_are_hidden_from_the_model_output_schema() -> None:
    from openai.lib._pydantic import to_strict_json_schema

    schema = to_strict_json_schema(JudgeOutput)
    properties = schema["$defs"]["Intervention"]["properties"]
    assert not {"production_eligible", "finding_ids", "grounding"} & set(properties)


def test_grounding_resolves_registered_short_site_id() -> None:
    sites = [
        {"site": "gearuptofit.com", "site_id": "gearuptofit"},
        {"site": "plantastichaven.com", "site_id": "plantastichaven"},
    ]
    evidence = [{**CONTEXT["evidence"][0], "site_id": "gearuptofit"}]
    index = grounding.EvidenceIndex.from_context({"sites": sites, "evidence": evidence})
    eligible, _ = grounding.eligible_findings(
        [{"agent": "strategist", "findings": [_finding("f", "GROUNDED")]}], index
    )
    result = grounding.ground_interventions([_intervention()], eligible, index, sites)
    assert result.interventions[0].production_eligible
    wrong = grounding.ground_interventions(
        [_intervention(target="https://gearuptofit/best-running-shoes/")], eligible, index, sites
    )
    assert wrong.interventions == []
    assert wrong.rejected[0]["reason"] == "TARGET_SITE_NOT_IN_PORTFOLIO"
