"""Staging-only mutation and rollback acceptance: the real write path (reservation, final-boundary
checks, conditional write, validation, field-level rollback) against a real WordPress running the
hermes-cw mu-plugin and a real (disposable) PostgreSQL.

    scripts/staging_wp_up.sh <state_dir>
    AHCP_TEST_DATABASE_URL=<test dsn> python scripts/staging_acceptance.py <state_dir>

Never points at a production site: the WordPress base URL must be localhost, and the database name
must contain "test". Prints one PASS/FAIL line per check and exits non-zero on any failure.
"""

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

PUBLIC = "https://gearuptofit.com"


def _fail(message: str) -> None:
    raise SystemExit(f"refusing to run: {message}")


def configure(state_dir: Path) -> dict[str, Any]:
    creds = json.loads((state_dir / "credentials.json").read_text(encoding="utf-8"))
    base = urlsplit(creds["base_url"])
    if base.hostname not in ("127.0.0.1", "localhost"):
        _fail("staging WordPress must be local")
    dsn = os.environ.get("AHCP_TEST_DATABASE_URL", "")
    if "test" not in urlsplit(dsn).path:
        _fail("AHCP_TEST_DATABASE_URL must name a disposable *test* database")
    local = f"http://localhost:{base.port}"
    os.environ.update(
        {
            "DATABASE_URL": dsn,
            "COORDINATION_ENABLED": "false",
            "ALLOW_PRODUCTION_WRITES": "false",
            "WORDPRESS_BACKUP_DIR": str(state_dir / "backups"),
            "WORDPRESS_STAGING_SITES_JSON": json.dumps(
                [
                    {
                        "site_id": "gearuptofit.com",
                        "base_url": local,
                        "public_url": PUBLIC,
                        "username": creds["username"],
                        "application_password": creds["application_password"],
                    }
                ]
            ),
        }
    )
    return {**creds, "local": local}


async def main(state_dir: Path) -> int:
    creds = configure(state_dir)
    from alexios_hermes_control_plane import db
    from alexios_hermes_control_plane.activities import wordpress, write_safety

    await db.migrate(os.environ["DATABASE_URL"], db.migrations_dir())
    pool = await db.pool()
    await pool.execute("TRUNCATE write_intents, write_leases, control_flags RESTART IDENTITY")
    auth = (creds["username"], creds["application_password"])
    results: list[tuple[bool, str]] = []

    def check(ok: bool, label: str) -> None:
        results.append((ok, label))
        print(f"{'PASS' if ok else 'FAIL'} {label}", flush=True)  # noqa: T201

    async with httpx.AsyncClient(base_url=creds["local"], auth=auth, timeout=30) as wp:

        async def raw(kind: str, item_id: int) -> dict[str, Any]:
            response = await wp.get(f"/wp-json/wp/v2/{kind}/{item_id}", params={"context": "edit"})
            response.raise_for_status()
            return dict(response.json())

        async def target(kind: str, item_id: int) -> str:
            path = urlsplit((await raw(kind, item_id))["link"]).path
            return f"{PUBLIC}{path}"

        def mutation(kind: str, item_id: int, url: str, field: str, value: str) -> dict[str, Any]:
            return {
                "mutation_id": f"acc-{uuid.uuid4().hex[:10]}",
                "site_id": "gearuptofit.com",
                "target_url": url,
                "post_id": item_id,
                "mutation_type": field,
                "value": value,
                "reason": "staging acceptance",
                "evidence_ids": ["acceptance"],
            }

        async def reserve(payload: dict[str, Any], url: str) -> tuple[dict[str, Any], int]:
            snap = await wordpress.wordpress_read_target_v2("gearuptofit.com", url, "STAGING")
            reservation = await write_safety.reserve_write(
                {
                    "workflow_id": "acceptance",
                    "mode": "STAGING",
                    "mutation": payload,
                    "snapshot": snap,
                }
            )
            if not reservation.get("reserved"):
                raise RuntimeError(f"not reserved: {reservation}")
            return snap, int(reservation["fencing_token"])

        # 1. Title write: reserve -> conditional apply -> validate -> release.
        post_url = await target("posts", creds["post_id"])
        before = await raw("posts", creds["post_id"])
        title = f"{before['title']['raw']} (2026 update)"
        payload = mutation("posts", creds["post_id"], post_url, "TITLE", title)
        snap, token = await reserve(payload, post_url)
        receipt = await wordpress.wordpress_apply_reserved(payload, snap, "STAGING", token)
        intent = await write_safety.get_intent(payload["mutation_id"])
        check(
            receipt["status"] == "APPLIED" and bool(intent and intent["conditional_write"]),
            "title write applied and the plugin confirmed the precondition (X-Hermes-CW)",
        )
        after = await raw("posts", creds["post_id"])
        check(
            after["title"]["raw"] == title and after["content"]["raw"] == before["content"]["raw"],
            "only the title changed; content untouched",
        )
        validated = await wordpress.wordpress_validate_reserved(payload, receipt, snap, "STAGING")
        await write_safety.mark_write_outcome(payload["mutation_id"], "VALIDATED")
        released = await write_safety.release_write(payload["mutation_id"], token)
        check(
            validated["status"] == "VALIDATED" and released["state"] == "VALIDATED",
            "validated by an authenticated read; leases released",
        )

        # 2. Content write on the page, then a verified field-level rollback.
        page_url = await target("pages", creds["page_id"])
        page_before = await raw("pages", creds["page_id"])
        content = page_before["content"]["raw"] + "\n<p>Updated for 2026: sizing notes added.</p>"
        payload = mutation("pages", creds["page_id"], page_url, "CONTENT", content)
        snap, token = await reserve(payload, page_url)
        receipt = await wordpress.wordpress_apply_reserved(payload, snap, "STAGING", token)
        check(receipt["status"] == "APPLIED", "content write applied (guards passed)")
        await write_safety.mark_write_outcome(payload["mutation_id"], "VALIDATION_FAILED", "drill")
        rolled = await wordpress.wordpress_rollback_reserved(payload, receipt, "STAGING")
        page_after = await raw("pages", creds["page_id"])
        check(
            rolled["status"] == "ROLLED_BACK"
            and page_after["content"]["raw"] == page_before["content"]["raw"]
            and page_after["title"]["raw"] == page_before["title"]["raw"],
            "rollback restored the exact previous content, verified by an independent read",
        )
        await write_safety.release_write(payload["mutation_id"], token)

        # 3. A human edit lands after the pre-write read: the plugin refuses with 412.
        post_url = await target("posts", creds["post_id"])
        await pool.execute("DELETE FROM write_intents")  # clear the cooldown from step 1
        payload = mutation("posts", creds["post_id"], post_url, "TITLE", "Hermes title")
        snap, token = await reserve(payload, post_url)
        original_final_check = write_safety.final_check

        async def human_edit_then_check(*args: Any) -> str | None:
            response = await wp.post(
                f"/wp-json/wp/v2/posts/{creds['post_id']}", json={"title": "Edited in wp-admin"}
            )
            response.raise_for_status()
            return await original_final_check(*args)

        write_safety.final_check = human_edit_then_check  # type: ignore[assignment]
        try:
            receipt = await wordpress.wordpress_apply_reserved(payload, snap, "STAGING", token)
        finally:
            write_safety.final_check = original_final_check  # type: ignore[assignment]
        raced = await raw("posts", creds["post_id"])
        check(
            receipt["status"] == "NOT_APPLIED"
            and "412" in str(receipt["detail"])
            and raced["title"]["raw"] == "Edited in wp-admin",
            "edit racing the write: WordPress returned 412 and the human edit survived",
        )
        await write_safety.release_write(payload["mutation_id"], token)

        # 4. Rollback never clobbers a later edit.
        await pool.execute("DELETE FROM write_intents")
        payload = mutation("posts", creds["post_id"], post_url, "TITLE", "Hermes title 2")
        snap, token = await reserve(payload, post_url)
        receipt = await wordpress.wordpress_apply_reserved(payload, snap, "STAGING", token)
        await write_safety.mark_write_outcome(payload["mutation_id"], "VALIDATION_FAILED", "drill")
        await wp.post(
            f"/wp-json/wp/v2/posts/{creds['post_id']}", json={"title": "Later human edit"}
        )
        rolled = await wordpress.wordpress_rollback_reserved(payload, receipt, "STAGING")
        check(
            rolled["status"] == "ROLLBACK_CONFLICT"
            and (await raw("posts", creds["post_id"]))["title"]["raw"] == "Later human edit",
            "rollback after a later edit: ROLLBACK_CONFLICT, the later edit kept",
        )
        await write_safety.release_write(payload["mutation_id"], token)

    await db.close_pools()
    failed = [label for ok, label in results if not ok]
    print(f"{'ALL PASSED' if not failed else f'{len(failed)} FAILED'} ({len(results)} checks)")  # noqa: T201
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(Path(sys.argv[1]))))
