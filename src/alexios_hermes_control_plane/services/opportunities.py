"""Opportunity lifecycle: DISCOVERED -> EVIDENCE_VERIFIED -> PRIORITIZED -> AUTHORIZED ->
EXECUTING -> VALIDATED -> MEASURING -> LEARNED (REJECTED and SUPERSEDED are exits).

Detectors (services/pathways.py) create and refresh opportunities; only a person, through the
API, moves one to AUTHORIZED or REJECTED. AUTHORIZED approves the mission for planning: it is
not a write authorization (production writes still need a write authorization, the AXIOM lock,
conditional-write support and every write-path check).

Each opportunity also records the ownership scope its work belongs to and the engine that owns
that scope (contracts/ownership.yaml; None when unknown or unowned), and how it was routed
(`dispatch_state`, services/dispatch.py). Holdouts: at first detection, and only then, a
deterministic salted hash of (site, canonical URL, code) puts a HOLDOUT_FRACTION share of new
opportunities into a measurement holdout. A holdout is never offered for authorization (AUTHORIZED
is refused, and the database refuses it too), never dispatched, and shows as HELD_OUT; it is
recorded in opportunity_events. `holdout_at` marks every row that took part in a draw, in either
arm; rows detected before holdouts existed or with HOLDOUT_FRACTION 0 were never drawn (NULL) and
are left out of the holdout comparison (services/calibration.py). A refresh never draws again.
"""

import hashlib
import json
from typing import Any

from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services.identity import canonical_url, site_key
from alexios_hermes_control_plane.services.ownership import Ownership

TRANSITIONS: dict[str, frozenset[str]] = {
    "DISCOVERED": frozenset({"EVIDENCE_VERIFIED", "REJECTED", "SUPERSEDED"}),
    "EVIDENCE_VERIFIED": frozenset({"PRIORITIZED", "REJECTED", "SUPERSEDED"}),
    "PRIORITIZED": frozenset({"AUTHORIZED", "REJECTED", "SUPERSEDED"}),
    "AUTHORIZED": frozenset({"EXECUTING", "REJECTED", "SUPERSEDED"}),
    "EXECUTING": frozenset({"VALIDATED", "REJECTED"}),
    "VALIDATED": frozenset({"MEASURING"}),
    "MEASURING": frozenset({"LEARNED"}),
    "LEARNED": frozenset(),
    "REJECTED": frozenset(),
    "SUPERSEDED": frozenset(),
}
OPEN = ("DISCOVERED", "EVIDENCE_VERIFIED", "PRIORITIZED", "AUTHORIZED", "EXECUTING")
HUMAN_DECISIONS = frozenset({"AUTHORIZED", "REJECTED"})
# Detector-driven states a refresh may supersede when the condition is no longer observed.
SUPERSEDABLE = ("DISCOVERED", "EVIDENCE_VERIFIED", "PRIORITIZED")


DISPATCH_STATES = (
    "NOT_DISPATCHED",
    "DISPATCHED",
    "NEEDS_OWNER_ACTION",
    "COMPLETED_BY_OWNER",
    "HELD_OUT",
)
# Changing the salt changes every future draw: never change it in place (a new name is a new draw).
HOLDOUT_SALT = "ahcp-opportunity-holdout-v1"
HELD_OUT_REFUSAL = (
    "held out for measurement: this opportunity was drawn into the holdout (HOLDOUT_FRACTION) "
    "at first detection and is never authorized, so its outcome can be compared with the "
    "opportunities that are acted on"
)


class InvalidTransition(Exception):
    pass


_COLUMNS = (
    "opportunity_id, pathway, code, site_id, target, title, state, reason_codes, evidence_ids, "
    "observed, acceptance_criteria, impact, uncertainty, risk, reversibility, "
    "time_to_signal_days, cost, priority, first_seen_at, last_seen_at, updated_at, decided_by, "
    "decision_note, scope, owner_engine, dispatch_state, dispatched_at, dispatch_ref, "
    "completed_at, completed_ref, holdout"
)


def holdout_draw(site: str, target: str, code: str) -> float:
    """A uniform number in [0, 1) fixed by (site, canonical URL, code) and HOLDOUT_SALT."""
    try:
        url = canonical_url(target)
    except ValueError:
        url = target.strip().lower()
    digest = hashlib.sha256(f"{HOLDOUT_SALT}|{site_key(site)}|{url}|{code}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def held_out(site: str, target: str, code: str, fraction: float) -> bool:
    return fraction > 0 and holdout_draw(site, target, code) < fraction


def _scope_of(item: dict[str, Any]) -> str | None:
    scope = item["scope"] if "scope" in item else (item.get("observed") or {}).get("scope")
    return str(scope) if isinstance(scope, str) and scope else None


def _row(record: Any) -> dict[str, Any]:
    row = dict(record)
    for key in ("reason_codes", "evidence_ids", "observed", "acceptance_criteria"):
        if isinstance(row.get(key), str):
            row[key] = json.loads(row[key])
    for key in ("impact", "uncertainty", "risk", "reversibility", "cost", "priority"):
        row[key] = float(row[key])
    for key in ("first_seen_at", "last_seen_at", "updated_at", "dispatched_at", "completed_at"):
        row[key] = row[key].isoformat() if row.get(key) else None
    return row


async def transition(
    opportunity_id: str, to_state: str, actor: str, note: str | None = None
) -> dict[str, Any]:
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        found = await connection.fetchrow(
            "SELECT state, holdout FROM opportunities WHERE opportunity_id=$1 FOR UPDATE",
            opportunity_id,
        )
        if found is None:
            raise KeyError(opportunity_id)
        current = found["state"]
        if to_state == "AUTHORIZED" and found["holdout"]:
            raise InvalidTransition(HELD_OUT_REFUSAL)
        if to_state not in TRANSITIONS.get(current, frozenset()):
            raise InvalidTransition(f"{current} -> {to_state} is not allowed")
        record = await connection.fetchrow(
            f"""
            UPDATE opportunities
               SET state=$2, updated_at=now(),
                   decided_by = CASE WHEN $2 = ANY($5::text[]) THEN $3 ELSE decided_by END,
                   decision_note = CASE WHEN $2 = ANY($5::text[]) THEN $4 ELSE decision_note END
             WHERE opportunity_id=$1
            RETURNING {_COLUMNS}
            """,
            opportunity_id,
            to_state,
            actor,
            note,
            list(HUMAN_DECISIONS),
        )
        await connection.execute(
            "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, note) "
            "VALUES($1,$2,$3,$4,$5)",
            opportunity_id,
            current,
            to_state,
            actor,
            note,
        )
    return _row(record)


async def decide(opportunity_id: str, decision: str, actor: str, note: str) -> dict[str, Any]:
    """A person's decision: AUTHORIZED (only from PRIORITIZED) or REJECTED."""
    if decision not in HUMAN_DECISIONS:
        raise InvalidTransition(f"{decision} is not a human decision")
    return await transition(opportunity_id, decision, actor, note)


async def listing(
    states: tuple[str, ...] | None = None, limit: int = 100, site: str | None = None
) -> list[dict[str, Any]]:
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        f"""
        SELECT {_COLUMNS} FROM opportunities
         WHERE ($1::text[] IS NULL OR state = ANY($1::text[]))
           AND ($2::text IS NULL OR site_id = $2)
         ORDER BY priority DESC, updated_at DESC
         LIMIT $3
        """,
        list(states) if states else None,
        site,
        limit,
    )
    return [_row(row) for row in rows]


async def history(opportunity_id: str) -> list[dict[str, Any]]:
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        "SELECT from_state, to_state, actor, note, at FROM opportunity_events "
        "WHERE opportunity_id=$1 ORDER BY at, id",
        opportunity_id,
    )
    return [{**dict(row), "at": row["at"].isoformat()} for row in rows]


async def record_detected(
    detected: list[dict[str, Any]],
    covered: set[tuple[str, str]],
    *,
    owners: Ownership | None = None,
    holdout_fraction: float = 0.0,
) -> dict[str, int]:
    """Insert new detections, refresh known ones, supersede open ones no longer observed.

    `covered` holds (site_id, code) pairs whose detector ran on present evidence this time: only
    those may be superseded (missing evidence never resolves an opportunity). A new detection
    whose evidence ids exist is EVIDENCE_VERIFIED and then PRIORITIZED in the same transaction.

    `scope` comes from the detection (or its `observed`), `owner_engine` from `owners` (the
    ownership contract; None leaves a known owner as it was while the scope is unchanged). Until
    an opportunity is handed to an engine a refresh may update both; afterwards they stay. A new
    detection is drawn into the holdout with probability `holdout_fraction`, exactly once.
    """
    connection_pool = await pool()
    created = refreshed = superseded = held = 0
    seen: set[str] = set()
    async with connection_pool.acquire() as connection, connection.transaction():
        for item in detected:
            seen.add(item["opportunity_id"])
            state = await connection.fetchval(
                "SELECT state FROM opportunities WHERE opportunity_id=$1 FOR UPDATE",
                item["opportunity_id"],
            )
            values = (
                item["opportunity_id"],
                item["pathway"],
                item["code"],
                item["site_id"],
                item["target"],
                item["title"],
                json.dumps(item["reason_codes"]),
                json.dumps(item["evidence_ids"]),
                json.dumps(item["observed"], default=str),
                json.dumps(item["acceptance_criteria"]),
                item["impact"],
                item["uncertainty"],
                item["risk"],
                item["reversibility"],
                item["time_to_signal_days"],
                item["cost"],
                item["priority"],
            )
            scope = _scope_of(item)
            owner = owners.owner_of(scope) if owners is not None and scope else None
            if state is None:
                holdout = held_out(item["site_id"], item["target"], item["code"], holdout_fraction)
                await connection.execute(
                    """
                    INSERT INTO opportunities(opportunity_id, pathway, code, site_id, target,
                        title, state, reason_codes, evidence_ids, observed, acceptance_criteria,
                        impact, uncertainty, risk, reversibility, time_to_signal_days, cost,
                        priority, scope, owner_engine, holdout, dispatch_state, holdout_at)
                    VALUES($1,$2,$3,$4,$5,$6,'DISCOVERED',$7::jsonb,$8::jsonb,$9::jsonb,
                           $10::jsonb,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,
                           CASE WHEN $20 THEN 'HELD_OUT' ELSE 'NOT_DISPATCHED' END,
                           CASE WHEN $21 THEN now() END)
                    """,
                    *values,
                    scope,
                    owner,
                    holdout,
                    holdout_fraction > 0,  # holdout_at: this row took part in the draw
                )
                # No cited evidence is never "verified".
                verified = bool(item["evidence_ids"]) and await connection.fetchval(
                    "SELECT count(*) = jsonb_array_length($1::jsonb) FROM evidence_items "
                    "WHERE evidence_id IN (SELECT jsonb_array_elements_text($1::jsonb))",
                    json.dumps(item["evidence_ids"]),
                )
                steps = ["EVIDENCE_VERIFIED", "PRIORITIZED"] if verified else []
                previous = "DISCOVERED"
                await connection.execute(
                    "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                    "note) VALUES($1, NULL, 'DISCOVERED', 'detector', $2)",
                    item["opportunity_id"],
                    ", ".join(item["reason_codes"])[:500],
                )
                for step in steps:
                    await connection.execute(
                        "UPDATE opportunities SET state=$2, updated_at=now() "
                        "WHERE opportunity_id=$1",
                        item["opportunity_id"],
                        step,
                    )
                    await connection.execute(
                        "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, "
                        "actor, note) VALUES($1,$2,$3,'detector',$4)",
                        item["opportunity_id"],
                        previous,
                        step,
                        "evidence ids present in the evidence store"
                        if step == "EVIDENCE_VERIFIED"
                        else f"priority {item['priority']}",
                    )
                    previous = step
                if holdout:
                    await connection.execute(
                        "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, "
                        "actor, note) VALUES($1,$2,$2,'holdout',$3)",
                        item["opportunity_id"],
                        previous,
                        f"HELD_OUT: drawn into the measurement holdout (HOLDOUT_FRACTION "
                        f"{holdout_fraction:g}); never authorized or handed to an engine",
                    )
                    held += 1
                created += 1
            else:
                await connection.execute(
                    """
                    UPDATE opportunities SET title=$6, reason_codes=$7::jsonb,
                        evidence_ids=$8::jsonb, observed=$9::jsonb, acceptance_criteria=$10::jsonb,
                        impact=$11, uncertainty=$12, risk=$13, reversibility=$14,
                        time_to_signal_days=$15, cost=$16, priority=$17, last_seen_at=now(),
                        scope = CASE WHEN dispatch_state IN ('NOT_DISPATCHED', 'HELD_OUT')
                                     THEN $18 ELSE scope END,
                        owner_engine = CASE
                            WHEN dispatch_state NOT IN ('NOT_DISPATCHED', 'HELD_OUT')
                                THEN owner_engine
                            WHEN $20 THEN $19
                            WHEN scope IS NOT DISTINCT FROM $18 THEN owner_engine
                            ELSE NULL END
                    WHERE opportunity_id=$1 AND pathway=$2 AND code=$3 AND site_id=$4
                      AND target=$5
                    """,
                    *values,
                    scope,
                    owner,
                    owners is not None,
                )
                refreshed += 1
        rows = await connection.fetch(
            "SELECT opportunity_id, site_id, code, state FROM opportunities "
            "WHERE state = ANY($1::text[])",
            list(SUPERSEDABLE),
        )
        for row in rows:
            if row["opportunity_id"] in seen or (row["site_id"], row["code"]) not in covered:
                continue
            await connection.execute(
                "UPDATE opportunities SET state='SUPERSEDED', updated_at=now() "
                "WHERE opportunity_id=$1",
                row["opportunity_id"],
            )
            await connection.execute(
                "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                "note) VALUES($1,$2,'SUPERSEDED','detector','condition no longer observed')",
                row["opportunity_id"],
                row["state"],
            )
            superseded += 1
    return {
        "created": created,
        "refreshed": refreshed,
        "superseded": superseded,
        "held_out": held,
    }
