"""Routing authorized opportunities to the engine that owns them, and completion read from the
engines' edit log (services/dispatch.py, activities/ledger.py). SYNTHETIC data only: domains,
URLs, ids and numbers are invented; field names follow docs/engine-contracts.md C11.A/C17.C and
the AEO Engine's data/actions.json and data/fixes files."""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from engine_fixtures import OWNERSHIP_YAML, SITE, actions, files

from alexios_hermes_control_plane.activities import engine_evidence, ledger
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import dispatch, learning, opportunities, pathways
from alexios_hermes_control_plane.services.engine_logs import EditLog, EngineEdit, SourceRead
from alexios_hermes_control_plane.services.ownership import parse_ownership

TODAY = date(2026, 12, 14)
OWNERS = parse_ownership(OWNERSHIP_YAML)


def queue_rows(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    """The fixture queue plus extra open rows on SITE."""
    base = {"site": SITE, "status": "open", "added": "2026-12-02", "last_seen": "2026-12-14"}
    return [*actions(), *({**base, **row} for row in extra)]


ANSWER_ROW = {
    "id": 11,
    "action": "put the answer in the first paragraph",
    "source": "seo:questions",
    "priority": "P3",
    "executor": "auto",
    "execution": "AUTO_EXECUTE",
    "handler": "fix:faq_schema",  # -> answerability (the contract's writes map)
    "link": "https://www.x.test/rambling",  # same page as https://x.test/rambling/
}
LINKS_ROW = {
    "id": 12,
    "action": "add internal links to the blocked page",
    "source": "links",
    "priority": "P3",
    "executor": "auto",
    "handler": "fix:internal_links",  # -> internal_links: another scope
    "link": "https://x.test/blocked/",
}
BLOCKED_ROW = {
    "id": 13,
    "action": "let AI crawlers read the page",
    "source": "geo:crawlers",
    "priority": "P2",
    "executor": "owner",
    "handler": "prepare.faq_schema",
    "link": "https://x.test/blocked/",
}


def build(rows: list[dict[str, Any]] | None = None, stale: bool = False) -> list[dict[str, Any]]:
    overrides: dict[str, Any] = {"data/actions.json": rows if rows is not None else queue_rows()}
    day = TODAY + timedelta(days=30) if stale else TODAY
    evidence, _ = engine_evidence.build_evidence(
        [SITE], files(**overrides), "example/aeo", day, "now", 3
    )
    return evidence


async def store(database: asyncpg.Pool, evidence: list[dict[str, Any]]) -> None:
    for item in evidence:
        await database.execute(
            "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
            "VALUES($1, 'aeo_engine', $2, $3, 's', $4::jsonb) "
            "ON CONFLICT (evidence_id) DO UPDATE SET last_seen_at = now()",
            item["evidence_id"],
            item.get("site_id"),
            item["kind"],
            json.dumps(item["payload"]),
        )


async def seed(database: asyncpg.Pool, evidence: list[dict[str, Any]]) -> dict[str, str]:
    """Record this evidence's detections (owners from the contract) and return code -> id."""
    await store(database, evidence)
    found, covered = pathways.detect(evidence)
    await opportunities.record_detected(found, covered, owners=OWNERS)
    return {o["code"]: o["opportunity_id"] for o in found}


async def authorize(*ids: str) -> None:
    for oid in ids:
        await opportunities.decide(oid, "AUTHORIZED", "owner", "go")


async def row(database: asyncpg.Pool, oid: str) -> asyncpg.Record:
    return await database.fetchrow("SELECT * FROM opportunities WHERE opportunity_id=$1", oid)


def opp(**fields: Any) -> dict[str, Any]:
    return {
        "opportunity_id": "o1",
        "site_id": SITE,
        "target": "https://x.test/rambling/",
        "title": "AI landing page does not answer first: https://x.test/rambling/",
        "code": "NOT_ANSWER_FIRST",
        "scope": "answerability",
        "owner_engine": "aeo",
        "dispatch_state": "NOT_DISPATCHED",
        "observed": {},
        "acceptance_criteria": [
            {"check": "answer_first true for the page", "within_days": 28},
            "a plain-text criterion",
        ],
        **fields,
    }


# ---------------------------------------------------------------- matching rules (pure)


def test_a_queue_row_on_the_same_canonical_page_and_scope_is_dispatched() -> None:
    queue = dispatch.queues_from(build(queue_rows(LINKS_ROW, ANSWER_ROW)))[SITE]
    routing = dispatch.match(opp(), queue, OWNERS)
    assert (routing.state, routing.ref) == ("DISPATCHED", "aeo:data/actions.json#11")
    assert "the AEO Engine's fixer does it itself" in routing.note
    assert routing.note.startswith("DISPATCHED:")


def test_another_scope_on_the_same_page_is_not_a_match() -> None:
    queue = dispatch.queues_from(build(queue_rows(LINKS_ROW)))[SITE]
    routing = dispatch.match(opp(target="https://x.test/blocked/"), queue, OWNERS)
    assert routing.state == "NEEDS_OWNER_ACTION" and routing.ref is None
    assert "is this page with scope `answerability`" in routing.note


def test_the_instruction_is_built_from_the_acceptance_criteria() -> None:
    routing = dispatch.match(opp(), None, OWNERS)
    assert routing.state == "NEEDS_OWNER_ACTION"
    assert routing.note == (
        "NEEDS_OWNER_ACTION: AEO Engine owns `answerability` (ownership contract v3); its queue "
        "was not read (no AEO Engine actions evidence for x.test). Ask AEO Engine "
        "(example/aeo-optimization) to take it: AI landing page does not answer first: "
        "https://x.test/rambling/ (https://x.test/rambling/). Done when: answer_first true for "
        "the page (within 28 days); a plain-text criterion. Hermes changes nothing here and marks "
        "it done when AEO Engine's edit log shows a `answerability` edit on this page."
    )


def test_engines_without_a_readable_queue_and_stale_queues_need_the_owner() -> None:
    index = dispatch.match(
        opp(owner_engine="index-engine", scope="canonical_redirect_index_recovery"), None, OWNERS
    )
    assert "Index Engine publishes no queue Hermes reads" in index.note
    assert "Ask Index Engine (example/index-engine)" in index.note
    stale = dispatch.queues_from(build(queue_rows(ANSWER_ROW), stale=True))[SITE]
    assert stale.stale
    assert "is stale" in dispatch.match(opp(), stale, OWNERS).note


def test_an_opportunity_raised_from_a_queue_row_is_that_queue_item() -> None:
    queue = dispatch.queues_from(build())[SITE]
    routing = dispatch.match(
        opp(code="ENGINE_ACTION_HIGH_VALUE", scope="content", observed={"aeo_action_id": 1}),
        queue,
        OWNERS,
    )
    assert (routing.state, routing.ref) == ("DISPATCHED", "aeo:data/actions.json#1")
    assert "waits for the owner's approval in the AEO Engine" in routing.note
    # The id alone is enough: the row may have left the evidence's top rows.
    alone = dispatch.match(opp(scope="content", observed={"aeo_action_id": 99}), None, OWNERS)
    assert alone.ref == "aeo:data/actions.json#99"


@pytest.mark.parametrize(
    ("kind", "scope", "compatible"),
    [
        ("affiliate_link_added", "affiliate_links", True),
        ("box_added", "product_boxes", True),
        ("disclosure_added", "disclosures", True),
        ("claims_rewritten", "affiliate_compliance", False),
        ("seo_copy", "product_boxes", False),
        ("canonical fixed", "canonical_redirect_index_recovery", True),
        ("edit", "content", False),
    ],
)
def test_kind_compatibility_for_edits_without_a_scope(
    kind: str, scope: str, compatible: bool
) -> None:
    assert dispatch.kind_compatible(kind, scope) is compatible


def edit(**fields: Any) -> EngineEdit:
    values: dict[str, Any] = {
        "engine": "aeo",
        "site": SITE,
        "url": "https://www.x.test/rambling",
        "kind": "faq_schema",
        "scope": "answerability",
        "on": TODAY,
        "ref": "aeo:data/fixes/x.test.json:faq_schema:41@2026-12-14T08:00:00",
    }
    values.update(fields)
    return EngineEdit(**values)


def test_the_completion_rule() -> None:
    assert dispatch.completes(edit(), opp())
    assert not dispatch.completes(edit(scope="internal_links", kind="internal_links"), opp())
    assert not dispatch.completes(edit(engine="ace"), opp())  # not the owner
    assert not dispatch.completes(edit(url="https://x.test/other/"), opp())
    assert not dispatch.completes(edit(site="other.test"), opp())
    assert not dispatch.completes(edit(), opp(scope=None))
    ace = opp(owner_engine="ace", scope="affiliate_links")
    assert dispatch.completes(edit(engine="ace", kind="affiliate_link_added", scope=None), ace)
    assert not dispatch.completes(edit(engine="ace", kind="claims_rewritten", scope=None), ace)


# ---------------------------------------------------------------- routing (PostgreSQL)


async def test_authorized_opportunities_are_routed_once_and_rechecked(
    database: asyncpg.Pool,
) -> None:
    ids = await seed(database, build())
    await authorize(
        ids["NOT_ANSWER_FIRST"],
        ids["AI_CRAWLER_BLOCKED"],
        ids["INDEX_RECOVERY_STALLED"],
        ids["ENGINE_ACTION_HIGH_VALUE"],
    )
    settings = get_settings()
    evidence = build(queue_rows(ANSWER_ROW, LINKS_ROW))
    counts = await dispatch.route(settings, evidence, OWNERS)
    assert counts == {"dispatched": 2, "needs_owner_action": 2}
    answer = await row(database, ids["NOT_ANSWER_FIRST"])
    assert (answer["dispatch_state"], answer["dispatch_ref"]) == (
        "DISPATCHED",
        "aeo:data/actions.json#11",
    )
    assert answer["state"] == "AUTHORIZED" and answer["dispatched_at"] is not None
    assert (await row(database, ids["ENGINE_ACTION_HIGH_VALUE"]))["dispatch_ref"] == (
        "aeo:data/actions.json#1"
    )
    for code in ("AI_CRAWLER_BLOCKED", "INDEX_RECOVERY_STALLED"):
        waiting = await row(database, ids[code])
        assert waiting["dispatch_state"] == "NEEDS_OWNER_ACTION" and waiting["dispatch_ref"] is None
    events = await opportunities.history(ids["INDEX_RECOVERY_STALLED"])
    assert (events[-1]["from_state"], events[-1]["to_state"], events[-1]["actor"]) == (
        "AUTHORIZED",
        "AUTHORIZED",
        "dispatch",
    )
    assert "URL Inspection reports the page indexed (within 28 days)" in events[-1]["note"]
    # Unauthorized opportunities are never handed over.
    others = await database.fetch(
        "SELECT dispatch_state FROM opportunities WHERE state <> 'AUTHORIZED'"
    )
    assert {r["dispatch_state"] for r in others} == {"NOT_DISPATCHED"}

    # Same queue again: nothing new is recorded.
    before = await database.fetchval("SELECT count(*) FROM opportunity_events")
    assert await dispatch.route(settings, evidence, OWNERS) == {
        "dispatched": 0,
        "needs_owner_action": 0,
    }
    assert await database.fetchval("SELECT count(*) FROM opportunity_events") == before
    # The engine queues the blocked page in its scope: the waiting opportunity is handed over.
    later = build(queue_rows(ANSWER_ROW, LINKS_ROW, BLOCKED_ROW))
    assert (await dispatch.route(settings, later, OWNERS))["dispatched"] == 1
    blocked = await row(database, ids["AI_CRAWLER_BLOCKED"])
    assert (blocked["dispatch_state"], blocked["dispatch_ref"]) == (
        "DISPATCHED",
        "aeo:data/actions.json#13",
    )


async def test_the_newest_stored_queue_is_used_when_the_run_has_none(
    database: asyncpg.Pool,
) -> None:
    ids = await seed(database, build(queue_rows(ANSWER_ROW)))
    await authorize(ids["NOT_ANSWER_FIRST"])
    assert (await dispatch.route(get_settings(), [], OWNERS))["dispatched"] == 1
    assert (await row(database, ids["NOT_ANSWER_FIRST"]))["dispatch_ref"].endswith("#11")


async def test_unknown_owner_and_hermes_owned_work_are_not_routed(
    database: asyncpg.Pool,
) -> None:
    ids = await seed(database, build())
    await database.execute(
        "UPDATE opportunities SET owner_engine=NULL WHERE opportunity_id=$1",
        ids["NOT_ANSWER_FIRST"],
    )
    await database.execute(
        "UPDATE opportunities SET owner_engine='hermes' WHERE opportunity_id=$1",
        ids["AI_CRAWLER_BLOCKED"],
    )
    await authorize(ids["NOT_ANSWER_FIRST"], ids["AI_CRAWLER_BLOCKED"])
    assert await dispatch.route(get_settings(), build(), OWNERS) == {
        "dispatched": 0,
        "needs_owner_action": 0,
    }


# ---------------------------------------------------------------- completion (PostgreSQL)


def fake_log(monkeypatch: pytest.MonkeyPatch, edits: list[EngineEdit]) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def load(settings: Any, sites: list[str], since: date) -> EditLog:
        calls.append((sites, since))
        ordered = sorted(edits, key=lambda e: e.on, reverse=True)
        return EditLog(ordered, [SourceRead("aeo", "data/fixes/x.test.json", "read", len(edits))])

    monkeypatch.setattr(dispatch, "load_edit_log", load)
    return calls


async def test_the_owners_edit_completes_the_opportunity(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await seed(database, build())
    await authorize(
        ids["NOT_ANSWER_FIRST"], ids["AI_CRAWLER_BLOCKED"], ids["INDEX_RECOVERY_STALLED"]
    )
    settings = get_settings()
    await dispatch.route(settings, build(queue_rows(ANSWER_ROW)), OWNERS)
    today = datetime.now(UTC).date()
    owner_edit = edit(on=today)
    calls = fake_log(
        monkeypatch,
        [
            owner_edit,
            edit(on=today - timedelta(days=1), ref="before-authorization"),
            # The blocked page: another scope by the owner, and the right scope by another engine.
            edit(url="https://x.test/blocked/", kind="internal_links", scope="internal_links"),
            edit(url="https://x.test/blocked/", engine="ace", ref="not-the-owner"),
            # The Index Engine's own claim, kind outside the contract's writes map.
            edit(
                engine="index-engine",
                url="https://x.test/stalled/",
                kind="canonical fixed",
                scope=None,
                on=today,
                ref="index-engine:data/coord/x.test.json:2026-12-14:https://x.test/stalled/",
            ),
        ],
    )
    result = await dispatch.complete(settings)
    assert result["checked"] == 3 and result["completed"] == 2
    assert result["edit_sources"] == {"read": 1}
    assert calls == [([SITE], today)]
    done = await row(database, ids["NOT_ANSWER_FIRST"])
    assert (done["state"], done["dispatch_state"], done["completed_ref"]) == (
        "VALIDATED",
        "COMPLETED_BY_OWNER",
        owner_edit.ref,
    )
    assert done["completed_at"] is not None
    stalled = await row(database, ids["INDEX_RECOVERY_STALLED"])
    assert stalled["state"] == "VALIDATED" and stalled["completed_ref"].startswith("index-engine:")
    blocked = await row(database, ids["AI_CRAWLER_BLOCKED"])
    assert (blocked["state"], blocked["dispatch_state"]) == ("AUTHORIZED", "NEEDS_OWNER_ACTION")
    events = await opportunities.history(ids["NOT_ANSWER_FIRST"])
    assert [(e["from_state"], e["to_state"], e["actor"]) for e in events[-2:]] == [
        ("AUTHORIZED", "EXECUTING", "dispatch"),
        ("EXECUTING", "VALIDATED", "dispatch"),
    ]
    assert events[-1]["note"].startswith("COMPLETED_BY_OWNER: AEO Engine edited this page")
    note = (await opportunities.history(ids["INDEX_RECOVERY_STALLED"]))[-1]["note"]
    assert "scope unknown, kind compatible with canonical_redirect_index_recovery" in note
    # MEASURING / LEARNED stay with the learning workstream: no Hermes mutation, no move.
    await learning.advance_from_outcomes()
    assert (await row(database, ids["NOT_ANSWER_FIRST"]))["state"] == "VALIDATED"
    # Done once: nothing waits any more for these two.
    again = await dispatch.complete(settings)
    assert again["checked"] == 1 and again["completed"] == 0


async def test_nothing_waiting_means_no_edit_log_read(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_log(monkeypatch, [])
    assert await dispatch.complete(get_settings()) == {"checked": 0, "completed": 0}
    assert calls == []


# ---------------------------------------------------------------- the ledger step


async def test_ownership_for_the_run_comes_from_evidence_store_or_a_fresh_read(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    evidence = build()
    assert await dispatch.ownership_for_run(settings, evidence, fetch=False) == OWNERS
    assert await dispatch.ownership_for_run(settings, [], fetch=False) is None
    fresh = await dispatch.ownership_for_run(settings, [], fetch=True)  # tests/conftest.py double
    assert fresh is not None and fresh.owner_of("content") is None
    await store(database, evidence)
    assert await dispatch.ownership_for_run(settings, [], fetch=False) == OWNERS
    await database.execute("DELETE FROM evidence_items")
    monkeypatch.setenv("ENGINE_EVIDENCE_ENABLED", "false")
    get_settings.cache_clear()
    assert await dispatch.ownership_for_run(get_settings(), [], fetch=True) is None


async def test_the_ledger_step_records_owners_then_routes_and_completes(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOLDOUT_FRACTION", "0")
    get_settings.cache_clear()
    evidence = build(queue_rows(ANSWER_ROW))
    await store(database, evidence)
    first = await ledger._record_opportunities(evidence)
    assert first["ownership_version"] == 3 and first["held_out"] == 0
    assert first["dispatch"] == {
        "dispatched": 0,
        "needs_owner_action": 0,
        "checked": 0,
        "completed": 0,
    }
    found, _ = pathways.detect(evidence)
    target = next(o["opportunity_id"] for o in found if o["code"] == "NOT_ANSWER_FIRST")
    assert (await row(database, target))["owner_engine"] == "aeo"
    await authorize(target)
    fake_log(monkeypatch, [edit(on=datetime.now(UTC).date())])
    second = await ledger._record_opportunities(evidence)
    assert second["dispatch"]["dispatched"] == 1 and second["dispatch"]["completed"] == 1
    assert (await row(database, target))["dispatch_state"] == "COMPLETED_BY_OWNER"


async def test_a_dispatch_failure_never_loses_the_detection(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(settings: Any) -> dict[str, Any]:
        raise RuntimeError("edit log unreachable")

    monkeypatch.setattr(dispatch, "complete", broken)
    evidence = build()
    counts = await ledger._record_opportunities(evidence)
    assert counts["dispatch"] == {"error": "RuntimeError"}
    assert counts["created"] == counts["detected"] > 0


async def test_a_held_out_opportunity_is_never_routed(database: asyncpg.Pool) -> None:
    evidence = build(queue_rows(ANSWER_ROW))
    await store(database, evidence)
    found, covered = pathways.detect(evidence)
    await opportunities.record_detected(found, covered, owners=OWNERS, holdout_fraction=1.0)
    target = next(o["opportunity_id"] for o in found if o["code"] == "NOT_ANSWER_FIRST")
    with pytest.raises(opportunities.InvalidTransition):
        await authorize(target)
    assert await dispatch.route(get_settings(), evidence, OWNERS) == {
        "dispatched": 0,
        "needs_owner_action": 0,
    }
    assert (await row(database, target))["dispatch_state"] == "HELD_OUT"
