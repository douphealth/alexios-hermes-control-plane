"""Atomic write reservations, fencing tokens and durable pre-write intents.

Protocol for every WordPress write (workflows/autonomous.py):

1. `reserve_write` - one transaction: operator controls, unresolved writes on the URL, duplicate
   mutation, URL cooldown, production authorization (consumed), leases on the URL and the site
   (INSERT .. ON CONFLICT .. WHERE expired), a new fencing token and a RESERVED intent. Any refusal
   rolls the whole transaction back. Cross-engine claims are checked first (services/coordination).
2. `begin_write` (inside the apply activity) - RESERVED -> WRITING only for the holder of the
   current fencing token with an unexpired lease, after re-reading the operator controls. A
   retried or duplicated apply finds WRITING and refuses: a write is attempted at most once.
3. The apply activity records APPLIED, NOT_APPLIED (WordPress refused, or the post changed) or
   AMBIGUOUS (the request may have reached WordPress). AMBIGUOUS and WRITING are resolved only by
   reading WordPress (`wordpress_reconcile_intent`), never by writing again.
4. `release_write` - drops the leases held by the token; refunds an unused production authorization.

Production writes also hold the AXIOM site lock (services/change_control.py, protocol axiom-cc v1),
the cross-agent contract: taken after the Postgres reservation, re-verified at the final boundary,
given back only once the intent is resolved. `begin_write` and `final_check` re-validate, right
before the request: the fencing token, both leases (with a margin covering the request timeout),
the operator controls, the production flag, the authorization (revoked or expired = refused) and
the intent's before/intended hashes.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.schemas.common import RunMode
from alexios_hermes_control_plane.schemas.execution import (
    MutationType,
    WordPressMutation,
    WordPressSnapshot,
)
from alexios_hermes_control_plane.services import change_control, coordination
from alexios_hermes_control_plane.services.identity import (
    canonical_path,
    canonical_url,
    sha256_text,
    site_key,
)

logger = logging.getLogger(__name__)

WRITE_MODES = frozenset({RunMode.STAGING, RunMode.PRODUCTION_APPROVED})
UNRESOLVED_STATES = (
    "WRITING",
    "APPLIED",
    "VALIDATION_FAILED",
    "AMBIGUOUS",
    "CONFLICT",
    "ROLLBACK_CONFLICT",
    "ROLLBACK_FAILED",
)
REUSABLE_STATES = ("NOT_APPLIED", "RELEASED")
TERMINAL_OUTCOMES = frozenset(
    {
        "NOT_APPLIED",
        "VALIDATED",
        "ROLLED_BACK",
        "ROLLBACK_CONFLICT",
        "ROLLBACK_FAILED",
        "CONFLICT",
        "AMBIGUOUS",
        "VALIDATION_FAILED",
        "RELEASED",
    }
)
# Transitions a workflow may record after the apply activity (mark_write_outcome).
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "VALIDATED": frozenset({"APPLIED"}),
    "VALIDATION_FAILED": frozenset({"APPLIED"}),
    "ROLLED_BACK": frozenset({"APPLIED", "VALIDATION_FAILED", "VALIDATED"}),
    "ROLLBACK_CONFLICT": frozenset({"APPLIED", "VALIDATION_FAILED", "VALIDATED"}),
    "ROLLBACK_FAILED": frozenset({"APPLIED", "VALIDATION_FAILED", "VALIDATED"}),
}


class _Refusal(Exception):
    def __init__(self, reason: str, **detail: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def mutation_field(mutation: WordPressMutation) -> str:
    return "title" if mutation.mutation_type == MutationType.TITLE else "content"


def url_lease_key(site: str, canonical: str) -> str:
    return f"url:{site}:{canonical}"


def site_lease_key(site: str) -> str:
    return f"site:{site}"


async def paused_reason(connection: asyncpg.Connection, site: str) -> str | None:
    """Kill switch / site pause from the database, then WORDPRESS_PAUSED_SITES."""
    rows = await connection.fetch(
        "SELECT scope, reason FROM control_flags WHERE paused AND scope = ANY($1::text[])",
        ["global", f"site:{site}"],
    )
    for row in sorted(rows, key=lambda r: r["scope"] != "global"):
        prefix = "KILL_SWITCH" if row["scope"] == "global" else "SITE_EDITS_PAUSED"
        return f"{prefix}: {row['reason']}"
    if get_settings().site_paused(site, site):
        return "SITE_EDITS_PAUSED: WORDPRESS_PAUSED_SITES"
    return None


async def _legacy_cooldown(
    connection: asyncpg.Connection, site_id: str, canonical: str, cooldown_days: int
) -> str | None:
    rows = await connection.fetch(
        """
        SELECT mutation_id, target_url, applied_at FROM autonomous_mutations
        WHERE site_id=$1 AND status='VALIDATED' AND rolled_back=false
          AND applied_at > now() - ($2 * interval '1 day')
        ORDER BY applied_at DESC LIMIT 200
        """,
        site_id,
        cooldown_days,
    )
    for row in rows:
        try:
            if canonical_url(str(row["target_url"])) == canonical:
                return str(row["mutation_id"])
        except ValueError:
            continue
    return None


async def _reserve(
    connection: asyncpg.Connection,
    *,
    workflow_id: str,
    mode: RunMode,
    mutation: WordPressMutation,
    snapshot: WordPressSnapshot,
    site: str,
    canonical: str,
    cooldown_days: int,
    lease_seconds: int,
) -> dict[str, Any]:
    paused = await paused_reason(connection, site)
    if paused:
        raise _Refusal(paused.split(":", 1)[0], detail=paused)
    unresolved = await connection.fetchrow(
        """
        SELECT mutation_id, state FROM write_intents
        WHERE site_key=$1 AND canonical_url=$2 AND state = ANY($3::text[])
        LIMIT 1
        """,
        site,
        canonical,
        list(UNRESOLVED_STATES),
    )
    if unresolved is not None:
        raise _Refusal(
            "BLOCKED_UNRESOLVED_WRITE",
            prior_mutation_id=str(unresolved["mutation_id"]),
            prior_state=str(unresolved["state"]),
        )
    existing = await connection.fetchrow(
        "SELECT state, workflow_id, fencing_token, authorization_id FROM write_intents "
        "WHERE mutation_id=$1 FOR UPDATE",
        mutation.mutation_id,
    )
    if (
        existing is not None
        and existing["state"] == "RESERVED"
        and existing["workflow_id"] == workflow_id
        and await connection.fetchval(
            "SELECT 1 FROM write_leases WHERE resource_key=$1 AND fencing_token=$2 "
            "AND expires_at > now()",
            url_lease_key(site, canonical),
            existing["fencing_token"],
        )
    ):
        # A retried reserve_write of the same workflow: hand back the live reservation.
        return {
            "fencing_token": int(existing["fencing_token"]),
            "authorization_id": existing["authorization_id"],
            "resumed": True,
        }
    if existing is not None and existing["state"] not in REUSABLE_STATES:
        raise _Refusal("DUPLICATE_MUTATION", prior_state=str(existing["state"]))
    recent = await connection.fetchrow(
        """
        SELECT mutation_id, updated_at FROM write_intents
        WHERE site_key=$1 AND canonical_url=$2 AND state='VALIDATED' AND mode=$3
          AND updated_at > now() - ($4 * interval '1 day')
        ORDER BY updated_at DESC LIMIT 1
        """,
        site,
        canonical,
        mode.value,
        cooldown_days,
    )
    if recent is not None:
        raise _Refusal(
            "URL_COOLDOWN_ACTIVE",
            prior_mutation_id=str(recent["mutation_id"]),
            cooldown_days=cooldown_days,
        )
    if mode == RunMode.PRODUCTION_APPROVED:
        legacy = await _legacy_cooldown(connection, mutation.site_id, canonical, cooldown_days)
        if legacy:
            raise _Refusal("URL_COOLDOWN_ACTIVE", prior_mutation_id=legacy)

    authorization_id: int | None = None
    if mode == RunMode.PRODUCTION_APPROVED:
        authorization_id = await connection.fetchval(
            """
            UPDATE write_authorizations SET used_mutations = used_mutations + 1
            WHERE id = (
                SELECT id FROM write_authorizations
                WHERE site_key=$1 AND revoked_at IS NULL AND expires_at > now()
                  AND used_mutations < max_mutations
                  AND $2 = ANY(mutation_types)
                  AND (url_prefix IS NULL OR starts_with($3, url_prefix))
                ORDER BY expires_at ASC, id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            RETURNING id
            """,
            site,
            mutation.mutation_type.value,
            canonical,
        )
        if authorization_id is None:
            raise _Refusal("NO_PRODUCTION_AUTHORIZATION")

    token = int(await connection.fetchval("SELECT nextval('write_fencing_seq')"))
    for key in (url_lease_key(site, canonical), site_lease_key(site)):
        acquired = await connection.fetchval(
            """
            INSERT INTO write_leases(resource_key, holder, fencing_token, expires_at)
            VALUES($1, $2, $3, now() + make_interval(secs => $4))
            ON CONFLICT (resource_key) DO UPDATE SET
                holder=EXCLUDED.holder,
                fencing_token=EXCLUDED.fencing_token,
                acquired_at=now(),
                expires_at=EXCLUDED.expires_at
            WHERE write_leases.expires_at < now()
            RETURNING fencing_token
            """,
            key,
            f"{workflow_id}:{mutation.mutation_id}",
            token,
            float(lease_seconds),
        )
        if acquired is None:
            raise _Refusal("RESOURCE_LOCKED", resource=key.split(":", 1)[0])

    field = mutation_field(mutation)
    before = snapshot.title_raw if field == "title" else snapshot.content_raw
    await connection.execute(
        """
        INSERT INTO write_intents(
            mutation_id, workflow_id, mode, site_id, site_key, canonical_url, target_url,
            post_id, post_type, field, before_sha256, intended_sha256, fencing_token,
            authorization_id, state
        ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,'RESERVED')
        ON CONFLICT (mutation_id) DO UPDATE SET
            workflow_id=EXCLUDED.workflow_id, mode=EXCLUDED.mode,
            before_sha256=EXCLUDED.before_sha256, intended_sha256=EXCLUDED.intended_sha256,
            fencing_token=EXCLUDED.fencing_token, authorization_id=EXCLUDED.authorization_id,
            state='RESERVED', detail=NULL, updated_at=now()
        """,
        mutation.mutation_id,
        workflow_id,
        mode.value,
        mutation.site_id,
        site,
        canonical,
        mutation.target_url,
        mutation.post_id,
        snapshot.post_type,
        field,
        sha256_text(before),
        sha256_text(mutation.value),
        token,
        authorization_id,
    )
    return {"fencing_token": token, "authorization_id": authorization_id}


@activity.defn
async def reserve_write(request: dict[str, Any]) -> dict[str, Any]:
    """Reserve one mutation for writing, or say why not. Never raises for a refusal."""
    settings = get_settings()
    mode = RunMode(str(request["mode"]))
    mutation = WordPressMutation.model_validate(request["mutation"])
    snapshot = WordPressSnapshot.model_validate(request["snapshot"])
    workflow_id = str(request["workflow_id"])
    cooldown_days = int(request.get("cooldown_days") or settings.url_cooldown_days)

    def refused(reason: str, **detail: Any) -> dict[str, Any]:
        return {"reserved": False, "reason": reason, "mutation_id": mutation.mutation_id, **detail}

    if mode not in WRITE_MODES:
        return refused("MODE_DOES_NOT_WRITE", mode=mode.value)
    if mode == RunMode.PRODUCTION_APPROVED and not settings.allow_production_writes:
        return refused("PRODUCTION_WRITES_DISABLED")
    if mutation.site_id != snapshot.site_id or mutation.post_id != snapshot.post_id:
        return refused("SNAPSHOT_MISMATCH")
    if not mutation.evidence_ids:
        return refused("MUTATION_WITHOUT_EVIDENCE")
    try:
        canonical = canonical_url(mutation.target_url)
        if canonical_path(snapshot.url) != canonical_path(mutation.target_url):
            return refused("TARGET_IDENTITY_MISMATCH")
    except ValueError as exc:
        return refused("INVALID_TARGET_URL", detail=str(exc))
    site = site_key(mutation.target_url)

    coordination_detail: dict[str, Any] = {}
    if mode == RunMode.PRODUCTION_APPROVED:
        decision = await coordination.check(
            settings, mutation.target_url, mutation.mutation_type.value, post_id=mutation.post_id
        )
        coordination_detail = coordination.describe(decision)
        if decision.blocked:
            return refused(
                decision.reason.split(":", 1)[0].split(" ", 1)[0],
                detail=decision.reason,
                coordination=coordination_detail,
            )

    connection_pool = await pool()
    async with connection_pool.acquire() as connection:
        try:
            async with connection.transaction():
                reserved = await _reserve(
                    connection,
                    workflow_id=workflow_id,
                    mode=mode,
                    mutation=mutation,
                    snapshot=snapshot,
                    site=site,
                    canonical=canonical,
                    cooldown_days=cooldown_days,
                    lease_seconds=settings.write_lease_seconds,
                )
        except _Refusal as refusal:
            return refused(refusal.reason, **refusal.detail)

    change_lock: dict[str, Any] = {}
    if mode == RunMode.PRODUCTION_APPROVED:
        lock = await _take_change_lock(settings, site, mutation, canonical)
        change_lock = {"reason": lock.reason, "site": lock.site, "seq": lock.seq}
        if not lock.allowed:
            async with connection_pool.acquire() as connection, connection.transaction():
                await _release_reservation(
                    connection, mutation.mutation_id, reserved["fencing_token"]
                )
            return refused(lock.reason, change_lock={**change_lock, **lock.detail})
        await connection_pool.execute(
            "UPDATE write_intents SET change_lock_site=$2, change_lock_seq=$3, "
            "change_lock_released_at=NULL, updated_at=now() WHERE mutation_id=$1",
            mutation.mutation_id,
            lock.site,
            lock.seq,
        )
    return {
        "reserved": True,
        "reason": "RESERVED",
        "mutation_id": mutation.mutation_id,
        "site_key": site,
        "canonical_url": canonical,
        "lease_seconds": settings.write_lease_seconds,
        "coordination": coordination_detail,
        "change_lock": change_lock,
        **reserved,
    }


async def own_edits_7d(site: str, exclude_mutation_id: str) -> int:
    """Production writes Hermes attempted on `site` in the last 7 days (AXIOM budget)."""
    connection_pool = await pool()
    count = await connection_pool.fetchval(
        """
        SELECT count(*) FROM write_intents
        WHERE site_key=$1 AND mode='PRODUCTION_APPROVED' AND mutation_id <> $2
          AND created_at > now() - interval '7 days'
          AND state NOT IN ('RESERVED', 'NOT_APPLIED', 'RELEASED')
        """,
        site,
        exclude_mutation_id,
    )
    return int(count or 0)


async def intent_state(mutation_id: str) -> str | None:
    connection_pool = await pool()
    value = await connection_pool.fetchval(
        "SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id
    )
    return str(value) if value is not None else None


async def _take_change_lock(
    settings: Any, site: str, mutation: WordPressMutation, canonical: str
) -> change_control.LockDecision:
    try:
        lock_site = change_control.site_name(site)
    except ValueError:
        return change_control.LockDecision(False, "INVALID_SITE_FOR_CHANGE_LOCK", site)
    return await change_control.acquire(
        settings,
        lock_site,
        mutation.mutation_id,
        f"{mutation.mutation_type.value} {canonical}",
        own_edits_7d=await own_edits_7d(site, mutation.mutation_id),
        intent_state=intent_state,
    )


async def _boundary_problem(
    connection: asyncpg.Connection,
    intent: asyncpg.Record,
    fencing_token: int,
    margin_seconds: float,
) -> str | None:
    """Everything a write needs at the instant it is sent; None when all of it still holds."""
    if int(intent["fencing_token"]) != fencing_token:
        return "FENCED_STALE_TOKEN"
    for key in (
        url_lease_key(intent["site_key"], intent["canonical_url"]),
        site_lease_key(intent["site_key"]),
    ):
        lease_ok = await connection.fetchval(
            "SELECT 1 FROM write_leases WHERE resource_key=$1 AND fencing_token=$2 "
            "AND expires_at > now() + make_interval(secs => $3)",
            key,
            fencing_token,
            float(margin_seconds),
        )
        if not lease_ok:
            return "LEASE_EXPIRED"
    paused = await paused_reason(connection, intent["site_key"])
    if paused:
        return paused
    if intent["mode"] == RunMode.PRODUCTION_APPROVED.value:
        if not get_settings().allow_production_writes:
            return "PRODUCTION_WRITES_DISABLED"
        if intent["authorization_id"] is None:
            return "NO_PRODUCTION_AUTHORIZATION"
        authorization = await connection.fetchrow(
            "SELECT revoked_at, expires_at > now() AS live FROM write_authorizations WHERE id=$1",
            intent["authorization_id"],
        )
        if authorization is None or authorization["revoked_at"] is not None:
            return "AUTHORIZATION_REVOKED"
        if not authorization["live"]:
            return "AUTHORIZATION_EXPIRED"
    return None


def boundary_margin_seconds() -> float:
    """Leases must outlive the request that is about to be sent."""
    return float(get_settings().wordpress_request_timeout_seconds) + 5.0


async def begin_write(
    mutation_id: str,
    fencing_token: int,
    *,
    intended_sha256: str | None = None,
    before_sha256: str | None = None,
    margin_seconds: float = 0.0,
) -> str | None:
    """RESERVED -> WRITING for the current token holder. Returns a refusal reason, or None."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        intent = await connection.fetchrow(
            "SELECT * FROM write_intents WHERE mutation_id=$1 FOR UPDATE", mutation_id
        )
        if intent is None:
            return "NO_INTENT"
        if int(intent["fencing_token"]) != fencing_token:
            return "FENCED_STALE_TOKEN"
        if intent["state"] != "RESERVED":
            return f"NOT_RESERVED:{intent['state']}"
        if (intended_sha256 is not None and intent["intended_sha256"] != intended_sha256) or (
            before_sha256 is not None and intent["before_sha256"] != before_sha256
        ):
            await _set_state(connection, mutation_id, "NOT_APPLIED", "INTENT_IDENTITY_MISMATCH")
            return "INTENT_IDENTITY_MISMATCH"
        problem = await _boundary_problem(connection, intent, fencing_token, margin_seconds)
        if problem:
            await _set_state(connection, mutation_id, "NOT_APPLIED", problem)
            return problem.split(":", 1)[0]
        await connection.execute(
            "UPDATE write_intents SET state='WRITING', attempts=attempts+1, updated_at=now() "
            "WHERE mutation_id=$1",
            mutation_id,
        )
    return None


async def final_check(mutation_id: str, fencing_token: int, margin_seconds: float) -> str | None:
    """The last re-validation before the request leaves: WRITING, same token, leases, controls,
    authorization. A refusal moves WRITING -> NOT_APPLIED (nothing was sent)."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        intent = await connection.fetchrow(
            "SELECT * FROM write_intents WHERE mutation_id=$1 FOR UPDATE", mutation_id
        )
        if intent is None:
            return "NO_INTENT"
        if intent["state"] != "WRITING":
            return f"NOT_WRITING:{intent['state']}"
        problem = await _boundary_problem(connection, intent, fencing_token, margin_seconds)
        if problem:
            await _set_state(connection, mutation_id, "NOT_APPLIED", problem)
            return problem.split(":", 1)[0]
    return None


async def record_backup(mutation_id: str, backup_path: str | None, snapshot_json: str) -> bool:
    """Store the pre-write snapshot with the WRITING intent (durable rollback source)."""
    connection_pool = await pool()
    status = await connection_pool.execute(
        "UPDATE write_intents SET backup_json=$2::jsonb, backup_path=COALESCE($3, backup_path), "
        "updated_at=now() WHERE mutation_id=$1 AND state='WRITING'",
        mutation_id,
        snapshot_json,
        backup_path,
    )
    return str(status).endswith(" 1")


async def record_conditional(mutation_id: str, confirmed: bool) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "UPDATE write_intents SET conditional_write=$2 WHERE mutation_id=$1",
        mutation_id,
        confirmed,
    )


async def backup_snapshot_json(mutation_id: str) -> str | None:
    connection_pool = await pool()
    value = await connection_pool.fetchval(
        "SELECT backup_json::text FROM write_intents WHERE mutation_id=$1", mutation_id
    )
    return str(value) if value is not None else None


async def _set_state(
    connection: asyncpg.Connection,
    mutation_id: str,
    state: str,
    detail: str | None,
    backup_path: str | None = None,
) -> None:
    await connection.execute(
        """
        UPDATE write_intents SET state=$2, detail=COALESCE($3, detail),
            backup_path=COALESCE($4, backup_path), updated_at=now()
        WHERE mutation_id=$1
        """,
        mutation_id,
        state,
        detail[:2000] if detail else None,
        backup_path,
    )


async def set_intent_state(
    mutation_id: str,
    state: str,
    detail: str | None = None,
    *,
    from_states: tuple[str, ...] | None = None,
    backup_path: str | None = None,
) -> bool:
    """Move an intent to `state` (only from `from_states`, when given). True when it moved."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        current = await connection.fetchval(
            "SELECT state FROM write_intents WHERE mutation_id=$1 FOR UPDATE", mutation_id
        )
        if current is None or (from_states is not None and current not in from_states):
            return False
        await _set_state(connection, mutation_id, state, detail, backup_path)
    return True


async def get_intent(mutation_id: str) -> dict[str, Any] | None:
    connection_pool = await pool()
    row = await connection_pool.fetchrow(
        "SELECT * FROM write_intents WHERE mutation_id=$1", mutation_id
    )
    return dict(row) if row is not None else None


@activity.defn
async def mark_write_outcome(mutation_id: str, state: str, detail: str | None = None) -> bool:
    """Record a post-apply outcome (validation, rollback) along an allowed transition only."""
    allowed_from = _ALLOWED_TRANSITIONS.get(state)
    if allowed_from is None:
        raise ValueError(f"state {state} cannot be recorded by a workflow")
    return await set_intent_state(mutation_id, state, detail, from_states=tuple(allowed_from))


async def _release_reservation(
    connection: asyncpg.Connection, mutation_id: str, fencing_token: int
) -> tuple[int, bool]:
    """Drop the token's leases; RESERVED -> RELEASED; refund an unused authorization."""
    released = await connection.execute(
        "DELETE FROM write_leases WHERE fencing_token=$1", fencing_token
    )
    await connection.execute(
        "UPDATE write_intents SET state='RELEASED', updated_at=now() "
        "WHERE mutation_id=$1 AND fencing_token=$2 AND state='RESERVED'",
        mutation_id,
        fencing_token,
    )
    intent = await connection.fetchrow(
        "SELECT state, authorization_id FROM write_intents "
        "WHERE mutation_id=$1 AND fencing_token=$2 FOR UPDATE",
        mutation_id,
        fencing_token,
    )
    refunded = False
    if (
        intent is not None
        and intent["state"] in REUSABLE_STATES
        and intent["authorization_id"] is not None
    ):
        await connection.execute(
            "UPDATE write_authorizations SET used_mutations = used_mutations - 1 "
            "WHERE id=$1 AND used_mutations > 0",
            intent["authorization_id"],
        )
        await connection.execute(
            "UPDATE write_intents SET authorization_id=NULL, "
            "detail=concat_ws('; ', detail, 'authorization refunded') WHERE mutation_id=$1",
            mutation_id,
        )
        refunded = True
    return int(str(released).rsplit(" ", 1)[-1] or 0), refunded


async def release_change_lock(mutation_id: str) -> dict[str, Any] | None:
    """Give the AXIOM lock back once the intent is resolved; an unresolved write keeps it."""
    connection_pool = await pool()
    intent = await connection_pool.fetchrow(
        "SELECT state, detail, change_lock_site, change_lock_seq, change_lock_released_at "
        "FROM write_intents WHERE mutation_id=$1",
        mutation_id,
    )
    if intent is None or intent["change_lock_seq"] is None:
        return None
    if intent["change_lock_released_at"] is not None:
        return {"released": True, "reason": "ALREADY_RELEASED"}
    if intent["state"] not in change_control.RELEASABLE_STATES:
        logger.warning(
            "AXIOM lock kept for %s: intent %s is unresolved", mutation_id, intent["state"]
        )
        return {"released": False, "reason": f"KEPT_UNRESOLVED:{intent['state']}"}
    result = await change_control.release(
        get_settings(),
        str(intent["change_lock_site"]),
        mutation_id,
        str(intent["state"]),
        str(intent["detail"] or intent["state"]),
    )
    if result.get("released"):
        await connection_pool.execute(
            "UPDATE write_intents SET change_lock_released_at=now() WHERE mutation_id=$1",
            mutation_id,
        )
    return result


@activity.defn
async def release_write(mutation_id: str, fencing_token: int) -> dict[str, Any]:
    """Drop the token's leases; RESERVED -> RELEASED; refund an unused authorization; give the
    AXIOM lock back when the intent is resolved. Idempotent."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        released, refunded = await _release_reservation(connection, mutation_id, fencing_token)
        state = await connection.fetchval(
            "SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id
        )
    change_lock = await release_change_lock(mutation_id)
    return {
        "mutation_id": mutation_id,
        "leases_released": released,
        "authorization_refunded": refunded,
        "state": state,
        "change_lock": change_lock,
    }


async def sweep_change_locks(limit: int = 3, budget_seconds: float = 15.0) -> list[dict[str, Any]]:
    """Release AXIOM locks of intents that resolved after their workflow gave up (best effort)."""
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        """
        SELECT mutation_id FROM write_intents
        WHERE change_lock_seq IS NOT NULL AND change_lock_released_at IS NULL
          AND state = ANY($1::text[])
        ORDER BY updated_at ASC LIMIT $2
        """,
        list(change_control.RELEASABLE_STATES),
        limit,
    )
    results: list[dict[str, Any]] = []

    async def sweep() -> None:
        for row in rows:
            outcome = await release_change_lock(str(row["mutation_id"]))
            results.append({"mutation_id": str(row["mutation_id"]), **(outcome or {})})

    try:
        await asyncio.wait_for(sweep(), timeout=budget_seconds)
    except TimeoutError:
        logger.warning("AXIOM lock sweep stopped after %.0fs", budget_seconds)
    return results


@activity.defn
async def list_unresolved_writes(limit: int = 20) -> list[dict[str, Any]]:
    """Intents left in WRITING or AMBIGUOUS after their lease window: reconcile them by reading.
    Also gives back AXIOM locks of writes that have since been resolved (bounded, best effort)."""
    settings = get_settings()
    if settings.axiom_cc_token is not None:
        await sweep_change_locks()
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        """
        SELECT mutation_id, state, site_id, canonical_url, updated_at FROM write_intents
        WHERE state IN ('WRITING', 'AMBIGUOUS')
          AND updated_at < now() - make_interval(secs => $1)
        ORDER BY updated_at ASC LIMIT $2
        """,
        float(min(settings.write_lease_seconds, 600)),
        limit,
    )
    return [{**dict(row), "updated_at": row["updated_at"].isoformat()} for row in rows]


def lease_timeout(lease_seconds: int) -> timedelta:
    """Activity timeouts inside a reservation stay well within the lease."""
    return timedelta(seconds=max(30, lease_seconds // 4))
