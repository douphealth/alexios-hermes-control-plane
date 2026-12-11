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
"""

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
from alexios_hermes_control_plane.services import coordination
from alexios_hermes_control_plane.services.identity import (
    canonical_path,
    canonical_url,
    sha256_text,
    site_key,
)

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
            settings, mutation.target_url, mutation.mutation_type.value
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
    return {
        "reserved": True,
        "reason": "RESERVED",
        "mutation_id": mutation.mutation_id,
        "site_key": site,
        "canonical_url": canonical,
        "lease_seconds": settings.write_lease_seconds,
        "coordination": coordination_detail,
        **reserved,
    }


async def begin_write(mutation_id: str, fencing_token: int) -> str | None:
    """RESERVED -> WRITING for the current token holder. Returns a refusal reason, or None."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        intent = await connection.fetchrow(
            "SELECT site_key, canonical_url, state, fencing_token FROM write_intents "
            "WHERE mutation_id=$1 FOR UPDATE",
            mutation_id,
        )
        if intent is None:
            return "NO_INTENT"
        if int(intent["fencing_token"]) != fencing_token:
            return "FENCED_STALE_TOKEN"
        if intent["state"] != "RESERVED":
            return f"NOT_RESERVED:{intent['state']}"
        lease_ok = await connection.fetchval(
            "SELECT 1 FROM write_leases WHERE resource_key=$1 AND fencing_token=$2 "
            "AND expires_at > now()",
            url_lease_key(intent["site_key"], intent["canonical_url"]),
            fencing_token,
        )
        if not lease_ok:
            await _set_state(connection, mutation_id, "NOT_APPLIED", "LEASE_EXPIRED")
            return "LEASE_EXPIRED"
        paused = await paused_reason(connection, intent["site_key"])
        if paused:
            await _set_state(connection, mutation_id, "NOT_APPLIED", paused)
            return paused.split(":", 1)[0]
        await connection.execute(
            "UPDATE write_intents SET state='WRITING', attempts=attempts+1, updated_at=now() "
            "WHERE mutation_id=$1",
            mutation_id,
        )
    return None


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


@activity.defn
async def release_write(mutation_id: str, fencing_token: int) -> dict[str, Any]:
    """Drop the token's leases; RESERVED -> RELEASED; refund an unused authorization. Idempotent."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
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
        state = await connection.fetchval(
            "SELECT state FROM write_intents WHERE mutation_id=$1", mutation_id
        )
    return {
        "mutation_id": mutation_id,
        "leases_released": int(str(released).rsplit(" ", 1)[-1] or 0),
        "authorization_refunded": refunded,
        "state": state,
    }


@activity.defn
async def list_unresolved_writes(limit: int = 20) -> list[dict[str, Any]]:
    """Intents left in WRITING or AMBIGUOUS after their lease window: reconcile them by reading."""
    settings = get_settings()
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
