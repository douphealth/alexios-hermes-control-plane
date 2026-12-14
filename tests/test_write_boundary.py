"""The final write boundary against a real PostgreSQL, the AXIOM ledger protocol client (over an
in-memory GitHub double) and an in-memory WordPress with the hermes-cw conditional-write plugin.

Covers: the cross-agent site lock (held by another agent, lost before the write, ledger down, no
token, weekly budget, unresolved writes keep it, stale own locks), authorization revocation and
expiry at the boundary, lease margins, intent identity, compare-and-set races, sites without the
plugin, and durable, independently verified rollback (including the legacy path).
"""

import json
from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from engine_fixtures import OWNERSHIP_YAML
from wp_fake import PRODUCTION_SITES, STAGING_SITES, TARGET, FakeWordPress

from alexios_hermes_control_plane.activities import wordpress, write_safety
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import write_ownership
from alexios_hermes_control_plane.services.ownership import Ownership, parse_ownership
from alexios_hermes_control_plane.services.page_signals import PageSignals

NEW_TITLE = "Best Running Shoes (2026): 9 Picks Compared"
LOCK = "refs/heads/axiom-cc/lock/gearuptofit.com/{}"
RELEASE = "refs/heads/axiom-cc/release/gearuptofit.com/{}"


def mutation(mutation_id: str = "m1", target: str = TARGET, value: str = NEW_TITLE) -> dict:
    return {
        "mutation_id": mutation_id,
        "site_id": "gearuptofit.com",
        "target_url": target,
        "post_id": 7,
        "mutation_type": "TITLE",
        "value": value,
        "reason": "CTR below the position benchmark",
        "evidence_ids": ["e1"],
    }


def snapshot(target: str = TARGET) -> dict[str, Any]:
    return {
        "site_id": "gearuptofit.com",
        "post_id": 7,
        "url": target,
        "slug": target.rstrip("/").rsplit("/", 1)[-1],
        "status": "publish",
        "title_raw": "Best Running Shoes",
        "content_raw": "<p>x</p>",
    }


async def reserve(
    mutation_id: str = "m1", target: str = TARGET, mode: str = "PRODUCTION_APPROVED"
) -> dict[str, Any]:
    return await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": mode,
            "mutation": mutation(mutation_id, target),
            "snapshot": snapshot(target),
        }
    )


def ledger_comment(state: Any, event: dict[str, Any]) -> None:
    head = f"axiom-cc v1 | {event['event']} | {event['site']} | {event['owner']} | x"
    state.comments.append(
        {
            "body": f"{head}\n```json\n{json.dumps(event)}\n```",
            "user": {"login": "bot"},
            "created_at": event.get("ts", "2026-12-01T00:00:00Z"),
        }
    )


@pytest.fixture
async def production(database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> asyncpg.Pool:
    monkeypatch.setenv("ALLOW_PRODUCTION_WRITES", "true")
    get_settings.cache_clear()
    await database.execute(
        "INSERT INTO write_authorizations(site_key, mutation_types, max_mutations, expires_at, "
        "created_by, reason) VALUES('gearuptofit.com', ARRAY['TITLE'], 5, "
        "now() + interval '1 day', 'owner', 'pilot')"
    )
    return database


@pytest.fixture
def wp(database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> FakeWordPress:
    """One fake WordPress serving both environments (the host decides the post link)."""
    fake = FakeWordPress(host="gearuptofit.com")
    monkeypatch.setenv("WORDPRESS_SITES_JSON", PRODUCTION_SITES)
    monkeypatch.setenv("WORDPRESS_STAGING_SITES_JSON", STAGING_SITES)
    get_settings.cache_clear()
    client = fake.client()
    monkeypatch.setattr(wordpress, "_client", lambda site, mode=None: client)

    async def signals(_client: Any, url: str) -> PageSignals:
        return PageSignals(url=url, final_url=url, status=200, canonical=url, noindex=False)

    monkeypatch.setattr(wordpress, "fetch_signals", signals)
    return fake


async def state_of(database: asyncpg.Pool, mutation_id: str = "m1") -> str:
    return str(
        await database.fetchval("SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id)
    )


# ---------------------------------------------------------------- AXIOM cross-agent lock


async def test_production_write_holds_the_site_lock_and_ships_it_back(
    wp: FakeWordPress, production: asyncpg.Pool, axiom: Any
) -> None:
    snap = await wordpress.wordpress_read_target_v2(
        "gearuptofit.com", TARGET, "PRODUCTION_APPROVED"
    )
    reservation = await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": "PRODUCTION_APPROVED",
            "mutation": mutation(),
            "snapshot": snap,
        }
    )
    assert reservation["reserved"], reservation
    assert reservation["change_lock"] == {
        "reason": "LOCK_ACQUIRED",
        "site": "gearuptofit.com",
        "seq": 1,
    }
    assert LOCK.format(1) in axiom.refs
    token = int(reservation["fencing_token"])
    receipt = await wordpress.wordpress_apply_reserved(
        mutation(), snap, "PRODUCTION_APPROVED", token
    )
    assert receipt["status"] == "APPLIED" and wp.title == NEW_TITLE
    assert await production.fetchval(
        "SELECT conditional_write FROM write_intents WHERE mutation_id='m1'"
    )
    validated = await wordpress.wordpress_validate_reserved(
        mutation(), receipt, snap, "PRODUCTION_APPROVED"
    )
    assert validated["status"] == "VALIDATED"
    assert await write_safety.mark_write_outcome("m1", "VALIDATED")
    released = await write_safety.release_write("m1", token)
    assert released["change_lock"] == {"released": True, "reason": "RELEASED"}
    assert RELEASE.format(1) in axiom.refs
    events = [c["body"].split(" | ")[1] for c in axiom.comments]
    assert events == ["lock", "release_shipped", "release"]


async def test_lock_held_by_another_agent_undoes_the_reservation(
    production: asyncpg.Pool, axiom: Any
) -> None:
    axiom.refs[LOCK.format(1)] = "a" * 40
    ledger_comment(
        axiom,
        {
            "event": "lock",
            "site": "gearuptofit.com",
            "seq": 1,
            "owner": "AXIOM-PLATFORMS",
            "task": "PLATFORMS-05",
            "scope": "worker",
            "ts": "2026-12-13T00:00:00Z",
        },
    )
    refused = await reserve()
    assert refused["reason"] == "CHANGE_LOCK_HELD"
    assert refused["change_lock"]["owner"] == "AXIOM-PLATFORMS"
    assert await state_of(production) == "RELEASED"
    assert await production.fetchval("SELECT count(*) FROM write_leases") == 0
    assert await production.fetchval("SELECT used_mutations FROM write_authorizations") == 0
    assert RELEASE.format(1) not in axiom.refs  # another agent's lock is never broken


async def test_ledger_down_or_missing_token_means_no_production_writes(
    production: asyncpg.Pool, axiom: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    axiom.down = True
    assert (await reserve())["reason"] == "LEDGER_UNAVAILABLE"
    axiom.down = False
    monkeypatch.delenv("AXIOM_CC_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "a-broader-token-that-must-not-be-used")
    get_settings.cache_clear()
    refused = await reserve("m2", target="https://gearuptofit.com/best-trail-shoes/")
    assert refused["reason"] == "LEDGER_UNAVAILABLE"
    assert axiom.refs == {}


async def test_weekly_site_budget_counts_other_agents(production: asyncpg.Pool, axiom: Any) -> None:
    from alexios_hermes_control_plane import axiom_cc

    for task in ("A-1", "A-2"):
        ledger_comment(
            axiom,
            {
                "event": "release_shipped",
                "site": "gearuptofit.com",
                "owner": "AXIOM-SEO",
                "task": task,
                "ts": axiom_cc.now_iso(),
            },
        )
    refused = await reserve()
    assert refused["reason"] == "AXIOM_WEEKLY_BUDGET_SPENT"
    assert refused["change_lock"]["other_agents_shipped_7d"] == 2
    assert axiom.refs == {}


async def test_lock_lost_before_the_write_is_refused_at_the_boundary(
    wp: FakeWordPress, production: asyncpg.Pool, axiom: Any
) -> None:
    snap = await wordpress.wordpress_read_target_v2(
        "gearuptofit.com", TARGET, "PRODUCTION_APPROVED"
    )
    reservation = await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": "PRODUCTION_APPROVED",
            "mutation": mutation(),
            "snapshot": snap,
        }
    )
    axiom.refs[RELEASE.format(1)] = "a" * 40  # released by hand while the workflow waited
    receipt = await wordpress.wordpress_apply_reserved(
        mutation(), snap, "PRODUCTION_APPROVED", int(reservation["fencing_token"])
    )
    assert receipt["status"] == "NOT_APPLIED" and receipt["detail"] == "CHANGE_LOCK_NOT_HELD"
    assert wp.posts == []


# ---------------------------------------------------------------- ownership contract


def _contract(monkeypatch: pytest.MonkeyPatch, text: str | None, why: str = "HTTP_404") -> None:
    async def load(settings: object) -> Ownership:
        if text is None:
            raise write_ownership.OwnershipUnknown(why)
        return parse_ownership(text)

    monkeypatch.setattr(write_ownership, "load_contract", load)


async def _reserved(snap: dict[str, Any]) -> int:
    reservation = await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": "PRODUCTION_APPROVED",
            "mutation": mutation(),
            "snapshot": snap,
        }
    )
    assert reservation["reserved"], reservation
    return int(reservation["fencing_token"])


@pytest.mark.parametrize(
    ("contract", "detail"),
    [
        (OWNERSHIP_YAML, "OWNED_BY:aeo:content"),  # the real shape: the AEO Engine owns content
        (None, "OWNERSHIP_UNKNOWN:HTTP_404"),  # unreadable or unknown version: fail closed
    ],
)
async def test_production_write_the_contract_does_not_give_hermes_is_refused(
    wp: FakeWordPress,
    production: asyncpg.Pool,
    axiom: Any,
    monkeypatch: pytest.MonkeyPatch,
    contract: str | None,
    detail: str,
) -> None:
    snap = await wordpress.wordpress_read_target_v2(
        "gearuptofit.com", TARGET, "PRODUCTION_APPROVED"
    )
    token = await _reserved(snap)
    _contract(monkeypatch, contract)
    receipt = await wordpress.wordpress_apply_reserved(
        mutation(), snap, "PRODUCTION_APPROVED", token
    )
    assert receipt["status"] == "NOT_APPLIED" and receipt["detail"] == detail
    assert wp.posts == [] and wp.title == "Best Running Shoes"
    assert await state_of(production) == "RESERVED"  # the write never began


async def test_ownership_enforced_false_lets_the_other_checks_decide(
    wp: FakeWordPress, production: asyncpg.Pool, axiom: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = await wordpress.wordpress_read_target_v2(
        "gearuptofit.com", TARGET, "PRODUCTION_APPROVED"
    )
    token = await _reserved(snap)
    _contract(monkeypatch, OWNERSHIP_YAML)
    monkeypatch.setenv("OWNERSHIP_ENFORCED", "false")
    get_settings.cache_clear()
    receipt = await wordpress.wordpress_apply_reserved(
        mutation(), snap, "PRODUCTION_APPROVED", token
    )
    assert receipt["status"] == "APPLIED" and wp.title == NEW_TITLE


async def test_staging_writes_are_not_held_to_the_live_contract(
    staging_wp: FakeWordPress, database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _contract(monkeypatch, OWNERSHIP_YAML)
    snap, token = await staged(staging_wp)
    receipt = await wordpress.wordpress_apply_reserved(mutation(), snap, "STAGING", token)
    assert receipt["status"] == "APPLIED" and staging_wp.title == NEW_TITLE


async def test_unresolved_write_keeps_the_lock_until_resolved(
    production: asyncpg.Pool, axiom: Any
) -> None:
    first = await reserve()
    assert await write_safety.begin_write("m1", first["fencing_token"]) is None
    await write_safety.set_intent_state("m1", "AMBIGUOUS", "response lost")
    released = await write_safety.release_write("m1", first["fencing_token"])
    assert released["change_lock"] == {"released": False, "reason": "KEPT_UNRESOLVED:AMBIGUOUS"}
    other = await reserve("m2", target="https://gearuptofit.com/best-trail-shoes/")
    assert other["reason"] == "HERMES_UNRESOLVED_WRITE_HOLDS_LOCK"
    # Resolved later (by reconciliation or an operator): the sweep gives the lock back.
    await write_safety.set_intent_state("m1", "NOT_APPLIED", "reconciled")
    swept = await write_safety.sweep_change_locks()
    assert swept == [{"mutation_id": "m1", "released": True, "reason": "RELEASED"}]
    retried = await reserve("m3", target="https://gearuptofit.com/best-trail-shoes/")
    assert retried["reserved"] and retried["change_lock"]["seq"] == 2


async def test_stale_own_lock_of_a_resolved_write_is_released_on_next_acquire(
    production: asyncpg.Pool, axiom: Any
) -> None:
    first = await reserve()
    await production.execute("DELETE FROM write_leases")  # the worker died; leases expired
    await write_safety.set_intent_state("m1", "RELEASED", "never written")
    second = await reserve("m2", target="https://gearuptofit.com/best-trail-shoes/")
    assert first["change_lock"]["seq"] == 1 and second["change_lock"]["seq"] == 2
    assert RELEASE.format(1) in axiom.refs


async def test_retried_reservation_resumes_the_same_lock(
    production: asyncpg.Pool, axiom: Any
) -> None:
    first = await reserve()
    again = await reserve()
    assert again["resumed"] and again["change_lock"]["reason"] == "LOCK_ALREADY_HELD"
    assert again["fencing_token"] == first["fencing_token"]
    assert sorted(axiom.refs) == [LOCK.format(1)]


# ---------------------------------------------------------------- final boundary re-validation


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("revoked_at=now()", "AUTHORIZATION_REVOKED"),
        ("expires_at=now() - interval '1 second'", "AUTHORIZATION_EXPIRED"),
    ],
)
async def test_authorization_revoked_or_expired_after_reservation_blocks_the_write(
    production: asyncpg.Pool, axiom: Any, change: str, reason: str
) -> None:
    reservation = await reserve()
    await production.execute(f"UPDATE write_authorizations SET {change}")
    assert await write_safety.begin_write("m1", reservation["fencing_token"]) == reason
    assert await state_of(production) == "NOT_APPLIED"


async def test_final_check_catches_a_kill_switch_after_begin(
    production: asyncpg.Pool, axiom: Any
) -> None:
    reservation = await reserve()
    token = reservation["fencing_token"]
    assert await write_safety.begin_write("m1", token) is None
    await production.execute(
        "INSERT INTO control_flags(scope, paused, reason, set_by) "
        "VALUES('global', true, 'incident', 'owner')"
    )
    assert await write_safety.final_check("m1", token, 0) == "KILL_SWITCH"
    assert await state_of(production) == "NOT_APPLIED"


async def test_lease_must_outlive_the_request(database: asyncpg.Pool) -> None:
    reservation = await reserve(mode="STAGING")
    await database.execute("UPDATE write_leases SET expires_at = now() + interval '10 seconds'")
    refusal = await write_safety.begin_write(
        "m1", reservation["fencing_token"], margin_seconds=35.0
    )
    assert refusal == "LEASE_EXPIRED"


async def test_site_lease_is_checked_as_well_as_the_url_lease(database: asyncpg.Pool) -> None:
    reservation = await reserve(mode="STAGING")
    await database.execute("DELETE FROM write_leases WHERE resource_key LIKE 'site:%'")
    assert await write_safety.begin_write("m1", reservation["fencing_token"]) == "LEASE_EXPIRED"


async def test_intent_identity_mismatch_is_refused(database: asyncpg.Pool) -> None:
    reservation = await reserve(mode="STAGING")
    refusal = await write_safety.begin_write(
        "m1", reservation["fencing_token"], intended_sha256="0" * 64
    )
    assert refusal == "INTENT_IDENTITY_MISMATCH"


# ---------------------------------------------------------------- compare-and-set writes


async def staged(wp: FakeWordPress) -> tuple[dict[str, Any], int]:
    snap = await wordpress.wordpress_read_target_v2("gearuptofit.com", TARGET, "STAGING")
    reservation = await write_safety.reserve_write(
        {"workflow_id": "wf", "mode": "STAGING", "mutation": mutation(), "snapshot": snap}
    )
    assert reservation["reserved"], reservation
    return snap, int(reservation["fencing_token"])


@pytest.fixture
def staging_wp(wp: FakeWordPress) -> FakeWordPress:
    wp.host = "staging.gearuptofit.com"
    return wp


async def test_edit_racing_the_write_is_refused_by_compare_and_set(
    staging_wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    snap, token = await staged(staging_wp)
    staging_wp.concurrent_edit = {"title": "Edited by a human a millisecond earlier"}
    receipt = await wordpress.wordpress_apply_reserved(mutation(), snap, "STAGING", token)
    assert receipt["status"] == "NOT_APPLIED" and "412" in receipt["detail"]
    assert staging_wp.title == "Edited by a human a millisecond earlier"
    assert staging_wp.posts == [] and await state_of(database) == "NOT_APPLIED"


async def test_site_without_the_conditional_plugin_is_never_written(
    staging_wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    staging_wp.conditional = False
    snap, token = await staged(staging_wp)
    receipt = await wordpress.wordpress_apply_reserved(mutation(), snap, "STAGING", token)
    assert receipt == {
        **receipt,
        "status": "NOT_APPLIED",
        "detail": "CONDITIONAL_WRITE_UNSUPPORTED",
    }
    assert staging_wp.posts == []
    assert (await write_safety.release_write("m1", token))["state"] == "RELEASED"


# ---------------------------------------------------------------- durable, verified rollback


async def test_rollback_uses_the_stored_snapshot_and_verifies_by_reading(
    staging_wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    original = staging_wp.title
    snap, token = await staged(staging_wp)
    receipt = await wordpress.wordpress_apply_reserved(mutation(), snap, "STAGING", token)
    assert receipt["status"] == "APPLIED"
    Path(receipt["backup_path"]).unlink()  # noqa: ASYNC240 - the volume is gone
    rolled = await wordpress.wordpress_rollback_reserved(mutation(), receipt, "STAGING")
    assert rolled["status"] == "ROLLED_BACK" and "independent read" in rolled["detail"]
    assert staging_wp.title == original and staging_wp.posts[-1] == {"title": original}
    assert await state_of(database) == "ROLLED_BACK"


async def test_rollback_that_does_not_stick_is_not_reported_as_done(
    staging_wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    snap, token = await staged(staging_wp)
    receipt = await wordpress.wordpress_apply_reserved(mutation(), snap, "STAGING", token)
    staging_wp.post_failure = ("ignore", None)
    with pytest.raises(RuntimeError, match="rollback not verified"):
        await wordpress.wordpress_rollback_reserved(mutation(), receipt, "STAGING")
    assert await state_of(database) == "APPLIED"


def legacy_receipt(tmp_path: Path, wp: FakeWordPress) -> dict[str, Any]:
    backup = {**snapshot(), "post_type": "posts", "title_raw": wp.title, "content_raw": wp.content}
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(backup), encoding="utf-8")
    return {
        "mutation_id": "legacy-1",
        "site_id": "gearuptofit.com",
        "post_id": 7,
        "target_url": TARGET,
        "status": "VALIDATION_FAILED",
        "before_sha256": "x",
        "after_sha256": "sha-of-the-whole-response",
        "backup_path": str(path),
    }


async def test_legacy_rollback_restores_only_the_changed_field_never_status(
    wp: FakeWordPress, database: asyncpg.Pool, tmp_path: Path
) -> None:
    receipt = legacy_receipt(tmp_path, wp)
    original = wp.title
    wp.edit(title=NEW_TITLE)
    rolled = await wordpress.wordpress_rollback_mutation(receipt)
    assert rolled["status"] == "ROLLED_BACK" and wp.title == original
    assert wp.posts == [{"title": original}]  # no content, no status


async def test_legacy_rollback_leaves_a_post_alone_when_both_fields_changed(
    wp: FakeWordPress, database: asyncpg.Pool, tmp_path: Path
) -> None:
    receipt = legacy_receipt(tmp_path, wp)
    wp.edit(title=NEW_TITLE, content="<p>rewritten by a human</p>")
    rolled = await wordpress.wordpress_rollback_mutation(receipt)
    assert rolled["status"] == "ROLLBACK_CONFLICT" and wp.posts == []
