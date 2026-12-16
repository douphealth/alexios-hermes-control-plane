"""Cross-engine coordination: what the sibling engines published about the URLs they own.

Verified interfaces (read-only, public raw files on the repositories' main branch):

* aeo-optimization `data/coord/<domain>.json`, schema `portfolio-coord/1`:
  `{schema, repo, domain, updated: YYYY-MM-DD, keep_days, claims: [{kind, url, day, detail, ...}]}`.
  aeo rewrites it daily; a file that is missing, invalid, for another domain or older than
  COORDINATION_STALE_DAYS makes the site's state UNKNOWN.
* amazon-optimization (ACE) `data/evidence/leases/ace.json`:
  `{engine, updated, leases: [{url, until: YYYY-MM-DD, scope: [content|meta|links|index],
  reason}]}`.

  A lease without a scope covers every scope (the contract's default).
* aeo-optimization `leases: [{kind, url?, post_id?, engine, expires}]` in the same coord file: a
  claim on an address aeo is about to act on, honoured until it expires (kind `edit` only).
* amazon-optimization ACE lock store, branch `ace-locks`, `locks/<host>/<sha1(norm_url)[:20]>.json`
  `{url, fence, holders: [{engine, scopes, token, expires}]}` (ace/locks.py), read through the
  GitHub contents API (404 = no record = no holder). Hermes reads it; it does not take ACE locks.

Claims are blocking signals, never ownership: the reservation and the final write boundary read
them fresh (no process cache); the AXIOM lock (services/change_control.py) is what grants a write.
Fail closed: an UNKNOWN state blocks Hermes writes on that site, exactly as ACE treats aeo. Unknown
is
never read as "no claims". Results are cached per process for CACHE_SECONDS.
"""

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import canonical_url, site_key

SCHEMA = "portfolio-coord/1"
RAW = "https://raw.githubusercontent.com/{repo}/main/{path}"
CACHE_SECONDS = 300
META_DETAILS = frozenset({"meta_trim"})
# What a Hermes mutation touches, in the shared lease vocabulary.
ALL_SCOPES = frozenset({"content", "meta", "links", "index"})
CONTENTS = "https://api.github.com/repos/{repo}/contents/{path}?ref={ref}"
ACE_LOCK_BRANCH = "ace-locks"
FIELD_SCOPES = {"TITLE": frozenset({"meta", "content"}), "CONTENT": frozenset({"content", "links"})}


@dataclass(frozen=True)
class Claim:
    engine: str
    canonical_url: str
    scopes: frozenset[str]
    until: str
    reason: str
    post_id: str | None = None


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
        if not isinstance(item, dict) or item.get("kind") != "edit":
            continue
        post_id = str(item.get("post_id") or "").strip() or None
        if not item.get("url") and not post_id:
            continue
        try:
            day = date.fromisoformat(str(item.get("day", ""))[:10])
            url = canonical_url(str(item["url"])) if item.get("url") else ""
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
        claims.append(
            Claim("aeo", url, scopes, until, f"aeo edit {day} ({item.get('detail')})", post_id)
        )
    claims.extend(
        parse_aeo_leases(doc.get("leases"), datetime.combine(today, datetime.min.time(), UTC))
    )
    return SourceState("aeo", True, "ok", claims)


def _instant(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_aeo_leases(rows: Any, now: datetime) -> list[Claim]:
    """aeo's pre-action leases (kind `edit`), honoured until they expire; a lease without a valid
    expiry is honoured (fail closed)."""
    claims: list[Claim] = []
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict) or item.get("kind") != "edit":
            continue
        post_id = str(item.get("post_id") or "").strip() or None
        try:
            url = canonical_url(str(item["url"])) if item.get("url") else ""
        except ValueError:
            continue
        if not url and not post_id:
            continue
        expires = _instant(item.get("expires"))
        if expires is not None and expires <= now:
            continue
        until = expires.isoformat() if expires else "unknown"
        engine = str(item.get("engine") or "aeo")
        claims.append(Claim("aeo", url, ALL_SCOPES, until, f"{engine} edit lease", post_id))
    return claims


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
                scopes or ALL_SCOPES,  # the contract: no scope = every scope
                until.isoformat(),
                str(item.get("reason") or "ace lease"),
            )
        )
    return SourceState("ace", True, "ok", claims)


def ace_norm_url(url: str) -> str:
    """ACE's join key (ace/config.py norm_url): host without www, path without trailing slash."""
    parts = urlsplit(url.strip())
    return f"{parts.netloc.lower().removeprefix('www.')}{parts.path.rstrip('/')}"


def ace_lock_key(url: str) -> str:
    normalised = ace_norm_url(url)
    digest = hashlib.sha1(normalised.encode(), usedforsecurity=False).hexdigest()[:20]
    return f"{normalised.split('/', 1)[0]}/{digest}.json"


def parse_ace_lock(record: Any, target: str, now: datetime) -> SourceState:
    if not isinstance(record, dict) or not isinstance(record.get("holders"), list):
        return SourceState("ace-locks", False, "lock record is not {url, fence, holders: [...]}")
    claims: list[Claim] = []
    for holder in record["holders"]:
        if not isinstance(holder, dict):
            continue
        expires = _instant(holder.get("expires"))
        if expires is not None and expires <= now:
            continue
        raw_scopes = holder.get("scopes")
        scopes = frozenset(str(x) for x in raw_scopes) if isinstance(raw_scopes, list) else None
        claims.append(
            Claim(
                "ace-locks",
                canonical_url(target),
                scopes or ALL_SCOPES,
                expires.isoformat() if expires else "unknown",
                f"{holder.get('engine') or 'engine'} holds token {holder.get('token')}",
            )
        )
    return SourceState("ace-locks", True, "ok", claims)


async def _ace_lock_state(settings: Settings, target_url: str) -> SourceState:
    url = CONTENTS.format(
        repo=settings.coordination_ace_repo,
        path=f"locks/{ace_lock_key(target_url)}",
        ref=ACE_LOCK_BRANCH,
    )
    status, doc = await _fetch_json(url, settings.coordination_token)
    if status == 404:
        return SourceState("ace-locks", True, "no lock record for the URL")
    if status != 200 or not isinstance(doc, dict) or doc.get("encoding") != "base64":
        return SourceState("ace-locks", False, f"lock record unreadable (HTTP {status})")
    try:
        record = json.loads(base64.b64decode(str(doc.get("content", ""))))
    except (ValueError, TypeError):
        return SourceState("ace-locks", False, "lock record is not valid JSON")
    return parse_ace_lock(record, target_url, datetime.now(UTC))


async def _aeo_state(
    settings: Settings, domain: str, today: date, fresh: bool = False
) -> SourceState:
    cache_key = f"aeo:{domain}:{today}"
    cached = _cache.get(cache_key)
    if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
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


async def _ace_state(settings: Settings, today: date, fresh: bool = False) -> SourceState:
    cache_key = f"ace:{today}"
    cached = _cache.get(cache_key)
    if cached and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    url = RAW.format(repo=settings.coordination_ace_repo, path="data/evidence/leases/ace.json")
    status, doc = await _fetch_json(url, settings.coordination_token)
    if status != 200 or doc is None:
        state = SourceState("ace", False, f"lease file unreadable (HTTP {status})")
    else:
        state = parse_ace(doc, today)
    _cache[cache_key] = (time.monotonic(), state)
    return state


def decide(
    target_url: str,
    mutation_type: str,
    states: list[SourceState],
    post_id: int | str | None = None,
) -> Decision:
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
            same = claim.canonical_url == target or (
                post_id is not None and claim.post_id is not None and claim.post_id == str(post_id)
            )
            if same and claim.scopes & wanted:
                return Decision(
                    True,
                    f"LEASED_BY_{claim.engine.upper()} until {claim.until}: {claim.reason}",
                    summary,
                )
    return Decision(False, "NO_OVERLAPPING_CLAIM", summary)


async def check(
    settings: Settings,
    target_url: str,
    mutation_type: str,
    *,
    post_id: int | None = None,
    fresh: bool = True,
) -> Decision:
    """Fresh by default: a write decision never relies on a cached claim set."""
    if not settings.coordination_enabled:
        return Decision(False, "COORDINATION_DISABLED", ())
    domain = site_key(target_url)
    today = _today()
    states = [
        await _aeo_state(settings, domain, today, fresh),
        await _ace_state(settings, today, fresh),
        await _ace_lock_state(settings, target_url),
    ]
    return decide(target_url, mutation_type, states, post_id)


def describe(decision: Decision) -> dict[str, Any]:
    return {
        "blocked": decision.blocked,
        "reason": decision.reason,
        "sources": json.loads(json.dumps(decision.sources)),
    }
