"""Deterministic detectors on AEO Engine evidence (services/pathways.py): SYNTHETIC data."""

from datetime import date
from typing import Any

import pytest
from engine_fixtures import SITE, files, geo, recovery

from alexios_hermes_control_plane.activities import engine_evidence
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import opportunities, pathways

TODAY = date(2026, 12, 14)
AEO_CODES = {
    "AI_VISIBILITY_LOSS",
    "AI_CRAWLER_BLOCKED",
    "NOT_ANSWER_FIRST",
    "INDEX_RECOVERY_STALLED",
    "ENGINE_ACTION_HIGH_VALUE",
    "SITE_INDEX_SUPPRESSED",
}


def _evidence(**overrides: Any) -> list[dict[str, Any]]:
    evidence, _ = engine_evidence.build_evidence(
        [SITE], files(**overrides), "example/aeo", TODAY, "now", 3
    )
    return evidence


def _codes(found: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for item in found:
        out.setdefault(item["code"], []).append(item["target"])
    return out


def test_every_aeo_code_has_priors_kind_and_scope() -> None:
    by_kind = {c for codes in pathways.CODES_BY_KIND.values() for c in codes}
    assert set(pathways.PRIORS) >= AEO_CODES and by_kind >= AEO_CODES
    assert set(pathways.SCOPES) == AEO_CODES - {"ENGINE_ACTION_HIGH_VALUE"}


def test_detections_cite_evidence_and_carry_scope() -> None:
    evidence = _evidence()
    found, covered = pathways.detect(evidence)
    assert _codes(found) == {
        "AI_VISIBILITY_LOSS": ["https://x.test/lost/"],
        "AI_CRAWLER_BLOCKED": ["https://x.test/blocked/"],
        "NOT_ANSWER_FIRST": ["https://x.test/rambling/"],  # the 1-session page is below the floor
        "INDEX_RECOVERY_STALLED": ["https://x.test/stalled/"],  # not the uninspected one
        "ENGINE_ACTION_HIGH_VALUE": ["https://x.test/compare/"],  # P1, owner, valued in clicks
    }
    assert {(SITE, code) for code in AEO_CODES} <= covered
    ids = {e["kind"]: e["evidence_id"] for e in evidence}
    scopes = {o["code"]: o["scope"] for o in found}
    assert scopes == {
        "AI_VISIBILITY_LOSS": "answerability",
        "AI_CRAWLER_BLOCKED": "answerability",
        "NOT_ANSWER_FIRST": "answerability",
        "INDEX_RECOVERY_STALLED": "canonical_redirect_index_recovery",
        "ENGINE_ACTION_HIGH_VALUE": "content",
    }
    for item in found:
        assert item["observed"]["scope"] == item["scope"]  # stored with the opportunity
        assert item["evidence_ids"] and set(item["evidence_ids"]) <= set(ids.values())
        assert item["acceptance_criteria"] and item["priority"] > 0
    loss = next(o for o in found if o["code"] == "AI_VISIBILITY_LOSS")
    assert loss["observed"]["ai_sessions"] == [12.0, 0.0] and loss["observed"]["stake"] == 12.0
    stalled = next(o for o in found if o["code"] == "INDEX_RECOVERY_STALLED")
    assert stalled["observed"]["stake"] == 20.0  # 15 Google + 5 Bing clicks from the cohort row
    assert stalled["observed"]["checkpoint_days"] == 14
    action = next(o for o in found if o["code"] == "ENGINE_ACTION_HIGH_VALUE")
    assert action["observed"]["aeo_action_id"] == 1
    assert action["uncertainty"] == pytest.approx(0.6)  # prior 0.5 + medium confidence 0.1


def test_held_or_missing_measurements_judge_and_cover_nothing() -> None:
    held = _evidence(**{f"data/geo/{SITE}.json": geo(losses_status="held")})
    found, covered = pathways.detect(held)
    assert "AI_VISIBILITY_LOSS" not in _codes(found)
    assert (SITE, "AI_VISIBILITY_LOSS") not in covered  # an open loss stays open
    assert (SITE, "AI_CRAWLER_BLOCKED") in covered
    missing_doc = geo(status="missing", losses_status="missing", sessions=None)
    missing_doc["ai_visibility"]["pages"] = []
    missing = _evidence(**{f"data/geo/{SITE}.json": missing_doc})
    found, covered = pathways.detect(missing)
    assert not {"AI_CRAWLER_BLOCKED", "NOT_ANSWER_FIRST"} & set(_codes(found))
    assert not {(SITE, "AI_CRAWLER_BLOCKED"), (SITE, "NOT_ANSWER_FIRST")} & covered
    # No recovery file for the site: the code is not covered at all.
    found, covered = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": None}))
    assert (SITE, "INDEX_RECOVERY_STALLED") not in covered


def test_stale_and_thin_evidence_add_uncertainty() -> None:
    fresh = {o["code"]: o for o in pathways.detect(_evidence())[0]}
    stale_doc = geo(updated="2026-12-01")
    stale = {
        o["code"]: o for o in pathways.detect(_evidence(**{f"data/geo/{SITE}.json": stale_doc}))[0]
    }
    for code in ("AI_VISIBILITY_LOSS", "AI_CRAWLER_BLOCKED", "NOT_ANSWER_FIRST"):
        assert stale[code]["uncertainty"] == pytest.approx(fresh[code]["uncertainty"] + 0.2)
        assert stale[code]["priority"] < fresh[code]["priority"]
    few = geo(status="too_few", sessions=9)
    thin = {o["code"]: o for o in pathways.detect(_evidence(**{f"data/geo/{SITE}.json": few}))[0]}
    assert thin["NOT_ANSWER_FIRST"]["uncertainty"] > fresh["NOT_ANSWER_FIRST"]["uncertainty"]


def test_a_site_the_aeo_engine_reports_suppressed_is_one_site_level_recovery() -> None:
    doc = recovery()
    found, covered = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": doc}))
    assert "SITE_INDEX_SUPPRESSED" not in _codes(found)  # suppressed False: judged, nothing found
    assert (SITE, "SITE_INDEX_SUPPRESSED") in covered
    doc["suppressed"] = True
    evidence = _evidence(**{f"data/recovery/{SITE}.json": doc})
    found, _ = pathways.detect(evidence)
    (site_level,) = [o for o in found if o["code"] == "SITE_INDEX_SUPPRESSED"]
    assert site_level["target"] == SITE and site_level["pathway"] == "RECOVERY"
    assert site_level["scope"] == "canonical_redirect_index_recovery"
    observed = site_level["observed"]
    assert (observed["indexed"], observed["total"], observed["indexed_share"]) == (3, 20, 0.15)
    assert observed["stake"] == 20.0 and observed["stake_unit"].startswith("clicks")
    assert site_level["reason_codes"] == ["SITE_INDEX_SUPPRESSED", "AEO_REPORTS_SUPPRESSED"]
    assert [c["check"] for c in site_level["acceptance_criteria"]][1] == "more than 3 pages indexed"
    assert site_level["evidence_ids"] == [
        e["evidence_id"] for e in evidence if e["kind"] == "engine_recovery"
    ]
    # Anything but an explicit True is not "suppressed" (3 of 20 indexed is above the floor).
    for value in (None, "true", 1):
        doc["suppressed"] = value
        found, _ = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": doc}))
        assert "SITE_INDEX_SUPPRESSED" not in _codes(found)


def test_almost_nothing_indexed_is_a_site_level_recovery_without_the_flag() -> None:
    doc = recovery()
    doc["suppressed"], doc["indexed"], doc["total"] = False, 0, 20
    found, _ = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": doc}))
    (site_level,) = [o for o in found if o["code"] == "SITE_INDEX_SUPPRESSED"]
    assert site_level["reason_codes"][1] == "INDEXED_SHARE_BELOW_5PCT"
    assert site_level["observed"]["aeo_suppressed"] is False
    # Too few pages to judge a share, or no counts at all: nothing.
    for indexed, total in ((0, 19), (None, 20), (0, None), (1, 20)):
        doc["indexed"], doc["total"] = indexed, total
        found, _ = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": doc}))
        assert "SITE_INDEX_SUPPRESSED" not in _codes(found), (indexed, total)


def test_recovery_without_inspection_is_unknown_not_stalled() -> None:
    doc = recovery()
    for entry in doc["tracking"].values():
        entry["checks"]["14"]["state"] = None
    found, _ = pathways.detect(_evidence(**{f"data/recovery/{SITE}.json": doc}))
    assert "INDEX_RECOVERY_STALLED" not in _codes(found)


def test_detector_caps_per_site_and_code() -> None:
    doc = geo()
    doc["ai_visibility"]["pages"] = [
        {"url": f"https://x.test/p{i}/", "sessions": 10 + i, "crawlers_ok": False}
        for i in range(pathways.MAX_PER_SITE_CODE + 3)
    ]
    found, _ = pathways.detect(_evidence(**{f"data/geo/{SITE}.json": doc}))
    blocked = [o for o in found if o["code"] == "AI_CRAWLER_BLOCKED"]
    assert len(blocked) == pathways.MAX_PER_SITE_CODE
    assert min(o["observed"]["stake"] for o in blocked) == 13.0  # the largest stakes kept


async def test_scope_is_stored_without_a_migration(database: None) -> None:
    found, covered = pathways.detect(_evidence())
    await opportunities.record_detected(found, covered)
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        "SELECT code, observed->>'scope' AS scope FROM opportunities WHERE site_id=$1", SITE
    )
    assert {r["code"]: r["scope"] for r in rows} == {o["code"]: o["scope"] for o in found}
