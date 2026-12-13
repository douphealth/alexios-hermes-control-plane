"""What the system is doing now, derived from records the workflows already write.

PR #25 proposed phase updates from inside the workflows (new activity calls at every step, which
changes workflow histories and needs replay patches). The same operator question, "what is it
doing right now and what happened last", is answered here from the ledger alone: running analyses
and how far each got (agent results recorded), model calls in flight (inference_attempts
RESERVED), writes in flight (write_intents not yet terminal), and the latest finished and failed
runs. Nothing here is inferred beyond those rows.
"""

from typing import Any

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.db import pool

IN_FLIGHT_WRITES = ("RESERVED", "WRITING", "APPLIED", "AMBIGUOUS")


def _iso(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}


async def snapshot(settings: Settings) -> dict[str, Any]:
    connection_pool = await pool()
    running = await connection_pool.fetch(
        """
        SELECT r.run_id, r.mode, r.created_at,
               count(a.*) AS agent_results,
               max(a.created_at) AS last_agent_at,
               (array_agg(a.agent ORDER BY a.created_at DESC))[1] AS last_role
          FROM runs r LEFT JOIN agent_results a ON a.run_id = r.run_id
         WHERE r.status = 'RUNNING'
         GROUP BY r.run_id, r.mode, r.created_at
         ORDER BY r.created_at DESC
         LIMIT 10
        """
    )
    model_calls = await connection_pool.fetch(
        """
        SELECT role, tier, provider, model, created_at
          FROM inference_attempts WHERE state = 'RESERVED'
         ORDER BY created_at LIMIT 10
        """
    )
    writes = await connection_pool.fetch(
        """
        SELECT workflow_id, mutation_id, mode, site_id, target_url, field, state, updated_at
          FROM write_intents WHERE state = ANY($1::text[])
         ORDER BY updated_at LIMIT 10
        """,
        list(IN_FLIGHT_WRITES),
    )
    latest = await connection_pool.fetch(
        """
        (SELECT 'latest' AS which, run_id, status, mode, created_at, completed_at
           FROM runs WHERE status <> 'RUNNING' ORDER BY completed_at DESC NULLS LAST LIMIT 1)
        UNION ALL
        (SELECT 'latest_failure', run_id, status, mode, created_at, completed_at
           FROM runs WHERE status = 'FAILED' ORDER BY completed_at DESC NULLS LAST LIMIT 1)
        """
    )
    counts = await connection_pool.fetch(
        "SELECT status, count(*) AS n FROM runs "
        "WHERE created_at > now() - interval '24 hours' GROUP BY status ORDER BY status"
    )
    kill = await connection_pool.fetchval("SELECT paused FROM control_flags WHERE scope = 'global'")
    analyses = []
    for row in running:
        item = _iso(dict(row))
        item["phase"] = (
            f"ANALYZING (last: {row['last_role']})"
            if row["agent_results"]
            else "COLLECTING_EVIDENCE"
        )
        analyses.append(item)
    by_kind = {row["which"]: _iso(dict(row)) for row in latest}
    for item in by_kind.values():
        item.pop("which", None)
    return {
        "running_analyses": analyses,
        "model_calls_in_flight": [_iso(dict(r)) for r in model_calls],
        "writes_in_flight": [_iso(dict(r)) for r in writes],
        "latest_run": by_kind.get("latest"),
        "latest_failure": by_kind.get("latest_failure"),
        "runs_24h": {row["status"]: int(row["n"]) for row in counts},
        "autonomous_enabled": settings.autonomous_growth_enabled,
        "autonomous_mode": settings.autonomous_growth_mode,
        "production_writes_enabled": settings.allow_production_writes,
        "kill_switch": bool(kill),
    }
