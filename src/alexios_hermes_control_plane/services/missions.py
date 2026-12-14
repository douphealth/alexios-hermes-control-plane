"""Durable, read-only work orders. Approval is not permission to write WordPress."""

import json
from typing import Any

from alexios_hermes_control_plane.db import pool


def route(code: str, pathway: str) -> tuple[str, str]:
    if code == "AI_CRAWLER_BLOCKED":
        return "site-operator", "READY_FOR_HANDOFF"
    if code == "LOW_CTR":
        return "ace-or-aeo", "OWNERSHIP_REVIEW"
    if pathway == "MONETIZATION":
        return "ace", "READY_FOR_HANDOFF"
    if pathway == "RECOVERY":
        return "index-engine", "READY_FOR_HANDOFF"
    if code == "STRIKING_DISTANCE":
        return "aeo", "READY_FOR_HANDOFF"
    return "unassigned", "OWNERSHIP_REVIEW"


async def queue(connection: Any, opportunity: dict[str, Any]) -> None:
    owner, state = route(opportunity["code"], opportunity["pathway"])
    brief = {
        key: opportunity[key]
        for key in (
            "site_id",
            "target",
            "code",
            "pathway",
            "title",
            "evidence_ids",
            "observed",
            "acceptance_criteria",
            "decided_by",
            "decision_note",
        )
    }
    await connection.execute(
        """
        INSERT INTO mission_orders(opportunity_id, proposed_owner, state, brief)
        VALUES($1,$2,$3,$4::jsonb) ON CONFLICT (opportunity_id) DO NOTHING
        """,
        opportunity["opportunity_id"],
        owner,
        state,
        json.dumps(brief),
    )


async def get(opportunity_id: str) -> dict[str, Any] | None:
    row = await (await pool()).fetchrow(
        "SELECT opportunity_id, proposed_owner, state, brief, created_at "
        "FROM mission_orders WHERE opportunity_id=$1",
        opportunity_id,
    )
    if row is None:
        return None
    result = dict(row)
    result["created_at"] = row["created_at"].isoformat()
    if isinstance(result["brief"], str):
        result["brief"] = json.loads(result["brief"])
    return result
