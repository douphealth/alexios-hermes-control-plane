"""Data retention: bounded growth of operational tables, never of the write audit trail.

* api_audit_log: AUDIT_RETENTION_DAYS (default 365).
* api_idempotency: completed keys after IDEMPOTENCY_RETENTION_DAYS (default 30); a PENDING claim
  is never purged here (it is taken over or completed by the API).
* api_rate_limits: windows older than one day.
* write_intents: rows are kept forever (who wrote what, when, under which authorization); only
  the stored pre-write content copy (backup_json) of resolved intents is dropped after
  BACKUP_RETENTION_DAYS (default 90). Hashes, states and details stay.
Runs from the autonomous scheduler once a day (`ahcp-retention` runs it on demand).
"""

import asyncio
import logging

from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.db import pool

logger = logging.getLogger(__name__)

RESOLVED = ["VALIDATED", "ROLLED_BACK", "NOT_APPLIED", "RELEASED"]


def _count(status: str) -> int:
    return int(str(status).rsplit(" ", 1)[-1] or 0)


async def purge(settings: Settings | None = None) -> dict[str, int]:
    settings = settings or get_settings()
    connection_pool = await pool()
    async with connection_pool.acquire() as connection:
        audit = await connection.execute(
            "DELETE FROM api_audit_log WHERE at < now() - make_interval(days => $1)",
            settings.audit_retention_days,
        )
        keys = await connection.execute(
            "DELETE FROM api_idempotency WHERE state='DONE' "
            "AND created_at < now() - make_interval(days => $1)",
            settings.idempotency_retention_days,
        )
        windows = await connection.execute(
            "DELETE FROM api_rate_limits WHERE window_start < now() - interval '1 day'"
        )
        backups = await connection.execute(
            "UPDATE write_intents SET backup_json=NULL WHERE backup_json IS NOT NULL "
            "AND state = ANY($2::text[]) AND updated_at < now() - make_interval(days => $1)",
            settings.backup_retention_days,
            RESOLVED,
        )
    result = {
        "api_audit_log": _count(audit),
        "api_idempotency": _count(keys),
        "api_rate_limits": _count(windows),
        "write_intent_backups": _count(backups),
    }
    logger.info("retention purge %s", result)
    return result


def run() -> None:
    print(asyncio.run(purge()))  # noqa: T201 - CLI output
