"""Operator controls: kill switch, per-site pauses, production authorizations, and resolution of
writes the system could not settle on its own. Every change is audited in the same transaction."""

from datetime import datetime
from typing import Any, Literal

import asyncpg  # type: ignore[import-untyped]

from alexios_hermes_control_plane.activities.write_safety import UNRESOLVED_STATES
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services.identity import canonical_url, site_key

Resolution = Literal["VALIDATED", "ROLLED_BACK", "NOT_APPLIED"]
MUTATION_TYPES = ("TITLE", "CONTENT")


class ControlError(ValueError):
    pass


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _row(record: asyncpg.Record) -> dict[str, Any]:
    return {key: _iso(value) for key, value in dict(record).items()}


async def _audit(
    connection: asyncpg.Connection, actor: str, action: str, detail: dict[str, Any]
) -> None:
    from alexios_hermes_control_plane.api.security import audit

    await audit(
        request_id=str(detail.pop("request_id", "control")),
        principal=actor,
        method="CONTROL",
        route=action,
        status_code=200,
        client_ip=str(detail.pop("client_ip", "")),
        detail=detail,
        connection=connection,
    )


async def snapshot() -> dict[str, Any]:
    connection_pool = await pool()
    flags = await connection_pool.fetch(
        "SELECT scope, paused, reason, set_by, updated_at FROM control_flags ORDER BY scope"
    )
    authorizations = await connection_pool.fetch(
        """
        SELECT id, site_key, url_prefix, mutation_types, max_mutations, used_mutations,
               expires_at, created_by, reason
        FROM write_authorizations WHERE revoked_at IS NULL AND expires_at > now()
        ORDER BY expires_at
        """
    )
    states = await connection_pool.fetch(
        "SELECT state, count(*) AS n FROM write_intents GROUP BY state ORDER BY state"
    )
    return {
        "flags": [_row(r) for r in flags],
        "active_authorizations": [_row(r) for r in authorizations],
        "write_intents_by_state": {r["state"]: int(r["n"]) for r in states},
        "unresolved_states": list(UNRESOLVED_STATES),
    }


async def set_flag(
    scope: str, paused: bool, reason: str, actor: str, context: dict[str, Any]
) -> dict[str, Any]:
    if scope != "global":
        key = site_key(scope.removeprefix("site:"))
        if not key or "." not in key:
            raise ControlError("site must be a hostname such as gearuptofit.com")
        scope = f"site:{key}"
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        row = await connection.fetchrow(
            """
            INSERT INTO control_flags(scope, paused, reason, set_by) VALUES($1,$2,$3,$4)
            ON CONFLICT (scope) DO UPDATE SET paused=EXCLUDED.paused, reason=EXCLUDED.reason,
                set_by=EXCLUDED.set_by, updated_at=now()
            RETURNING scope, paused, reason, set_by, updated_at
            """,
            scope,
            paused,
            reason,
            actor,
        )
        await _audit(
            connection, actor, "control_flags.set", {**context, "scope": scope, "paused": paused}
        )
    return _row(row)


async def create_authorization(
    *,
    site: str,
    url_prefix: str | None,
    mutation_types: list[str],
    max_mutations: int,
    expires_in_hours: int,
    reason: str,
    actor: str,
    context: dict[str, Any],
) -> dict[str, Any]:
    key = site_key(site)
    if not key or "." not in key:
        raise ControlError("site must be a hostname such as gearuptofit.com")
    prefix = None
    if url_prefix:
        prefix = canonical_url(url_prefix).rstrip("/") if "://" in url_prefix else None
        if prefix is None or site_key(prefix.split("/", 1)[0]) != key:
            raise ControlError("url_prefix must be an absolute URL on the same site")
    kinds = sorted({m.upper() for m in mutation_types})
    if not kinds or any(m not in MUTATION_TYPES for m in kinds):
        raise ControlError(f"mutation_types must be a subset of {list(MUTATION_TYPES)}")
    if not 1 <= expires_in_hours <= 72:
        raise ControlError("expires_in_hours must be 1-72")
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        row = await connection.fetchrow(
            """
            INSERT INTO write_authorizations(site_key, url_prefix, mutation_types, max_mutations,
                expires_at, created_by, reason)
            VALUES($1,$2,$3,$4, now() + make_interval(hours => $5), $6, $7)
            RETURNING id, site_key, url_prefix, mutation_types, max_mutations, used_mutations,
                expires_at, created_by, reason
            """,
            key,
            prefix,
            kinds,
            max_mutations,
            expires_in_hours,
            actor,
            reason,
        )
        await _audit(connection, actor, "write_authorizations.create", {**context, "id": row["id"]})
    return _row(row)


async def revoke_authorization(authorization_id: int, actor: str, context: dict[str, Any]) -> bool:
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        revoked = await connection.fetchval(
            "UPDATE write_authorizations SET revoked_at=now() "
            "WHERE id=$1 AND revoked_at IS NULL RETURNING id",
            authorization_id,
        )
        await _audit(
            connection,
            actor,
            "write_authorizations.revoke",
            {**context, "id": authorization_id, "revoked": revoked is not None},
        )
    return revoked is not None


async def list_intents(state: str | None, limit: int) -> list[dict[str, Any]]:
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        """
        SELECT mutation_id, workflow_id, mode, site_id, canonical_url, field, state, detail,
               fencing_token, authorization_id, attempts, created_at, updated_at,
               post_id, before_sha256, intended_sha256, conditional_write,
               change_lock_site, change_lock_seq, change_lock_released_at
        FROM write_intents WHERE ($1::text IS NULL OR state=$1)
        ORDER BY updated_at DESC LIMIT $2
        """,
        state,
        limit,
    )
    return [_row(r) for r in rows]


async def resolve_intent(
    mutation_id: str, resolution: Resolution, note: str, actor: str, context: dict[str, Any]
) -> dict[str, Any]:
    """Operator settles an unresolved write after checking WordPress by hand."""
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        current = await connection.fetchval(
            "SELECT state FROM write_intents WHERE mutation_id=$1 FOR UPDATE", mutation_id
        )
        if current is None:
            raise ControlError("no such write intent")
        if current not in UNRESOLVED_STATES:
            raise ControlError(f"intent is {current}; only unresolved writes can be resolved")
        await connection.execute(
            "UPDATE write_intents SET state=$2, detail=concat_ws('; ', detail, $3::text), "
            "updated_at=now() WHERE mutation_id=$1",
            mutation_id,
            resolution,
            f"operator {actor}: {note}"[:1000],
        )
        await _audit(
            connection,
            actor,
            "write_intents.resolve",
            {**context, "mutation_id": mutation_id, "from": current, "to": resolution},
        )
    return {"mutation_id": mutation_id, "previous_state": current, "state": resolution}
