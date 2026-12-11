"""Process-wide PostgreSQL pools and the managed migration runner.

Activities share one asyncpg pool per (event loop, DSN) instead of opening a connection per call.
`ahcp-migrate` applies db/migrations/*.sql in order under an advisory lock, records each file's
SHA-256 in schema_migrations, and refuses to run when an applied file has changed.
"""

import argparse
import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]

from alexios_hermes_control_plane.config import get_settings

logger = logging.getLogger("ahcp.db")

_pools: dict[tuple[int, str], asyncpg.Pool] = {}
_locks: dict[int, asyncio.Lock] = {}
_MIGRATION_LOCK_ID = 7_141_592_653  # pg_advisory_lock key reserved for migrations


async def pool(dsn: str | None = None) -> asyncpg.Pool:
    """The shared pool for the running event loop (created on first use)."""
    settings = get_settings()
    target = dsn or settings.database_url
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, target)
    existing = _pools.get(key)
    if existing is not None and not existing.is_closing():
        return existing
    lock = _locks.setdefault(loop_id, asyncio.Lock())
    async with lock:
        existing = _pools.get(key)
        if existing is None or existing.is_closing():
            existing = await asyncpg.create_pool(
                target,
                min_size=1,
                max_size=settings.database_pool_max_size,
                command_timeout=30,
            )
            _pools[key] = existing
    return existing


async def close_pools() -> None:
    loop_id = id(asyncio.get_running_loop())
    for key in [k for k in _pools if k[0] == loop_id]:
        await _pools.pop(key).close()


def migrations_dir() -> Path:
    configured = os.environ.get("AHCP_MIGRATIONS_DIR")
    if configured:
        return Path(configured)
    for candidate in (
        Path.cwd() / "db" / "migrations",
        Path(__file__).parents[2] / "db/migrations",
    ):
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError("db/migrations not found; set AHCP_MIGRATIONS_DIR")


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def migrate(dsn: str, directory: Path | None = None) -> list[str]:
    """Apply pending migrations; return the names applied in this call."""
    root = directory or migrations_dir()
    files = sorted(root.glob("*.sql"))
    if not files:
        raise FileNotFoundError(f"no migrations in {root}")
    connection = await asyncpg.connect(dsn)
    applied_now: list[str] = []
    try:
        await connection.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_ID)
        try:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename text PRIMARY KEY,
                    sha256 text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            recorded = {
                row["filename"]: row["sha256"]
                for row in await connection.fetch("SELECT filename, sha256 FROM schema_migrations")
            }
            for path in files:
                digest = _checksum(path)
                known = recorded.get(path.name)
                if known == digest:
                    continue
                if known is not None:
                    raise RuntimeError(
                        f"migration {path.name} changed after it was applied "
                        f"(recorded {known[:12]}, file {digest[:12]}); add a new migration instead"
                    )
                sql = path.read_text(encoding="utf-8")
                async with connection.transaction():
                    await connection.execute(sql)
                    await connection.execute(
                        "INSERT INTO schema_migrations(filename, sha256) VALUES($1, $2)",
                        path.name,
                        digest,
                    )
                applied_now.append(path.name)
                logger.info("applied migration %s", path.name)
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_ID)
    finally:
        await connection.close()
    return applied_now


def run_migrations() -> None:
    parser = argparse.ArgumentParser(description="Apply pending database migrations")
    parser.add_argument("--dsn", default=None, help="defaults to DATABASE_URL")
    parser.add_argument("--dir", default=None, help="defaults to db/migrations")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    dsn = args.dsn or get_settings().database_url
    directory = Path(args.dir) if args.dir else None
    try:
        applied = asyncio.run(migrate(dsn, directory))
    except Exception as exc:  # the operator sees the reason; no DSN is printed
        print(f"migration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"migrations applied: {', '.join(applied) if applied else 'none pending'}")
