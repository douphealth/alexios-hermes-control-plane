"""Shared fixtures. Database tests run only when AHCP_TEST_DATABASE_URL names a disposable
PostgreSQL database (pgvector available) whose name contains "test": the schema is rebuilt from
db/migrations once per session, and write-safety tables are emptied before each test."""

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg  # type: ignore[import-untyped]
import pytest

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import get_settings

TEST_DSN = os.environ.get("AHCP_TEST_DATABASE_URL", "")
MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"
_TABLES = (
    "write_intents",
    "write_leases",
    "control_flags",
    "write_authorizations",
    "api_idempotency",
    "api_rate_limits",
    "api_audit_log",
    "autonomous_mutations",
    "runs",
    "evidence_items",
    "inference_attempts",
    "inference_cache",
    "inference_flights",
    "integration_health",
    "opportunities",
    "opportunity_events",
    "digest_log",
    "learning_runs",
    "learning_calibration",
)


async def _rebuild_schema(dsn: str) -> tuple[list[str], list[str]]:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
    finally:
        await connection.close()
    first = await db.migrate(dsn, MIGRATIONS)
    second = await db.migrate(dsn, MIGRATIONS)
    return first, second


@pytest.fixture(scope="session")
def migrated_dsn() -> Iterator[str]:
    if not TEST_DSN:
        pytest.skip("AHCP_TEST_DATABASE_URL is not set")
    name = urlsplit(TEST_DSN).path.lstrip("/")
    if "test" not in name:
        pytest.fail("AHCP_TEST_DATABASE_URL must name a disposable database containing 'test'")
    first, second = asyncio.run(_rebuild_schema(TEST_DSN))
    assert first == sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert second == []  # re-running is a no-op
    yield TEST_DSN


@pytest.fixture
async def database(
    migrated_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[asyncpg.Pool]:
    monkeypatch.setenv("DATABASE_URL", migrated_dsn)
    monkeypatch.setenv("COORDINATION_ENABLED", "false")
    monkeypatch.setenv("WORDPRESS_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.delenv("WORDPRESS_PAUSED_SITES", raising=False)
    get_settings.cache_clear()
    pool = await db.pool()
    await pool.execute(f"TRUNCATE {', '.join(_TABLES)} RESTART IDENTITY CASCADE")
    try:
        yield pool
    finally:
        await db.close_pools()
        get_settings.cache_clear()


@pytest.fixture
def axiom(monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    """An in-memory GitHub double for the AXIOM ledger (protocol axiom-cc v1), wired to the real
    protocol client: create-only refs (422 on conflict), matching-refs and issue comments."""
    import axiom_cc_mock

    from alexios_hermes_control_plane import axiom_cc

    server, state, url = axiom_cc_mock.start()
    monkeypatch.setattr(axiom_cc, "API", url)
    monkeypatch.setenv("AXIOM_CC_TOKEN", "test-token")
    monkeypatch.setenv("AXIOM_CC_REPO", "douphealth/hermes-config-001")
    monkeypatch.setenv("AXIOM_CC_LEDGER_ISSUE", "6")
    monkeypatch.setenv("AXIOM_CC_TIMEOUT_SECONDS", "5")
    get_settings.cache_clear()
    try:
        yield state
    finally:
        server.shutdown()
        get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _public_dns() -> Iterator[None]:
    """Hermetic name resolution: every host resolves to a public documentation-range address
    unless a test installs its own resolver (services/safe_http.set_resolver)."""
    from alexios_hermes_control_plane.services import safe_http

    async def resolve(host: str, port: int) -> list[str]:
        return ["93.184.215.14"]

    safe_http.set_resolver(resolve)
    try:
        yield
    finally:
        safe_http.set_resolver(safe_http.system_resolve)


# SYNTHETIC ownership contract in the real file's shape, in which no engine owns `content`: the
# write-path ownership check runs in every production-path test and lets Hermes's TITLE/CONTENT
# writes through, so those tests keep exercising the other checks. The real contract gives
# `content` to the AEO Engine; tests/test_write_ownership.py installs that shape and the failures.
UNOWNED_CONTENT_CONTRACT = """\
version: 3
updated: "2026-12-13"
engines:
  index-engine:
    repo: example/index-engine
    owns: [url_inspection, canonical_redirect_index_recovery]
  aeo:
    repo: example/aeo-optimization
    owns: [answerability, internal_links, seo_titles_descriptions]
  ace:
    repo: example/amazon-optimization
    owns: [affiliate_links, product_boxes]
writes:
  faq_schema: answerability
  internal_links: internal_links
  seo_title: seo_titles_descriptions
"""


@pytest.fixture(autouse=True)
def _ownership_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic ownership: the contract is never read from GitHub in tests."""
    from alexios_hermes_control_plane.services import ownership, write_ownership

    async def load(settings: object) -> ownership.Ownership:
        return ownership.parse_ownership(UNOWNED_CONTENT_CONTRACT)

    monkeypatch.setattr(write_ownership, "load_contract", load)


@pytest.fixture(autouse=True)
def _fresh_breakers() -> Iterator[None]:
    """Circuit breakers are per process: no state leaks between tests."""
    from alexios_hermes_control_plane.services import inference

    inference.reset_breakers()
    yield
    inference.reset_breakers()
