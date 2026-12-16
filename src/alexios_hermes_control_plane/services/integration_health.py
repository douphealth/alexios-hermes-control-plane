"""Verified integration health: the result of real probes, never of configured credentials.

Statuses:
- VERIFIED: an authenticated read (or, for model providers, a real call in the last 24h)
  succeeded at checked_at;
- DEGRADED: it worked partly (some sites or properties failed, or recent calls mostly failed);
- FAILED: the probe ran and failed;
- UNVERIFIED: configured, but nothing has proved it works yet;
- NOT_CONFIGURED: no credential or endpoint; only this integration is affected.
Probes run in the worker-side scheduler (which holds the credentials); the API only reads.
"""

from typing import Any

from alexios_hermes_control_plane.db import pool

STATUSES = ("VERIFIED", "DEGRADED", "FAILED", "NOT_CONFIGURED", "UNVERIFIED")
STALE_MINUTES = 180


async def record(results: list[dict[str, Any]]) -> None:
    connection_pool = await pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        for item in results:
            status = str(item["status"])
            if status not in STATUSES:
                raise ValueError(status)
            await connection.execute(
                """
                INSERT INTO integration_health(integration, scope, status, detail, checked_at,
                    latency_ms, consecutive_failures, last_verified_at)
                VALUES($1, $2, $3, $4, now(), $5,
                       CASE WHEN $3 = 'FAILED' THEN 1 ELSE 0 END,
                       CASE WHEN $3 = 'VERIFIED' THEN now() END)
                ON CONFLICT (integration, scope) DO UPDATE SET
                    status=EXCLUDED.status, detail=EXCLUDED.detail, checked_at=now(),
                    latency_ms=EXCLUDED.latency_ms,
                    consecutive_failures = CASE WHEN EXCLUDED.status = 'FAILED'
                        THEN integration_health.consecutive_failures + 1 ELSE 0 END,
                    last_verified_at = CASE WHEN EXCLUDED.status = 'VERIFIED' THEN now()
                        ELSE integration_health.last_verified_at END
                """,
                str(item["integration"]),
                str(item.get("scope") or "global"),
                status,
                (str(item.get("detail")) if item.get("detail") is not None else None),
                item.get("latency_ms"),
            )


async def snapshot() -> list[dict[str, Any]]:
    """Latest health per integration; a result older than STALE_MINUTES reads UNVERIFIED."""
    connection_pool = await pool()
    rows = await connection_pool.fetch(
        """
        SELECT integration, scope, status, detail, checked_at, latency_ms,
               consecutive_failures, last_verified_at,
               floor(extract(epoch FROM now() - checked_at) / 60)::int AS age_minutes
          FROM integration_health
         ORDER BY integration, scope
        """
    )
    out = []
    for row in rows:
        item = dict(row)
        stale = item["age_minutes"] is not None and item["age_minutes"] > STALE_MINUTES
        if stale and item["status"] == "VERIFIED":
            item["status"] = "UNVERIFIED"
            item["detail"] = f"last verified {item['age_minutes']} min ago (stale); " + str(
                item["detail"] or ""
            )
        for key in ("checked_at", "last_verified_at"):
            item[key] = item[key].isoformat() if item[key] else None
        out.append(item)
    return out
