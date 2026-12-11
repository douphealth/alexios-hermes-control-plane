"""ahcp-migrate adopts a database that the old deploy script migrated with raw psql.

Production databases were built by re-running every db/migrations/*.sql file on each deploy, with
no schema_migrations table. The first managed run must re-apply them safely (they are idempotent)
and record them; the next run must be a no-op.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg  # type: ignore[import-untyped]
import pytest
from conftest import TEST_DSN

from alexios_hermes_control_plane import db

MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
ADOPT_DB = "ahcp_adopt_test"


@pytest.fixture
async def legacy_dsn() -> AsyncIterator[str]:
    if not TEST_DSN:
        pytest.skip("AHCP_TEST_DATABASE_URL is not set")
    parts = urlsplit(TEST_DSN)
    admin = await asyncpg.connect(TEST_DSN)
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {ADOPT_DB}")
        await admin.execute(f"CREATE DATABASE {ADOPT_DB}")
        yield urlunsplit(parts._replace(path=f"/{ADOPT_DB}"))
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {ADOPT_DB} WITH (FORCE)")
        await admin.close()


async def test_managed_runner_adopts_psql_migrated_database(legacy_dsn: str) -> None:
    files = sorted(MIGRATIONS.glob("*.sql"))
    connection = await asyncpg.connect(legacy_dsn)
    try:
        for _ in range(2):  # the old deploy re-ran every file on every deploy
            for path in files:
                await connection.execute(path.read_text(encoding="utf-8"))
        await connection.execute(
            "INSERT INTO runs(run_id, objective, mode, status) "
            "VALUES('keep','o','READ_ONLY','DONE')"
        )
    finally:
        await connection.close()

    assert await db.migrate(legacy_dsn, MIGRATIONS) == [p.name for p in files]
    assert await db.migrate(legacy_dsn, MIGRATIONS) == []
    connection = await asyncpg.connect(legacy_dsn)
    try:
        assert await connection.fetchval("SELECT count(*) FROM runs WHERE run_id='keep'") == 1
    finally:
        await connection.close()
