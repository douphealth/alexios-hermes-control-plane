"""WordPress adapter v2 against an in-memory WordPress and a real PostgreSQL ledger.

Covers remote-success/local-timeout, requests that never arrived, 4xx/5xx, duplicate delivery,
worker crashes between begin and write, concurrent edits, content guards, conflict-safe
field-level rollback, read-only reconciliation, identity and environment isolation.
"""

from pathlib import Path
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from wp_fake import PRODUCTION_SITES, PUBLIC, STAGING_SITES, TARGET, FakeWordPress

from alexios_hermes_control_plane.activities import wordpress, write_safety
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import RunMode
from alexios_hermes_control_plane.services.page_signals import PageSignals

NEW_TITLE = "Best Running Shoes (2026): 9 Picks Compared"


@pytest.fixture
def wp(database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch) -> FakeWordPress:
    fake = FakeWordPress()
    monkeypatch.setenv("WORDPRESS_SITES_JSON", PRODUCTION_SITES)
    monkeypatch.setenv("WORDPRESS_STAGING_SITES_JSON", STAGING_SITES)
    get_settings.cache_clear()
    clients: dict[str, httpx.AsyncClient] = {}

    def client(site: dict[str, str], mode: RunMode = RunMode.PRODUCTION_APPROVED) -> Any:
        # Production and staging must never share credentials or hosts.
        expected = "staging-secret" if mode == RunMode.STAGING else "prod-secret"
        assert site["application_password"] == expected
        return clients.setdefault(mode.value, fake.client())

    monkeypatch.setattr(wordpress, "_client", client)
    return fake


def mutation(
    field: str = "TITLE", value: str = NEW_TITLE, mutation_id: str = "m1"
) -> dict[str, Any]:
    return {
        "mutation_id": mutation_id,
        "site_id": "gearuptofit.com",
        "target_url": TARGET,
        "post_id": 7,
        "mutation_type": field,
        "value": value,
        "reason": "CTR below the position benchmark",
        "evidence_ids": ["e1"],
    }


async def reserve_and_snapshot(
    payload: dict[str, Any], mode: str = "STAGING"
) -> tuple[dict[str, Any], int]:
    snapshot = await wordpress.wordpress_read_target_v2("gearuptofit.com", TARGET, mode)
    reservation = await write_safety.reserve_write(
        {"workflow_id": "wf", "mode": mode, "mutation": payload, "snapshot": snapshot}
    )
    assert reservation["reserved"], reservation
    return snapshot, int(reservation["fencing_token"])


async def intent_state(database: asyncpg.Pool, mutation_id: str = "m1") -> str:
    return str(
        await database.fetchval("SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id)
    )


async def test_staging_happy_path_writes_validates_and_releases(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    assert snapshot["mode"] == "STAGING" and snapshot["title_sha256"]
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == "APPLIED" and receipt["field"] == "title"
    assert wp.title == NEW_TITLE and wp.posts == [{"title": NEW_TITLE}]  # only the changed field
    assert Path(receipt["backup_path"]).is_file()  # noqa: ASYNC240 - test assertion
    validated = await wordpress.wordpress_validate_reserved(payload, receipt, snapshot, "STAGING")
    assert validated["status"] == "VALIDATED"
    assert await write_safety.mark_write_outcome("m1", "VALIDATED")
    released = await write_safety.release_write("m1", token)
    assert released["state"] == "VALIDATED" and released["leases_released"] == 2


async def test_concurrent_edit_after_snapshot_is_not_overwritten(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    wp.edit(title="Edited by a human in wp-admin")
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == "NOT_APPLIED" and "CONCURRENT_EDIT" in receipt["detail"]
    assert wp.title == "Edited by a human in wp-admin" and wp.posts == []
    assert await intent_state(database) == "NOT_APPLIED"


async def test_remote_success_with_lost_response_is_ambiguous_then_reconciled(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    wp.post_failure = ("apply_then_raise", httpx.ReadTimeout("response lost"))
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == "AMBIGUOUS" and wp.title == NEW_TITLE
    assert await intent_state(database) == "AMBIGUOUS"
    await write_safety.release_write("m1", token)
    # Nobody may write to this URL while the outcome is unknown.
    blocked = await write_safety.reserve_write(
        {
            "workflow_id": "wf2",
            "mode": "STAGING",
            "mutation": mutation(mutation_id="m2"),
            "snapshot": snapshot,
        }
    )
    assert blocked["reason"] == "BLOCKED_UNRESOLVED_WRITE"
    reconciled = await wordpress.wordpress_reconcile_intent("m1")
    assert reconciled["state"] == "APPLIED" and reconciled["receipt"]["backup_path"]
    assert len(wp.posts) == 1  # reconciliation never writes


async def test_server_error_that_did_not_apply_reconciles_to_not_applied(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    wp.post_failure = ("status", 502)
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == "AMBIGUOUS"
    reconciled = await wordpress.wordpress_reconcile_intent("m1")
    assert reconciled["state"] == "NOT_APPLIED" and wp.title == "Best Running Shoes"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (("raise", httpx.ConnectError("refused")), "NOT_APPLIED"),
        (("status", 403), "NOT_APPLIED"),
        (("status", 400), "NOT_APPLIED"),
        (("raise", httpx.ReadTimeout("slow")), "AMBIGUOUS"),
        (("raise", httpx.RemoteProtocolError("reset")), "AMBIGUOUS"),
        (("status", 500), "AMBIGUOUS"),
    ],
)
async def test_failure_classification(
    wp: FakeWordPress, database: asyncpg.Pool, failure: tuple[str, Any], expected: str
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    wp.post_failure = failure
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == expected
    assert await intent_state(database) == expected


async def test_duplicate_delivery_never_writes_twice(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    first = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    second = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert first["status"] == "APPLIED"
    assert second["status"] == "REFUSED" and second["detail"] == "NOT_RESERVED:APPLIED"
    assert len(wp.posts) == 1


async def test_worker_crash_between_begin_and_post_reconciles_by_reading(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    _, token = await reserve_and_snapshot(payload)
    assert await write_safety.begin_write("m1", token) is None  # then the worker dies
    reconciled = await wordpress.wordpress_reconcile_intent("m1")
    assert reconciled["state"] == "NOT_APPLIED" and wp.posts == []


async def test_reconcile_detects_a_third_party_value(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    wp.post_failure = ("raise", httpx.ReadTimeout("lost"))
    await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    wp.edit(title="Someone else's title")
    assert (await wordpress.wordpress_reconcile_intent("m1"))["state"] == "CONFLICT"


async def test_rollback_restores_only_the_changed_field(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    wp.edit(content="<p>Editor updated the body after our title change</p>")
    rolled = await wordpress.wordpress_rollback_reserved(payload, receipt, "STAGING")
    assert rolled["status"] == "ROLLED_BACK" and rolled["rolled_back"] is True
    assert wp.title == "Best Running Shoes"
    assert wp.content == "<p>Editor updated the body after our title change</p>"
    assert wp.posts[-1] == {"title": "Best Running Shoes"}
    again = await wordpress.wordpress_rollback_reserved(payload, receipt, "STAGING")
    assert again["status"] == "ROLLED_BACK"  # idempotent
    assert await intent_state(database) == "ROLLED_BACK"


async def test_rollback_never_clobbers_a_later_edit(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    wp.edit(title="A newer human edit")
    posts_before = len(wp.posts)
    rolled = await wordpress.wordpress_rollback_reserved(payload, receipt, "STAGING")
    assert rolled["status"] == "ROLLBACK_CONFLICT" and rolled["rolled_back"] is False
    assert wp.title == "A newer human edit" and len(wp.posts) == posts_before
    assert await intent_state(database) == "ROLLBACK_CONFLICT"


async def test_content_guard_refuses_destructive_edits_before_any_write(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation("CONTENT", "<p>Rewritten intro without the affiliate box</p>")
    snapshot, token = await reserve_and_snapshot(payload)
    receipt = await wordpress.wordpress_apply_reserved(payload, snapshot, "STAGING", token)
    assert receipt["status"] == "NOT_APPLIED" and "CONTENT_GUARD" in receipt["detail"]
    assert "SHORTCODES_REMOVED" in receipt["detail"] and wp.posts == []


async def test_production_is_refused_without_the_flag_and_never_touches_wordpress(
    wp: FakeWordPress, database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def signals(client: Any, url: str) -> PageSignals:
        return PageSignals(url=url, final_url=url, status=200, canonical=url, noindex=False)

    monkeypatch.setattr(wordpress, "fetch_signals", signals)
    wp.host = "gearuptofit.com"
    snapshot = await wordpress.wordpress_read_target_v2(
        "gearuptofit.com", TARGET, "PRODUCTION_APPROVED"
    )
    assert snapshot["public_signals"]["status"] == 200
    receipt = await wordpress.wordpress_apply_reserved(
        mutation(), snapshot, "PRODUCTION_APPROVED", 1
    )
    assert receipt["status"] == "NOT_APPLIED" and receipt["detail"] == "PRODUCTION_WRITES_DISABLED"
    with pytest.raises(PermissionError, match="reservation protocol"):
        await wordpress.wordpress_apply_mutation(mutation(), snapshot, "PRODUCTION_APPROVED")
    assert wp.posts == []


async def test_snapshot_from_one_environment_cannot_write_another(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    payload = mutation()
    snapshot, token = await reserve_and_snapshot(payload)
    receipt = await wordpress.wordpress_apply_reserved(
        payload, {**snapshot, "mode": "PRODUCTION_APPROVED"}, "STAGING", token
    )
    assert receipt["detail"] == "SNAPSHOT_FROM_OTHER_ENVIRONMENT" and wp.posts == []


async def test_slug_collision_with_another_url_is_an_identity_mismatch(
    wp: FakeWordPress, database: asyncpg.Pool
) -> None:
    wp.link = f"https://{wp.host}/2019/old/best-running-shoes/"
    with pytest.raises(ValueError, match="TARGET_IDENTITY_MISMATCH"):
        await wordpress.wordpress_read_target_v2("gearuptofit.com", TARGET, "STAGING")


def test_staging_registry_must_not_point_at_the_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    same_host = STAGING_SITES.replace("staging.gearuptofit.com", "www.gearuptofit.com")
    monkeypatch.setenv("WORDPRESS_STAGING_SITES_JSON", same_host)
    get_settings.cache_clear()
    try:
        with pytest.raises(wordpress.SiteConfigError, match="public host"):
            wordpress._credentials("gearuptofit.com", RunMode.STAGING)
    finally:
        get_settings.cache_clear()
    assert PUBLIC.startswith("https://")
