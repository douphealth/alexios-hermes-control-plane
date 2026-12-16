"""Reservation protocol against a real PostgreSQL: atomicity, races, fencing, refunds."""

import asyncio
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest

from alexios_hermes_control_plane.activities import write_safety
from alexios_hermes_control_plane.config import get_settings

pytestmark = pytest.mark.usefixtures("database")

TARGET = "https://gearuptofit.com/best-running-shoes/"


def mutation(mutation_id: str = "m1", target: str = TARGET, **extra: Any) -> dict[str, Any]:
    return {
        "mutation_id": mutation_id,
        "site_id": "gearuptofit.com",
        "target_url": target,
        "post_id": 7,
        "mutation_type": "TITLE",
        "value": "Best Running Shoes (2026): 9 Tested Picks",
        "reason": "CTR below position benchmark",
        "evidence_ids": ["e1"],
        **extra,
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
    mutation_id: str = "m1",
    *,
    mode: str = "STAGING",
    workflow_id: str = "wf-1",
    target: str = TARGET,
    **extra: Any,
) -> dict[str, Any]:
    return await write_safety.reserve_write(
        {
            "workflow_id": workflow_id,
            "mode": mode,
            "mutation": mutation(mutation_id, target, **extra),
            "snapshot": snapshot(target),
            "cooldown_days": 7,
        }
    )


async def state(pool: asyncpg.Pool, mutation_id: str = "m1") -> str | None:
    return await pool.fetchval("SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id)


async def test_reservation_creates_intent_leases_and_monotonic_tokens(
    database: asyncpg.Pool,
) -> None:
    first = await reserve("m1")
    assert (
        first["reserved"] is True
        and first["canonical_url"] == "gearuptofit.com/best-running-shoes/"
    )
    assert await state(database) == "RESERVED"
    leases = await database.fetch("SELECT resource_key, fencing_token FROM write_leases")
    assert {row["resource_key"] for row in leases} == {
        "url:gearuptofit.com:gearuptofit.com/best-running-shoes/",
        "site:gearuptofit.com",
    }
    await write_safety.release_write("m1", first["fencing_token"])
    second = await reserve("m2", target="https://gearuptofit.com/other/")
    assert second["fencing_token"] > first["fencing_token"]


async def test_concurrent_reservations_on_one_url_admit_exactly_one(database: asyncpg.Pool) -> None:
    results = await asyncio.gather(*(reserve(f"m{i}", workflow_id=f"wf-{i}") for i in range(8)))
    winners = [r for r in results if r["reserved"]]
    assert len(winners) == 1
    assert {r["reason"] for r in results if not r["reserved"]} == {"RESOURCE_LOCKED"}
    assert await database.fetchval("SELECT count(*) FROM write_intents") == 1


async def test_site_lease_serializes_writes_to_different_urls_of_one_site(
    database: asyncpg.Pool,
) -> None:
    held = await reserve("m1")
    other = await reserve("m2", target="https://gearuptofit.com/another-post/")
    assert held["reserved"] and other == {
        "reserved": False,
        "reason": "RESOURCE_LOCKED",
        "mutation_id": "m2",
        "resource": "site",
    }
    await write_safety.release_write("m1", held["fencing_token"])
    assert (await reserve("m2", target="https://gearuptofit.com/another-post/"))["reserved"]


async def test_retried_reserve_resumes_the_same_reservation(database: asyncpg.Pool) -> None:
    first = await reserve("m1")
    retry = await reserve("m1")
    assert retry["reserved"] and retry["fencing_token"] == first["fencing_token"]
    assert retry.get("resumed") is True
    other_workflow = await reserve("m1", workflow_id="wf-2")
    assert other_workflow["reserved"] is False


async def test_fencing_and_at_most_once_begin(database: asyncpg.Pool) -> None:
    reservation = await reserve("m1")
    token = reservation["fencing_token"]
    assert await write_safety.begin_write("m1", token + 1000) == "FENCED_STALE_TOKEN"
    assert await write_safety.begin_write("m1", token) is None
    assert await write_safety.begin_write("m1", token) == "NOT_RESERVED:WRITING"
    row = await database.fetchrow(
        "SELECT state, attempts FROM write_intents WHERE mutation_id='m1'"
    )
    assert (row["state"], row["attempts"]) == ("WRITING", 1)


async def test_expired_lease_is_fenced_and_taken_over(database: asyncpg.Pool) -> None:
    old = await reserve("m1", workflow_id="wf-old")
    await database.execute("UPDATE write_leases SET expires_at = now() - interval '1 second'")
    new = await reserve("m2", workflow_id="wf-new")
    assert new["reserved"] and new["fencing_token"] > old["fencing_token"]
    # The stale holder wakes up: its lease belongs to the new token, so it may not write.
    assert await write_safety.begin_write("m1", old["fencing_token"]) == "LEASE_EXPIRED"
    assert await state(database, "m1") == "NOT_APPLIED"
    assert await write_safety.begin_write("m2", new["fencing_token"]) is None


async def test_kill_switch_and_site_pause_block_reserve_and_begin(database: asyncpg.Pool) -> None:
    reservation = await reserve("m1")
    await database.execute(
        "INSERT INTO control_flags(scope, paused, reason, set_by) "
        "VALUES('global', true, 'incident', 'test')"
    )
    assert await write_safety.begin_write("m1", reservation["fencing_token"]) == "KILL_SWITCH"
    assert await state(database) == "NOT_APPLIED"
    refused = await reserve("m2", target="https://gearuptofit.com/b/")
    assert refused["reason"] == "KILL_SWITCH"
    await database.execute(
        "UPDATE control_flags SET scope='site:gearuptofit.com', reason='ACE owns edits'"
    )
    await database.execute("DELETE FROM write_leases")
    assert (await reserve("m3", target="https://www.gearuptofit.com/c/"))["reason"] == (
        "SITE_EDITS_PAUSED"
    )


async def test_env_paused_sites_are_enforced_dynamically(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORDPRESS_PAUSED_SITES", "gearuptofit.com")
    get_settings.cache_clear()
    assert (await reserve("m1"))["reason"] == "SITE_EDITS_PAUSED"


async def test_unresolved_write_blocks_the_url(database: asyncpg.Pool) -> None:
    reservation = await reserve("m1")
    await write_safety.begin_write("m1", reservation["fencing_token"])
    await write_safety.set_intent_state("m1", "AMBIGUOUS", "lost response")
    await write_safety.release_write("m1", reservation["fencing_token"])
    blocked = await reserve("m2")
    assert blocked["reason"] == "BLOCKED_UNRESOLVED_WRITE"
    assert blocked["prior_state"] == "AMBIGUOUS"


async def test_validated_write_starts_url_cooldown(database: asyncpg.Pool) -> None:
    reservation = await reserve("m1")
    await write_safety.begin_write("m1", reservation["fencing_token"])
    await write_safety.set_intent_state("m1", "APPLIED")
    assert await write_safety.mark_write_outcome("m1", "VALIDATED") is True
    await write_safety.release_write("m1", reservation["fencing_token"])
    assert (await reserve("m2", target="http://www.gearuptofit.com/best-running-shoes"))[
        "reason"
    ] == "URL_COOLDOWN_ACTIVE"


async def test_workflow_cannot_record_arbitrary_states(database: asyncpg.Pool) -> None:
    await reserve("m1")
    with pytest.raises(ValueError):
        await write_safety.mark_write_outcome("m1", "APPLIED")
    assert await write_safety.mark_write_outcome("m1", "VALIDATED") is False  # not from RESERVED


async def test_input_refusals(database: asyncpg.Pool) -> None:
    assert (await reserve("m1", mode="DRAFT"))["reason"] == "MODE_DOES_NOT_WRITE"
    assert (await reserve("m1", mode="READ_ONLY"))["reason"] == "MODE_DOES_NOT_WRITE"
    assert (await reserve("m1", evidence_ids=[]))["reason"] == "MUTATION_WITHOUT_EVIDENCE"
    mismatch = await write_safety.reserve_write(
        {
            "workflow_id": "wf",
            "mode": "STAGING",
            "mutation": mutation("m1"),
            "snapshot": snapshot("https://gearuptofit.com/a-different-post/"),
        }
    )
    assert mismatch["reason"] == "TARGET_IDENTITY_MISMATCH"
    assert await database.fetchval("SELECT count(*) FROM write_intents") == 0


async def test_production_needs_flag_and_consumes_then_refunds_authorization(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch, axiom: object
) -> None:
    assert (await reserve("m1", mode="PRODUCTION_APPROVED"))["reason"] == (
        "PRODUCTION_WRITES_DISABLED"
    )
    monkeypatch.setenv("ALLOW_PRODUCTION_WRITES", "true")
    get_settings.cache_clear()
    assert (await reserve("m1", mode="PRODUCTION_APPROVED"))["reason"] == (
        "NO_PRODUCTION_AUTHORIZATION"
    )
    await database.execute(
        """
        INSERT INTO write_authorizations(site_key, url_prefix, mutation_types, max_mutations,
            expires_at, created_by, reason)
        VALUES('gearuptofit.com', 'gearuptofit.com/best-', ARRAY['TITLE'], 1,
            now() + interval '1 day', 'owner', 'pilot')
        """
    )
    granted = await reserve("m1", mode="PRODUCTION_APPROVED")
    assert granted["reserved"] and granted["authorization_id"] == 1
    assert await database.fetchval("SELECT used_mutations FROM write_authorizations") == 1
    # Budget exhausted for a second URL under the prefix.
    await database.execute("DELETE FROM write_leases WHERE resource_key LIKE 'site:%'")
    exhausted = await reserve(
        "m2", mode="PRODUCTION_APPROVED", target="https://gearuptofit.com/best-trail-shoes/"
    )
    assert exhausted["reason"] == "NO_PRODUCTION_AUTHORIZATION"
    # Never written: releasing refunds the budget.
    released = await write_safety.release_write("m1", granted["fencing_token"])
    assert released["authorization_refunded"] is True and released["state"] == "RELEASED"
    assert await database.fetchval("SELECT used_mutations FROM write_authorizations") == 0
    # Outside the URL prefix or the mutation types: refused.
    outside = await reserve("m3", mode="PRODUCTION_APPROVED", target="https://gearuptofit.com/x/")
    assert outside["reason"] == "NO_PRODUCTION_AUTHORIZATION"


async def test_applied_write_keeps_its_authorization(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch, axiom: object
) -> None:
    monkeypatch.setenv("ALLOW_PRODUCTION_WRITES", "true")
    get_settings.cache_clear()
    await database.execute(
        "INSERT INTO write_authorizations(site_key, mutation_types, max_mutations, expires_at, "
        "created_by, reason) VALUES('gearuptofit.com', ARRAY['TITLE'], 2, "
        "now() + interval '1 hour', 'owner', 'pilot')"
    )
    granted = await reserve("m1", mode="PRODUCTION_APPROVED")
    await write_safety.begin_write("m1", granted["fencing_token"])
    await write_safety.set_intent_state("m1", "APPLIED")
    released = await write_safety.release_write("m1", granted["fencing_token"])
    assert released == {
        "mutation_id": "m1",
        "leases_released": 2,
        "authorization_refunded": False,
        "state": "APPLIED",
        # An applied but unvalidated write keeps the site locked for every agent.
        "change_lock": {"released": False, "reason": "KEPT_UNRESOLVED:APPLIED"},
    }
    assert await database.fetchval("SELECT used_mutations FROM write_authorizations") == 1


async def test_list_unresolved_returns_only_stale_writing_and_ambiguous(
    database: asyncpg.Pool,
) -> None:
    for index, target in enumerate(("a", "b", "c")):
        reservation = await reserve(f"m{index}", target=f"https://gearuptofit.com/{target}/")
        await write_safety.begin_write(f"m{index}", reservation["fencing_token"])
        await write_safety.release_write(f"m{index}", reservation["fencing_token"])
    await write_safety.set_intent_state("m1", "AMBIGUOUS")
    await write_safety.set_intent_state("m2", "APPLIED")
    assert await write_safety.list_unresolved_writes() == []  # fresh: an apply may be in flight
    await database.execute("UPDATE write_intents SET updated_at = now() - interval '1 hour'")
    stale = await write_safety.list_unresolved_writes()
    assert sorted(item["mutation_id"] for item in stale) == ["m0", "m1"]
