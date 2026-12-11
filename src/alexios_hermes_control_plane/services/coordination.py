"""Cross-engine coordination: what the sibling engines published about the URLs they own.

Verified interfaces (read-only, public raw files on the repositories' main branch):

* aeo-optimization `data/coord/<domain>.json`, schema `portfolio-coord/1`:
  `{schema, repo, domain, updated: YYYY-MM-DD, keep_days, claims: [{kind, url, day, detail, ...}]}`.
  aeo rewrites it daily; a file that is missing, invalid, for another domain or older than
  COORDINATION_STALE_DAYS makes the site's state UNKNOWN.
* amazon-optimization (ACE) `data/evidence/leases/ace.json`:
  `{engine, updated, leases: [{url, until: YYYY-MM-DD, scope: [content|meta|links|index],
  reason}]}`.

Fail closed: an UNKNOWN state blocks Hermes writes on that site, exactly as ACE treats aeo. Unknown
is
never read as "no claims". Results are cached per process for CACHE_SECONDS.
"""

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import canonical_url, site_key

SCHEMA = "portfolio-coord/1"
RAW = "https://raw.githubusercontent.com/{repo}/main/{path}"
CACHE_SECONDS = 300
META_DETAILS = frozenset({"meta_trim"})
# What a Hermes mutation touches, in the shared lease vocabulary.
FIELD_SCOPES = {"TITLE": frozenset({"meta", "content"}), "CONTENT": frozenset({"content", "links"})}


@dataclass(frozen=True)
class Claim:
    engine: str
    canonical_url: str
    scopes: frozenset[str]
    until: str
    reason: str


@dataclass
class SourceState:
    engine: str
    ok: bool
    reason: str
    claims: list[Claim] = field(default_factory=list)


@dataclass(frozen=True)
class Decision:
    blocked: bool
    reason: str
    sources: tuple[dict[str, Any], ...]


_cache: dict[str, tuple[float, SourceState]] = {}


def _today() -> date:
    return datetime.now(UTC).date()


async def _fetch_json(url: str, token: str | None) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = await shared_client("coordination", timeout=20.0).get(url, headers=headers)
    except httpx.HTTPError as exc:
        return 0, f"{type(exc).__name__}"
    if response.status_code != 200:
        return response.status_code, None
    try:
        return 200, response.json()
    except ValueError:
        return 200, None


def parse_aeo(doc: Any, domain: str, today: date, stale_days: int, edit_days: int) -> SourceState:
    if not isinstance(doc, dict):
        return SourceState("aeo", False, "coordination file is not a JSON object")
    if doc.get("schema") != SCHEMA:
        return SourceState("aeo", False, f"schema is {doc.get('schema')!r}, expected {SCHEMA}")
    if site_key(str(doc.get("domain", ""))) != domain:
        return SourceState("aeo", False, "coordination file is for another domain")
    try:
        updated = date.fromisoformat(str(doc.get("updated", ""))[:10])
    except ValueError:
        return SourceState("aeo", False, "coordination file has no valid `updated` day")
    if (today - updated).days > stale_days:
        return SourceState("aeo", False, f"coordination file is stale (updated {updated})")
    claims_raw = doc.get("claims")
    if not isinstance(claims_raw, list):
        return SourceState("aeo", False, "coordination file has no claims list")
    since = today - timedelta(days=edit_days)
    claims: list[Claim] = []
    for item in claims_raw:
        if not isinstance(item, dict) or item.get("kind") != "edit" or not item.get("url"):
            continue
        try:
            day = date.fromisoformat(str(item.get("day", ""))[:10])
            url = canonical_url(str(item["url"]))
        except ValueError:
            continue
        if day < since:
            continue
        scopes = (
            frozenset({"meta"})
            if item.get("detail") in META_DETAILS
            else frozenset({"content", "links"})
        )
        until = (day + timedelta(days=edit_days)).isoformat()
        claims.append(Claim("aeo", url, scopes, until, f"aeo edit {day} ({item.get('detail')})"))
    return SourceState("aeo", True, "ok", claims)


def parse_ace(doc: Any, today: date) -> SourceState:
    if not isinstance(doc, dict) or not isinstance(doc.get("leases"), list):
        return SourceState("ace", False, "lease file is not {engine, updated, leases: [...]}")
    claims: list[Claim] = []
    for item in doc["leases"]:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        try:
            until = date.fromisoformat(str(item.get("until", ""))[:10])
            url = canonical_url(str(item["url"]))
        except ValueError:
            continue
        if until < today:
            continue
        raw_scope = item.get("scope")
        scopes = (
            frozenset(str(s) for s in raw_scope) if isinstance(raw_scope, list) else frozenset()
        )
        claims.append(
            Claim(
                "ace",
                url,
                scopes or frozenset({"content"}),
                until.isoformat(),
                str(item.get("reason") or "ace lease"),
            )
        )
    return SourceState("ace", True, "ok", claims)


async def _aeo_state(settings: Settings, domain: str, today: date) -> SourceState:
    cache_key = f"aeo:{domain}:{today}"
    cached = _cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    url = RAW.format(repo=settings.coordination_aeo_repo, path=f"data/coord/{domain}.json")
    status, doc = await _fetch_json(url, settings.coordination_token)
    if status != 200 or doc is None:
        state = SourceState("aeo", False, f"coordination file unreadable (HTTP {status})")
    else:
        state = parse_aeo(
            doc, domain, today, settings.coordination_stale_days, settings.coordination_edit_days
        )
    _cache[cache_key] = (time.monotonic(), state)
    return state


async def _ace_state(settings: Settings, today: date) -> SourceState:
    cache_key = f"ace:{today}"
    cached = _cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    url = RAW.format(repo=settings.coordination_ace_repo, path="data/evidence/leases/ace.json")
    status, doc = await _fetch_json(url, settings.coordination_token)
    if status != 200 or doc is None:
        state = SourceState("ace", False, f"lease file unreadable (HTTP {status})")
    else:
        state = parse_ace(doc, today)
    _cache[cache_key] = (time.monotonic(), state)
    return state


def decide(target_url: str, mutation_type: str, states: list[SourceState]) -> Decision:
    """Blocked when any source is unknown, or any claim on the URL overlaps the mutation's scope."""
    target = canonical_url(target_url)
    wanted = FIELD_SCOPES.get(mutation_type, frozenset({"content", "meta", "links"}))
    summary = tuple(
        {"engine": s.engine, "ok": s.ok, "reason": s.reason, "claims": len(s.claims)}
        for s in states
    )
    for state in states:
        if not state.ok:
            return Decision(True, f"COORDINATION_UNKNOWN: {state.engine}: {state.reason}", summary)
    for state in states:
        for claim in state.claims:
            if claim.canonical_url == target and claim.scopes & wanted:
                return Decision(
                    True,
                    f"LEASED_BY_{claim.engine.upper()} until {claim.until}: {claim.reason}",
                    summary,
                )
    return Decision(False, "NO_OVERLAPPING_CLAIM", summary)


async def check(settings: Settings, target_url: str, mutation_type: str) -> Decision:
    if not settings.coordination_enabled:
        return Decision(False, "COORDINATION_DISABLED", ())
    domain = site_key(target_url)
    today = _today()
    states = [await _aeo_state(settings, domain, today), await _ace_state(settings, today)]
    return decide(target_url, mutation_type, states)


def describe(decision: Decision) -> dict[str, Any]:
    return {
        "blocked": decision.blocked,
        "reason": decision.reason,
        "sources": json.loads(json.dumps(decision.sources)),
    }
