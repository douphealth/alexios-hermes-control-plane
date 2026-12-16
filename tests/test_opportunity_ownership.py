"""Opportunities carry their ownership scope and owner engine, and a measurement holdout drawn once
(services/opportunities.py, db/migrations/014_opportunity_dispatch.sql). SYNTHETIC data only."""

from datetime import date
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from engine_fixtures import OWNERSHIP_YAML, SITE, files

from alexios_hermes_control_plane.activities import engine_evidence
from alexios_hermes_control_plane.services import opportunities, pathways
from alexios_hermes_control_plane.services.ownership import (
    ownership_from_payload,
    parse_ownership,
)

TODAY = date(2026, 12, 14)
OWNERS = parse_ownership(OWNERSHIP_YAML)


def _evidence() -> list[dict[str, Any]]:
    evidence, _ = engine_evidence.build_evidence([SITE], files(), "example/aeo", TODAY, "now", 3)
    return evidence


async def _store(database: asyncpg.Pool, evidence: list[dict[str, Any]]) -> None:
    for item in evidence:
        await database.execute(
            "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
            "VALUES($1, 'aeo_engine', $2, $3, 's', '{}') ON CONFLICT DO NOTHING",
            item["evidence_id"],
            item.get("site_id"),
            item["kind"],
        )


async def _rows(database: asyncpg.Pool) -> dict[str, asyncpg.Record]:
    rows = await database.fetch("SELECT * FROM opportunities")
    return {r["code"]: r for r in rows}


def test_the_ownership_payload_round_trips_and_refuses_unknown_versions() -> None:
    (item,) = [e for e in _evidence() if e["kind"] == "engine_ownership"]
    rebuilt = ownership_from_payload(item["payload"])
    assert rebuilt == OWNERS
    assert ownership_from_payload({**item["payload"], "version": 4}) is None
    assert ownership_from_payload({**item["payload"], "version": True}) is None
    assert ownership_from_payload({**item["payload"], "engines": []}) is None
    assert ownership_from_payload(None) is None
    assert OWNERS.claimants("content") == ("aeo",)
    assert OWNERS.claimants("nobody_owns_this") == ()


async def test_scope_and_owner_engine_are_stored_from_the_contract(
    database: asyncpg.Pool,
) -> None:
    evidence = _evidence()
    await _store(database, evidence)
    found, covered = pathways.detect(evidence)
    await opportunities.record_detected(found, covered, owners=OWNERS)
    rows = await _rows(database)
    assert rows["NOT_ANSWER_FIRST"]["scope"] == "answerability"
    assert rows["NOT_ANSWER_FIRST"]["owner_engine"] == "aeo"
    assert rows["INDEX_RECOVERY_STALLED"]["scope"] == "canonical_redirect_index_recovery"
    assert rows["INDEX_RECOVERY_STALLED"]["owner_engine"] == "index-engine"
    # The AEO queue row's own scope (source group:content).
    assert rows["ENGINE_ACTION_HIGH_VALUE"]["scope"] == "content"
    assert rows["ENGINE_ACTION_HIGH_VALUE"]["owner_engine"] == "aeo"
    assert {r["dispatch_state"] for r in rows.values()} == {"NOT_DISPATCHED"}
    assert not any(r["holdout"] for r in rows.values())
    listed = {o["code"]: o for o in await opportunities.listing(None, 50)}
    assert listed["NOT_ANSWER_FIRST"]["owner_engine"] == "aeo"
    for key in ("scope", "dispatch_state", "dispatch_ref", "holdout", "completed_ref"):
        assert key in listed["NOT_ANSWER_FIRST"]


async def test_unknown_contract_or_unowned_scope_leaves_the_owner_unknown(
    database: asyncpg.Pool,
) -> None:
    evidence = _evidence()
    found, covered = pathways.detect(evidence)
    await opportunities.record_detected(found, covered, owners=None)
    rows = await _rows(database)
    assert rows["NOT_ANSWER_FIRST"]["scope"] == "answerability"
    assert {r["owner_engine"] for r in rows.values()} == {None}
    # A later run that reads the contract fills the owner in (not yet handed over).
    await opportunities.record_detected(found, covered, owners=OWNERS)
    assert (await _rows(database))["NOT_ANSWER_FIRST"]["owner_engine"] == "aeo"
    # A run without the contract keeps the known owner while the scope is unchanged.
    await opportunities.record_detected(found, covered, owners=None)
    assert (await _rows(database))["NOT_ANSWER_FIRST"]["owner_engine"] == "aeo"
    # A scope no engine owns has no owner.
    unowned = {**found[0], "scope": "made_up_scope", "observed": dict(found[0]["observed"])}
    unowned["opportunity_id"] = "opp-unowned"
    await opportunities.record_detected([unowned], set(), owners=OWNERS)
    row = await database.fetchrow("SELECT * FROM opportunities WHERE opportunity_id='opp-unowned'")
    assert row["scope"] == "made_up_scope" and row["owner_engine"] is None


async def test_scope_falls_back_to_observed_for_older_detections(database: asyncpg.Pool) -> None:
    found, covered = pathways.detect(_evidence())
    item = next(o for o in found if o["code"] == "AI_CRAWLER_BLOCKED")
    legacy = {k: v for k, v in item.items() if k != "scope"}
    await opportunities.record_detected([legacy], set(), owners=OWNERS)
    row = (await _rows(database))["AI_CRAWLER_BLOCKED"]
    assert row["scope"] == "answerability" and row["owner_engine"] == "aeo"


def test_holdout_draw_is_deterministic_salted_and_near_its_fraction() -> None:
    first = opportunities.holdout_draw("x.test", "https://x.test/a/", "LOW_CTR")
    assert first == opportunities.holdout_draw("www.X.test", "http://www.x.test/a", "LOW_CTR")
    assert first != opportunities.holdout_draw("x.test", "https://x.test/a/", "STRIKING_DISTANCE")
    assert 0.0 <= first < 1.0
    assert not opportunities.held_out("x.test", "https://x.test/a/", "LOW_CTR", 0.0)
    assert opportunities.held_out("x.test", "https://x.test/a/", "LOW_CTR", 1.0)
    draws = [
        opportunities.held_out("x.test", f"https://x.test/p{i}/", "LOW_CTR", 0.2)
        for i in range(4000)
    ]
    assert 0.18 <= sum(draws) / len(draws) <= 0.22


async def test_holdouts_are_drawn_once_recorded_and_never_redrawn(database: asyncpg.Pool) -> None:
    evidence = _evidence()
    await _store(database, evidence)
    found, covered = pathways.detect(evidence)
    first = await opportunities.record_detected(found, covered, owners=OWNERS, holdout_fraction=1.0)
    assert first["held_out"] == first["created"] == len(found)
    rows = await _rows(database)
    assert {r["dispatch_state"] for r in rows.values()} == {"HELD_OUT"}
    assert all(r["holdout"] for r in rows.values())
    assert all(r["holdout_at"] is not None for r in rows.values())  # took part in the draw
    target = rows["NOT_ANSWER_FIRST"]["opportunity_id"]
    events = await opportunities.history(target)
    assert [(e["from_state"], e["to_state"], e["actor"]) for e in events][-1] == (
        "PRIORITIZED",
        "PRIORITIZED",
        "holdout",
    )
    assert events[-1]["note"].startswith("HELD_OUT:")
    # A refresh at fraction 0 never re-draws: still held out, no new holdout event.
    again = await opportunities.record_detected(found, covered, owners=OWNERS, holdout_fraction=0.0)
    assert again["held_out"] == 0 and again["refreshed"] == len(found)
    assert all(r["holdout"] for r in (await _rows(database)).values())
    assert len(await opportunities.history(target)) == len(events)


async def test_only_drawn_opportunities_are_marked_for_the_holdout_comparison(
    database: asyncpg.Pool,
) -> None:
    """holdout=false alone is not "randomized to be worked on": a row detected with
    HOLDOUT_FRACTION 0 (or before holdouts existed) has no holdout_at and stays out of the
    comparison; a row in a draw has holdout_at in either arm."""
    evidence = _evidence()
    await _store(database, evidence)
    found, covered = pathways.detect(evidence)
    await opportunities.record_detected(found, covered, owners=OWNERS, holdout_fraction=0.0)
    rows = await _rows(database)
    assert all(not r["holdout"] and r["holdout_at"] is None for r in rows.values())
    await database.execute("DELETE FROM opportunity_events")
    await database.execute("DELETE FROM opportunities")
    # A fraction too small to hold any of these out still draws: every row is in the worked-on arm.
    tiny = 1e-9
    await opportunities.record_detected(found, covered, owners=OWNERS, holdout_fraction=tiny)
    rows = await _rows(database)
    assert all(not r["holdout"] and r["holdout_at"] is not None for r in rows.values())


async def test_a_holdout_is_never_authorized_but_can_be_rejected(database: asyncpg.Pool) -> None:
    found, covered = pathways.detect(_evidence())
    await opportunities.record_detected(found[:2], covered, owners=OWNERS, holdout_fraction=1.0)
    held, other = (o["opportunity_id"] for o in found[:2])
    with pytest.raises(opportunities.InvalidTransition, match="held out for measurement"):
        await opportunities.decide(held, "AUTHORIZED", "owner", "go")
    # The database refuses it too, whatever the application does.
    with pytest.raises(asyncpg.CheckViolationError):
        await database.execute(
            "UPDATE opportunities SET state='AUTHORIZED' WHERE opportunity_id=$1", held
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await database.execute(
            "UPDATE opportunities SET dispatch_state='DISPATCHED' WHERE opportunity_id=$1", held
        )
    rejected = await opportunities.decide(other, "REJECTED", "owner", "not worth it")
    assert rejected["state"] == "REJECTED" and rejected["dispatch_state"] == "HELD_OUT"
