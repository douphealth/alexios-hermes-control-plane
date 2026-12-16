"""Backup and restore drill for the ledger, with the commands RUNBOOK section 6 and ROLLBACK
section 3 document: `pg_dump -Fc`, then `pg_restore` into an empty database, then `ahcp-migrate`.

Usage: python scripts/backup_restore_check.py <server dsn>

The server DSN names any database on a disposable server (for example the test server); the drill
creates `ahcp_restore_e2e_src` (labelled fixture rows from scripts/console_e2e_seed.py) and
`ahcp_restore_e2e_dst`, and drops both at the end. It checks that every table restores with the same
row count and content digest, that migrations report nothing pending on the restored copy, and
that the application reads the restored ledger. Prints PASS/FAIL lines; exits non-zero on failure.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[1]
SRC, DST = "ahcp_restore_e2e_src", "ahcp_restore_e2e_dst"
FAILURES: list[str] = []


def check(ok: bool, message: str) -> None:
    print(("PASS " if ok else "FAIL ") + message, flush=True)
    if not ok:
        FAILURES.append(message)


def with_db(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{name}"))


async def table_digests(dsn: str) -> dict[str, tuple[int, str]]:
    conn = await asyncpg.connect(dsn)
    try:
        tables = [
            r["tablename"]
            for r in await conn.fetch(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
            )
        ]
        digests: dict[str, tuple[int, str]] = {}
        for table in tables:
            row = await conn.fetchrow(
                "SELECT count(*) AS n,"
                " md5(coalesce(string_agg(t::text, $$|$$ ORDER BY t::text), $$$$)) AS digest"
                f' FROM public."{table}" t'
            )
            digests[table] = (row["n"], row["digest"])
        return digests
    finally:
        await conn.close()


async def recreate(server: str, name: str) -> None:
    conn = await asyncpg.connect(server)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


async def drop(server: str, name: str) -> None:
    conn = await asyncpg.connect(server)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
    finally:
        await conn.close()


def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True, **kwargs)  # type: ignore[call-overload]


def pg_dump(dsn: str, path: Path) -> subprocess.CompletedProcess[bytes]:
    with path.open("wb") as out:
        return subprocess.run(["pg_dump", "-Fc", "-d", dsn], stdout=out, check=False)


async def main(server: str) -> None:
    src, dst = with_db(server, SRC), with_db(server, DST)
    seeded = run([sys.executable, str(ROOT / "scripts/console_e2e_seed.py"), src])
    check(seeded.returncode == 0, "source ledger built from migrations and filled with fixtures")
    if seeded.returncode:
        print(seeded.stderr[-2000:])
        return
    before = await table_digests(src)
    check(
        sum(n for n, _ in before.values()) > 0,
        f"{len(before)} tables, {sum(n for n, _ in before.values())} rows to back up",
    )

    with tempfile.TemporaryDirectory() as tmp:
        dump = Path(tmp) / "ahcp.dump"
        dumped = pg_dump(src, dump)
        check(
            dumped.returncode == 0 and dump.stat().st_size > 0,
            f"pg_dump -Fc ({dump.stat().st_size} bytes)",
        )
        await recreate(server, DST)
        restored = run(["pg_restore", "--no-owner", "-d", dst, str(dump)])
        check(
            restored.returncode == 0,
            "pg_restore into an empty database"
            + (f": {restored.stderr[-500:]}" if restored.returncode else ""),
        )

    env = {**os.environ, "DATABASE_URL": dst}
    migrated = run(
        [
            sys.executable,
            "-c",
            "from alexios_hermes_control_plane.db import run_migrations; run_migrations()",
        ],
        env=env,
    )
    check(
        migrated.returncode == 0 and "none pending" in migrated.stdout,
        "ahcp-migrate on the restored copy: checksums match, none pending",
    )

    after = await table_digests(dst)
    check(set(after) == set(before), "same tables after restore")
    differing = sorted(t for t in before if after.get(t) != before[t])
    check(
        not differing,
        "every table has the same row count and content digest"
        + (f" (differs: {differing})" if differing else ""),
    )

    probe = run(
        [
            sys.executable,
            "-c",
            "import asyncio, json; from alexios_hermes_control_plane.services import learning;"
            "r = asyncio.run(learning.report()); print(json.dumps(sorted(r)))",
        ],
        env=env,
    )
    check(
        probe.returncode == 0,
        "the application reads the restored ledger (learning report)"
        + (f": {probe.stderr[-500:]}" if probe.returncode else ""),
    )


async def cleanup(server: str) -> None:
    for name in (SRC, DST):
        await drop(server, name)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    try:
        asyncio.run(main(sys.argv[1]))
    finally:
        asyncio.run(cleanup(sys.argv[1]))
    print("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILED")
    raise SystemExit(1 if FAILURES else 0)
