"""Opportunity lifecycle: DISCOVERED -> EVIDENCE_VERIFIED -> PRIORITIZED -> AUTHORIZED ->
EXECUTING -> VALIDATED -> MEASURING -> LEARNED (REJECTED and SUPERSEDED are exits).

Detectors (services/pathways.py) create and refresh opportunities; only a person, through the
API, moves one to AUTHORIZED or REJECTED. AUTHORIZED approves the mission for planning: it is
not a write authorization (production writes still need a write authorization, the AXIOM lock,
conditional-write support and every write-path check).
"""

import json
from typing import Any
from uuid import uuid4

from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services.missions import queue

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
_DETECTOR_LOCK = 7_342_002


class InvalidTransition(Exception):
    pass


_COLUMNS = (
    "opportunity_id, pathway, code, site_id, target, title, state, reason_codes, evidence_ids, "
    "observed, acceptance_criteria, impact, uncertainty, risk, reversibility, "
    "time_to_signal_days, cost, priority, first_seen_at, last_seen_at, updated_at, decided_by, "
    "decision_note"
)


def _row(record: Any) -> dict[str, Any]:
    row = dict(record)
    for key in ("reason_codes", "evidence_ids", "observed", "acceptance_criteria"):
        if isinstance(row.get(key), str):
            row[key] = json.loads(row[key])
    for key in ("impact", "uncertainty", "risk", "reversibility", "cost", "priority"):
        row[key] = float(row[key])
    for key in ("first_seen_at", "last_seen_at", "updated_at"):
        row[key] = row[key].isoformat() if row.get(key) else None
    return row


async def transition(
    opportunity_id: str, to_state: str, actor: str, note: str | None = None
) -> dict[str, Any]:
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        current = await connection.fetchval(
            "SELECT state FROM opportunities WHERE opportunity_id=$1 FOR UPDATE", opportunity_id
        )
        if current is None:
            raise KeyError(opportunity_id)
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
        if to_state == "AUTHORIZED":
            await queue(connection, _row(record))
        elif to_state == "REJECTED":
            await connection.execute(
                "UPDATE mission_orders SET state='CANCELLED' WHERE opportunity_id=$1 "
                "AND state IN ('READY_FOR_HANDOFF', 'OWNERSHIP_REVIEW')",
                opportunity_id,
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


async def get(opportunity_id: str) -> dict[str, Any] | None:
    record = await (await pool()).fetchrow(
        f"SELECT {_COLUMNS} FROM opportunities WHERE opportunity_id=$1", opportunity_id
    )
    return _row(record) if record is not None else None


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
    clearances: set[tuple[str, str, str]] | None = None,
) -> dict[str, int]:
    """Insert new detections, refresh known ones, supersede open ones no longer observed.

    Detector coverage is not clearance. An incident may be superseded only when the exact
    (site, code, target) was positively verified clear in this run. A new detection whose
    evidence ids exist is EVIDENCE_VERIFIED and then PRIORITIZED in the same transaction.
    """
    connection_pool = await pool()
    created = refreshed = superseded = 0
    seen: set[str] = set()
    async with connection_pool.acquire() as connection, connection.transaction():
        # Serialize overlapping refreshes. The owner decision path also locks each row.
        await connection.execute("SELECT pg_advisory_xact_lock($1)", _DETECTOR_LOCK)
        for raw in detected:
            item = dict(raw)
            previous_row = await connection.fetchrow(
                "SELECT opportunity_id, state FROM opportunities "
                "WHERE site_id=$1 AND code=$2 AND target=$3 "
                "ORDER BY first_seen_at DESC, opportunity_id DESC LIMIT 1 FOR UPDATE",
                item["site_id"],
                item["code"],
                item["target"],
            )
            state = previous_row["state"] if previous_row is not None else None
            if state == "SUPERSEDED":
                # A verified clearance followed by recurrence is a new incident. Keep history.
                item["opportunity_id"] = f"{item['opportunity_id']}_{uuid4().hex}"
                state = None
            elif previous_row is not None:
                item["opportunity_id"] = previous_row["opportunity_id"]
            seen.add(item["opportunity_id"])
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
            if state is None:
                await connection.execute(
                    """
                    INSERT INTO opportunities(opportunity_id, pathway, code, site_id, target,
                        title, state, reason_codes, evidence_ids, observed, acceptance_criteria,
                        impact, uncertainty, risk, reversibility, time_to_signal_days, cost,
                        priority)
                    VALUES($1,$2,$3,$4,$5,$6,'DISCOVERED',$7::jsonb,$8::jsonb,$9::jsonb,
                           $10::jsonb,$11,$12,$13,$14,$15,$16,$17)
                    """,
                    *values,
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
                created += 1
            elif state in SUPERSEDABLE:
                await connection.execute(
                    """
                    UPDATE opportunities SET title=$6, reason_codes=$7::jsonb,
                        evidence_ids=$8::jsonb, observed=$9::jsonb, acceptance_criteria=$10::jsonb,
                        impact=$11, uncertainty=$12, risk=$13, reversibility=$14,
                        time_to_signal_days=$15, cost=$16, priority=$17, last_seen_at=now()
                    WHERE opportunity_id=$1 AND pathway=$2 AND code=$3 AND site_id=$4
                      AND target=$5
                    """,
                    *values,
                )
                if state == "DISCOVERED" and item["evidence_ids"]:
                    verified = await connection.fetchval(
                        "SELECT count(*) = jsonb_array_length($1::jsonb) FROM evidence_items "
                        "WHERE evidence_id IN (SELECT jsonb_array_elements_text($1::jsonb))",
                        json.dumps(item["evidence_ids"]),
                    )
                    if verified:
                        for before, after in (
                            ("DISCOVERED", "EVIDENCE_VERIFIED"),
                            ("EVIDENCE_VERIFIED", "PRIORITIZED"),
                        ):
                            await connection.execute(
                                "UPDATE opportunities SET state=$2, updated_at=now() "
                                "WHERE opportunity_id=$1",
                                item["opportunity_id"],
                                after,
                            )
                            await connection.execute(
                                "INSERT INTO opportunity_events(opportunity_id, from_state, "
                                "to_state, actor, note) VALUES($1,$2,$3,'detector',$4)",
                                item["opportunity_id"],
                                before,
                                after,
                                "evidence now present in the evidence store",
                            )
                refreshed += 1
            else:
                # Never rewrite the evidence or priority an owner authorized or a result used.
                await connection.execute(
                    "UPDATE opportunities SET last_seen_at=now() WHERE opportunity_id=$1",
                    item["opportunity_id"],
                )
                refreshed += 1
        rows = await connection.fetch(
            "SELECT opportunity_id, site_id, code, target, state FROM opportunities "
            "WHERE state = ANY($1::text[]) ORDER BY opportunity_id FOR UPDATE",
            list(SUPERSEDABLE),
        )
        for row in rows:
            if (
                row["opportunity_id"] in seen
                or (row["site_id"], row["code"]) not in covered
                or (row["site_id"], row["code"], row["target"]) not in (clearances or set())
            ):
                continue
            changed = await connection.fetchval(
                "UPDATE opportunities SET state='SUPERSEDED', updated_at=now() "
                "WHERE opportunity_id=$1 AND state=$2 RETURNING opportunity_id",
                row["opportunity_id"],
                row["state"],
            )
            if changed is None:
                continue
            await connection.execute(
                "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                "note) VALUES($1,$2,'SUPERSEDED','detector','condition no longer observed')",
                row["opportunity_id"],
                row["state"],
            )
            superseded += 1
    return {"created": created, "refreshed": refreshed, "superseded": superseded}
