"""One normalized edit history across the portfolio's engines: what any engine changed, where, when.

This is the one place other code reads to know what a sibling engine wrote to a WordPress site.
Every source is a file the engine commits to its public repository (read-only, bounded, cached,
fail-soft per source); each was verified on main on 2026-12-14:

* ACE (amazon-optimization) `data/edits.csv`, ace/ledger.py: append-only, one row per change the
  engine made to a live page: `date,site,url,post_id,change,asins,run,detail`. kind = `change`.
* AEO Engine (aeo-optimization) `data/fixes/<domain>.json`, aeo/modules/fixer.py: a JSON list of
  fix records `{date, url, fix, result, post_id?, target?, at?, ...}`. A record is a WordPress
  write when `result` is one of the engine's own OWN_EDIT_RESULTS (aeo/coord.py: saved, live,
  unverified, unconfirmed); `skipped` and the rest changed nothing. kind = `fix`; `url` is the
  post that was saved (`target` is where an added link points). The write journal
  (data/journal/<day>-<run>.jsonl) was checked and not used: it names the WordPress object type
  and op (posts/save), not the write kind, and its file names cannot be listed without the API.
* Index Engine (index-engine) `data/coord/<domain>.json`, schema portfolio-coord/1
  (engine/portfolio_coord.py; the same schema Hermes reads from aeo in services/coordination.py):
  claims of kind `edit` `{url, day, post_id?, detail}`; kind = `detail`. Its coord-publish
  workflow exists but no file was on main on 2026-12-14 (404): reported as "not published".

Each write kind maps to its ownership scope through the `writes:` map of the AEO Engine's
contracts/ownership.yaml (services/ownership.py; the Index Engine's repository is read from its
`engines:` entry). A kind the map does not list keeps scope None: ACE's change kinds (box_added,
claims_rewritten, ...) are not in it today, and Hermes does not guess them.
"""

import asyncio
import csv
import io
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services import repo_files
from alexios_hermes_control_plane.services.coordination import SCHEMA as COORD_SCHEMA
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key
from alexios_hermes_control_plane.services.ownership import PATH as OWNERSHIP_PATH
from alexios_hermes_control_plane.services.ownership import (
    Ownership,
    OwnershipError,
    parse_ownership,
)
from alexios_hermes_control_plane.services.repo_files import ExportTooLarge

logger = logging.getLogger(__name__)
CONCURRENCY = 6
CACHE_SECONDS = 600
ACE_EDITS_PATH = "data/edits.csv"
ACE_EDITS_MAX_BYTES = 12_000_000  # append-only; 484 KB after 16 days on 2026-12-14
AEO_FIXES_PATH = "data/fixes/{site}.json"
INDEX_COORD_PATH = "data/coord/{site}.json"
INDEX_ENGINE_REPO = "douphealth/index-engine"  # used when ownership.yaml cannot be read
AEO_EDIT_RESULTS = frozenset({"saved", "live", "unverified", "unconfirmed"})
MAX_EDITS = 20_000

_cache: repo_files.Cache = {}


@dataclass(frozen=True)
class EngineEdit:
    engine: str
    site: str
    url: str
    kind: str
    scope: str | None
    on: date
    ref: str


@dataclass(frozen=True)
class SourceRead:
    engine: str
    path: str
    status: str  # read | not_published | failed
    edits: int = 0
    detail: str = ""


@dataclass(frozen=True)
class EditLog:
    edits: list[EngineEdit] = field(default_factory=list)
    sources: list[SourceRead] = field(default_factory=list)
    ownership_version: int | None = None

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "engine": s.engine,
                "path": s.path,
                "status": s.status,
                "edits": s.edits,
                "detail": s.detail,
            }
            for s in self.sources
        ]


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def parse_ace_edits(
    body: bytes, sites: set[str], since: date, owners: Ownership | None
) -> list[EngineEdit]:
    edits: list[EngineEdit] = []
    for row in csv.DictReader(io.StringIO(body.decode("utf-8", "replace"))):
        site = site_key(str(row.get("site") or ""))
        day = _day(row.get("date"))
        kind = str(row.get("change") or "").strip()
        url = str(row.get("url") or "").strip()
        post = str(row.get("post_id") or "").strip()
        run = str(row.get("run") or "").strip()[:40]
        if site not in sites or day is None or day < since or not kind or not (url or post):
            continue
        edits.append(
            EngineEdit(
                "ace",
                site,
                url[:500],
                kind[:60],
                owners.scope_of(kind) if owners else None,
                day,
                f"ace:{ACE_EDITS_PATH}:{day}:{run}:{post or url[:200]}:{kind[:60]}",
            )
        )
    return edits


def parse_aeo_fixes(
    doc: Any, site: str, since: date, owners: Ownership | None
) -> list[EngineEdit] | None:
    """None when the file is not a JSON list (unusable, not "no edits")."""
    if not isinstance(doc, list):
        return None
    edits: list[EngineEdit] = []
    for record in doc:
        if not isinstance(record, dict) or record.get("result") not in AEO_EDIT_RESULTS:
            continue
        day = _day(record.get("date"))
        kind = str(record.get("fix") or "").strip()
        url = str(record.get("url") or "").strip()
        post = str(record.get("post_id") or "").strip()
        if day is None or day < since or not kind or not (url or post):
            continue
        at = str(record.get("at") or day.isoformat())[:25]
        target = str(record.get("target") or "").strip()[:200]
        edits.append(
            EngineEdit(
                "aeo",
                site,
                url[:500],
                kind[:60],
                owners.scope_of(kind) if owners else None,
                day,
                f"aeo:data/fixes/{site}.json:{kind[:60]}:{post or url[:200]}@{at}"
                + (f">{target}" if target else ""),
            )
        )
    return edits


def parse_coord_edits(
    doc: Any, site: str, since: date, owners: Ownership | None, engine: str
) -> list[EngineEdit] | None:
    """`edit` claims of a portfolio-coord/1 file for `site`; None when the file is not one."""
    if not isinstance(doc, dict) or doc.get("schema") != COORD_SCHEMA:
        return None
    if site_key(str(doc.get("domain") or "")) != site or not isinstance(doc.get("claims"), list):
        return None
    edits: list[EngineEdit] = []
    for claim in doc["claims"]:
        if not isinstance(claim, dict) or claim.get("kind") != "edit":
            continue
        day = _day(claim.get("day"))
        kind = str(claim.get("detail") or "edit").strip()
        url = str(claim.get("url") or "").strip()
        post = str(claim.get("post_id") or "").strip()
        if day is None or day < since or not (url or post):
            continue
        edits.append(
            EngineEdit(
                engine,
                site,
                url[:500],
                kind[:60],
                owners.scope_of(kind) if owners else None,
                day,
                f"{engine}:data/coord/{site}.json:{day}:{post or url[:200]}:{kind[:60]}",
            )
        )
    return edits


async def _read(
    client: httpx.AsyncClient, repo: str, path: str, token: str | None, max_bytes: int
) -> tuple[int, bytes | None, str]:
    """(status, body, error) for one committed file; status 0 with an error on failure."""
    try:
        status, body = await repo_files.fetch_bounded(
            client,
            repo_files.raw_url(repo, path),
            token,
            cache=_cache,
            max_bytes=max_bytes,
            cache_seconds=CACHE_SECONDS,
        )
    except (httpx.HTTPError, ExportTooLarge, ValueError) as exc:
        return 0, None, f"{type(exc).__name__}: {str(exc)[:160]}"
    return status, body, "" if status in (200, 404) else f"HTTP {status}"


def _json(body: bytes | None) -> Any:
    try:
        return json.loads(body or b"")
    except ValueError:
        return None


async def load_edit_log(settings: Settings, sites: list[str], since: date) -> EditLog:
    """Every engine's edits on `sites` since `since` (inclusive), newest first, and the reads."""
    names = sorted({site_key(s) for s in sites} - {""})
    wanted = set(names)
    client = shared_client("engine-logs", timeout=30.0)
    gate = asyncio.Semaphore(CONCURRENCY)
    token = settings.coordination_token

    async def read(repo: str, path: str, max_bytes: int) -> tuple[int, bytes | None, str]:
        async with gate:
            return await _read(client, repo, path, token, max_bytes)

    sources: list[SourceRead] = []
    owners: Ownership | None = None
    status, body, error = await read(settings.aeo_engine_repo, OWNERSHIP_PATH, repo_files.MAX_BYTES)
    if status == 200:
        try:
            owners = parse_ownership((body or b"").decode("utf-8", "replace"))
        except OwnershipError as exc:
            error = f"refused: {str(exc)[:160]}"
    sources.append(
        SourceRead(
            "aeo",
            OWNERSHIP_PATH,
            "read" if owners else "failed",
            detail=error or ("" if owners else f"HTTP {status}"),
        )
    )
    index_repo = (owners.repo_of("index-engine") if owners else None) or INDEX_ENGINE_REPO

    jobs: list[tuple[str, str, str, str | None]] = [
        ("ace", settings.coordination_ace_repo, ACE_EDITS_PATH, None)
    ]
    for name in names:
        jobs.append(("aeo", settings.aeo_engine_repo, AEO_FIXES_PATH.format(site=name), name))
        jobs.append(("index-engine", index_repo, INDEX_COORD_PATH.format(site=name), name))
    results = await asyncio.gather(
        *(
            read(repo, path, ACE_EDITS_MAX_BYTES if engine == "ace" else repo_files.MAX_BYTES)
            for engine, repo, path, _ in jobs
        )
    )
    edits: list[EngineEdit] = []
    for (engine, _repo, path, job_site), (status, body, error) in zip(jobs, results, strict=True):
        if error:
            sources.append(SourceRead(engine, path, "failed", detail=error))
            continue
        if status == 404:
            sources.append(SourceRead(engine, path, "not_published"))
            continue
        found: list[EngineEdit] | None
        if engine == "ace":
            found = parse_ace_edits(body or b"", wanted, since, owners)
        elif engine == "aeo" and job_site:
            found = parse_aeo_fixes(_json(body), job_site, since, owners)
        elif job_site:
            found = parse_coord_edits(_json(body), job_site, since, owners, engine)
        else:
            found = None
        if found is None:
            sources.append(SourceRead(engine, path, "failed", detail="unexpected file shape"))
            continue
        sources.append(SourceRead(engine, path, "read", edits=len(found)))
        edits.extend(found)
    unique = {(e.engine, e.ref, e.url): e for e in edits}
    ordered = sorted(
        unique.values(), key=lambda e: (e.on, e.engine, e.site, e.url, e.ref), reverse=True
    )
    return EditLog(ordered[:MAX_EDITS], sources, owners.version if owners else None)


async def load_edits(settings: Settings, sites: list[str], since: date) -> list[EngineEdit]:
    """Every engine's edits on `sites` from `since`, newest first. Which sources were read (and
    which failed or publish nothing) is logged; load_edit_log returns it."""
    started = time.monotonic()
    log = await load_edit_log(settings, sites, since)
    summary = ", ".join(f"{s.engine}:{s.path}={s.status}" for s in log.sources)
    logger.info(
        "engine edits: %d from %s (%d ms)",
        len(log.edits),
        summary,
        int((time.monotonic() - started) * 1000),
    )
    return log.edits
