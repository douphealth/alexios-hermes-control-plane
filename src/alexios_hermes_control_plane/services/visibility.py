"""Console evidence view: never convert unavailable observations to zero."""

import json
from datetime import UTC, date, datetime
from typing import Any

from alexios_hermes_control_plane.db import pool


def _age(value: Any) -> int | None:
    try:
        return (datetime.now(UTC).date() - date.fromisoformat(str(value))).days
    except ValueError:
        return None


async def latest() -> list[dict[str, Any]]:
    rows = await (await pool()).fetch(
        """
        SELECT DISTINCT ON (site_id, kind) site_id, kind, evidence_id, payload, last_seen_at
          FROM evidence_items
         WHERE kind IN ('ai_referrals', 'ai_crawler_access') AND source = 'aeo_exports'
         ORDER BY site_id, kind, last_seen_at DESC, evidence_id DESC
        """
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            continue
        day = payload.get("export_end") or payload.get("snapshot_day")
        age = _age(day)
        out.append(
            {
                "site_id": row["site_id"],
                "kind": row["kind"],
                "evidence_id": row["evidence_id"],
                "last_seen_at": row["last_seen_at"].isoformat(),
                "payload": {
                    **payload,
                    "stale": age is None or not 0 <= age <= 2 or bool(payload.get("stale")),
                },
            }
        )
    return out
