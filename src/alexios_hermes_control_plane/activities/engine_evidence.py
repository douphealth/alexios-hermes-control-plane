"""Read-only evidence from the AEO Engine's committed data (douphealth/aeo-optimization, public).

Hermes ingests what the AEO Engine already measured instead of measuring it again. Every file below
was verified on main (2026-12-14) against docs/engine-contracts.md, the code that writes it and a
committed sample:
  data/geo/<domain>.json        "ai_visibility" (C11.B; aeo/modules/geo.py, geo file version 1):
                                status measured|too_few|missing, period/prior, sessions,
                                prior_sessions, by_source, pages [{url, sessions, sources,
                                google_index, answer_first, crawlers_ok, ...}], eligible, bing_ai,
                                losses + losses_status evaluated|held|not_evaluable|missing
                                                                       -> kind ai_visibility
  data/actions.json             the owner queue, a JSON list; open rows carry priority P1-P4,
                                value, unit, confidence, executor (C11.A), execution, risk, state
                                (C26.A), freshness (C32.E); ordered here as aeo/priority.py sort_key
                                orders it (C31.E)                     -> kind engine_actions
  data/impact/<domain>.json     "works" and "works_history" (C14.W; impact.what_works)
                                                                       -> kind engine_impact
  data/revenue/<domain>.json    revenue per organic visit (C9; aeo/modules/revenue.py)
                                                                       -> kind engine_revenue
  data/recovery/<domain>.json   the indexation recovery cohort and its tracking (C30.A, C32.C;
                                aeo/recovery.py track): rows [{url, rank, value, diagnosis,
                                cause}], tracking {key: {url, first_live, baseline, checks}}
                                (written only for sites under 50% indexed: 404 elsewhere)
                                                                       -> kind engine_recovery
  contracts/ownership.yaml      the ownership matrix (C29.B, C32.B), version 3; an unknown
                                version is refused (services/ownership.py)
                                                                       -> kind engine_ownership
Not read, because it could not be verified: data/answer-intel/<domain>.json (C20.B). Its path and
keys are in the contract and aeo/modules/answer_intel.py, but no engine key is set in production,
so the step writes no file ("no fresh answers") and there is no committed sample to check against.

Rules: payloads are compact (bounded top-N) and keep provenance (path, the file's own `updated`
day, schema/version); `stale` is set past ENGINE_EVIDENCE_STALE_DAYS plus the file's cadence;
`comparable` says whether a prior period exists; missing data stays null or "missing", never 0.
One absent or unusable file degrades only its own kind, with a note. Nothing is written anywhere.
"""

import asyncio
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services import repo_files
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key
from alexios_hermes_control_plane.services.ownership import PATH as OWNERSHIP_PATH
from alexios_hermes_control_plane.services.ownership import (
    Ownership,
    OwnershipError,
    parse_ownership,
)
from alexios_hermes_control_plane.services.repo_files import ExportTooLarge

SOURCE = "aeo_engine"
CONCURRENCY = 6
MAX_BYTES = repo_files.MAX_BYTES
ACTIONS_MAX_BYTES = 6_000_000  # the whole owner queue in one file (606 KB on 2026-12-14)
ACTIONS_PATH = "data/actions.json"
SITE_FILES: dict[str, str] = {
    "ai_visibility": "data/geo/{site}.json",
    "engine_impact": "data/impact/{site}.json",
    "engine_revenue": "data/revenue/{site}.json",
    "engine_recovery": "data/recovery/{site}.json",
}
# Days between two writes of each file by the AEO Engine (impact runs on Mondays).
CADENCE_DAYS = {
    "ai_visibility": 1,
    "engine_actions": 1,
    "engine_impact": 7,
    "engine_revenue": 1,
    "engine_recovery": 1,
}
KINDS = (*CADENCE_DAYS, "engine_ownership")
PAGE_ROWS = 20
SOURCE_ROWS = 10
LOSS_ROWS = 10
ACTION_ROWS = 10
RECOVERY_ROWS = 10
TRACKING_ROWS = 20
IMPACT_KINDS = 20
VIS_STATUS = frozenset({"measured", "too_few", "missing"})
LOSS_STATUS = ("evaluated", "held", "not_evaluable", "missing")  # aeo/site.py LOSS_STATUS
REVENUE_STATUS = frozenset({"measured", "not_tracked", "owner_set", "no_ga4", "missing"})
# aeo/priority.py (C31.E, C32.E): the engine's own order of its open rows.
UNIT_RANK = {"clicks/28d": 0, "ai_sessions/28d": 1, "pages": 2}
CONF_WEIGHT = {"high": 1.0, "medium": 0.6, "low": 0.35}
RISK_WEIGHT = {"low": 1.0, "medium": 0.7, "high": 0.35}
CRITICAL_SOURCES = frozenset(
    {
        "index:site_suppression",
        "index:crawl_dropped",
        "triage:server_error",
        "regression:noindex",
        "regression:canonical",
        "regression:robots",
    }
)
_PRIORITY = re.compile(r"P[1-4]")

_cache: repo_files.Cache = {}


class Unusable(ValueError):
    """The file was read but does not hold what the contract promises."""


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _int(value: object) -> int | None:
    number = _num(value)
    return None if number is None else int(number)


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _text(value: object, limit: int = 200) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _obj(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _norm(url: str) -> str:
    """Host without www and path without trailing slash, lowercase: how the AEO Engine keys URLs."""
    parts = urlsplit(url.strip().lower())
    host = parts.netloc.removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}"


def _period(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    start, end = _day(value.get("start")), _day(value.get("end"))
    if start is None or end is None:
        return None
    return {"start": start.isoformat(), "end": end.isoformat()}


def provenance(
    path: str,
    updated: object,
    schema: str,
    kind: str,
    today: date,
    stale_days: int,
) -> dict[str, Any]:
    """path, the file's own `updated` day, its age and whether it is stale (no day: stale)."""
    day = _day(updated)
    age = None if day is None else (today - day).days
    limit = stale_days + CADENCE_DAYS.get(kind, 1) - 1
    return {
        "path": path,
        "updated": day.isoformat() if day else None,
        "schema": schema,
        "age_days": age,
        "stale": age is None or age > limit,
    }


def ai_visibility_payload(
    doc: Any, path: str, today: date, stale_days: int
) -> tuple[dict[str, Any], str]:
    if not isinstance(doc, dict):
        raise Unusable("geo file is not a JSON object")
    vis = doc.get("ai_visibility")
    if not isinstance(vis, dict) or vis.get("status") not in VIS_STATUS:
        raise Unusable("no ai_visibility block with a known status")
    status = str(vis["status"])
    sessions, prior_sessions = _int(vis.get("sessions")), _int(vis.get("prior_sessions"))
    prior = _period(vis.get("prior"))
    losses = [
        {
            "url": str(row["url"])[:300],
            "prior": _int(row.get("prior")),
            "recent": _int(row.get("recent")),
        }
        for row in _dicts(vis.get("losses"))
        if row.get("url")
    ]
    raw_status = vis.get("losses_status")
    losses_status = (
        raw_status if raw_status in LOSS_STATUS else ("evaluated" if losses else "missing")
    )
    pages = []
    for row in _dicts(vis.get("pages"))[:PAGE_ROWS]:
        if not row.get("url"):
            continue
        answer_first, crawlers_ok = row.get("answer_first"), row.get("crawlers_ok")
        pages.append(
            {
                "url": str(row["url"])[:300],
                "sessions": _int(row.get("sessions")),
                "sources": [str(s)[:40] for s in row.get("sources") or []][:4],
                "google_index": _text(row.get("google_index"), 20),
                "answer_first": answer_first if isinstance(answer_first, bool) else None,
                "crawlers_ok": crawlers_ok if isinstance(crawlers_ok, bool) else None,
                "bing_ai_citations": _int(row.get("bing_ai_citations")),
            }
        )
    eligible = _obj(vis.get("eligible"))
    bing = _obj(vis.get("bing_ai"))
    payload = {
        **provenance(
            path,
            doc.get("updated") or vis.get("updated"),
            f"geo v{doc.get('version')} ai_visibility (C11.B)",
            "ai_visibility",
            today,
            stale_days,
        ),
        "status": status,
        "period": _period(vis.get("period")),
        "prior": prior,
        "sessions": sessions,
        "prior_sessions": prior_sessions,
        "comparable": status == "measured"
        and prior is not None
        and sessions is not None
        and prior_sessions is not None,
        "by_source": [
            {
                "source": str(row.get("source"))[:60],
                "sessions": _int(row.get("sessions")),
                "prior": _int(row.get("prior")),
            }
            for row in _dicts(vis.get("by_source"))[:SOURCE_ROWS]
        ],
        "pages": pages,
        "eligible": {
            key: _int(eligible.get(key))
            for key in ("checked", "eligible", "index_and_crawl", "answer_first")
        },
        "bing_ai": {
            "status": "measured" if bing.get("status") == "measured" else "missing",
            "citations": _int(bing.get("citations")),
        },
        "losses_status": losses_status,
        "losses_reason": _text(vis.get("losses_reason")),
        "losses": losses[:LOSS_ROWS] if losses_status == "evaluated" else [],
    }
    if sessions is None:
        trend = f"AI-assistant sessions {status}"
    else:
        before = "no prior period" if prior_sessions is None else f"prior {prior_sessions}"
        trend = f"{sessions} AI-assistant sessions in 28 days ({status}; {before})"
    blocked = sum(1 for p in pages if p["crawlers_ok"] is False)
    not_first = sum(1 for p in pages if p["answer_first"] is False)
    summary = (
        f"{trend}; {len(pages)} AI landing pages, {blocked} not readable by AI crawlers, "
        f"{not_first} not answer-first; lost landing pages: {losses_status}"
        + (f" ({len(payload['losses'])})" if losses_status == "evaluated" else "")
    )
    return payload, summary


def _critical(row: dict[str, Any]) -> bool:
    if row.get("status") == "done" or row.get("executor") == "info":
        return False
    if row.get("execution") == "MONITOR":
        return False
    return bool(row.get("blocker") or row.get("source") in CRITICAL_SOURCES)


def _rank_value(row: dict[str, Any]) -> float:
    value = _num(row.get("value"))
    if value is None:
        return -1.0
    weighted = value * CONF_WEIGHT.get(str(row.get("confidence") or "low"), 0.35)
    fresh = _num(row.get("freshness"))
    return weighted * RISK_WEIGHT.get(str(row.get("risk")), 0.7) * (1.0 if fresh is None else fresh)


def engine_order(row: dict[str, Any]) -> tuple[Any, ...]:
    """aeo/priority.py sort_key: critical rows, P1-P4, index evidence, unit, valued before
    unvalued, the risk-discounted weighted value, the cheaper measured handler, date added, id."""
    level = str(row.get("priority") or "")
    added, ident = str(row.get("added") or ""), _num(row.get("id")) or 0.0
    if not _PRIORITY.fullmatch(level):
        return (9, 9, -(_num(row.get("impact")) or 0.0), added, ident)
    cost = _num(row.get("cost_seconds"))
    unit = row.get("unit")
    return (
        0 if _critical(row) else 1,
        int(level[1]),
        0 if row.get("index_evidence") else 1,
        UNIT_RANK.get(str(unit), 3) if unit else 3,
        str(unit or ""),
        _num(row.get("value")) is None,
        -_rank_value(row),
        cost if cost is not None and cost > 0 else float("inf"),
        added,
        ident,
    )


def doable(row: dict[str, Any]) -> bool:
    """aeo/priority.py doable: open, not monitor-only, not held, not a member of a group row."""
    return (
        row.get("status") != "done"
        and row.get("executor") != "info"
        and not row.get("held")
        and not row.get("grouped_into")
    )


def source_scopes(rows: list[dict[str, Any]], owners: Ownership | None) -> dict[str, str]:
    """Sources whose rows the engine runs with a `fix:<kind>` handler, mapped to that kind's scope
    when every such row agrees (the owner's copy of a `links` row has no handler; its siblings run
    `fix:internal_links`)."""
    found: dict[str, set[str]] = {}
    for row in rows:
        handler = str(row.get("handler") or "")
        scope = owners.scope_of(handler[4:]) if owners and handler.startswith("fix:") else None
        if scope and row.get("source"):
            found.setdefault(str(row["source"]), set()).add(scope)
    return {source: next(iter(s)) for source, s in found.items() if len(s) == 1}


def action_scope(
    row: dict[str, Any], owners: Ownership | None, by_source: dict[str, str] | None = None
) -> tuple[str | None, str | None]:
    """(scope, basis): the ownership scope a row's work belongs to. In order: the write kind its
    handler names (`fix:<kind>`, `prepare.<kind>`); its source when that is a write kind or a scope
    the AEO Engine owns (`group:content`); the scope of the same source's fix handler elsewhere in
    the queue; a word of its source or handler that is a one-word scope the AEO Engine owns
    (`entity audit` -> entity). (None, None) when nothing maps: the row stays the AEO Engine's."""
    if owners is None:
        return None, None
    handler = str(row.get("handler") or "")
    source = str(row.get("source") or "")
    aeo_scopes = set(owners.engines["aeo"].owns) if "aeo" in owners.engines else set()
    tried = (
        (handler[4:] if handler.startswith("fix:") else "", "handler"),
        (handler.split(".", 1)[1] if "." in handler else "", "handler"),
        (source, "source"),
        (source.removeprefix("group:"), "source"),
    )
    for candidate, basis in tried:
        if not candidate:
            continue
        if scope := owners.scope_of(candidate):
            return scope, basis
        if candidate in aeo_scopes:
            return candidate, basis
    if by_source and source in by_source:
        return by_source[source], "source's fix handler"
    words = re.split(r"[^a-z0-9]+", f"{source} {handler}".lower())
    hits = sorted({w for w in words if w in aeo_scopes})
    return (hits[0], "source words") if len(hits) == 1 else (None, None)


def actions_updated(rows: list[dict[str, Any]]) -> str | None:
    """actions.json has no `updated` field: its newest `last_seen` is the day the engine last
    refreshed the queue."""
    days = [d for row in rows if (d := _day(row.get("last_seen"))) is not None]
    return max(days).isoformat() if days else None


def actions_payload(
    rows: list[dict[str, Any]],
    site: str,
    updated: str | None,
    owners: Ownership | None,
    today: date,
    stale_days: int,
) -> tuple[dict[str, Any], str] | None:
    by_source = source_scopes(rows, owners)
    mine = [r for r in rows if site_key(str(r.get("site") or "")) == site]
    open_rows = [r for r in mine if r.get("status") != "done"]
    if not mine:
        return None
    ranked = sorted((r for r in open_rows if doable(r)), key=engine_order)
    top = []
    for row in ranked[:ACTION_ROWS]:
        urls = row.get("urls")
        scope, basis = action_scope(row, owners, by_source)
        top.append(
            {
                "id": row.get("id"),
                "priority": _text(row.get("priority"), 4),
                "action": _text(row.get("action")),
                "source": _text(row.get("source"), 60),
                "executor": _text(row.get("executor"), 10),
                "execution": _text(row.get("execution"), 40),
                "state": _text(row.get("state"), 20),
                "value": _num(row.get("value")),
                "unit": _text(row.get("unit"), 20),
                "basis": _text(row.get("basis"), 160),
                "confidence": _text(row.get("confidence"), 10),
                "risk": _text(row.get("risk"), 10),
                "critical": _critical(row),
                "link": _text(row.get("link"), 300),
                "urls": len(urls) if isinstance(urls, list) else None,
                "added": _text(row.get("added"), 10),
                "last_seen": _text(row.get("last_seen"), 10),
                "handler": _text(row.get("handler"), 60),
                "scope": scope,
                "scope_basis": basis,
            }
        )
    by_priority = Counter(str(r.get("priority") or "none") for r in open_rows)
    by_executor = Counter(str(r.get("executor") or "none") for r in open_rows)
    owner_rows = sum(1 for r in open_rows if doable(r) and r.get("executor") == "owner")
    payload = {
        **provenance(
            ACTIONS_PATH, updated, "actions (C11.A, C26.A)", "engine_actions", today, stale_days
        ),
        "comparable": None,
        "open": len(open_rows),
        "awaiting_owner": owner_rows,
        "by_priority": dict(sorted(by_priority.items())),
        "by_executor": dict(sorted(by_executor.items())),
        "top": top,
    }
    head = top[0] if top else None
    lead = f"; first: {head['priority']} {head['action']}"[:180] if head and head["action"] else ""
    summary = (
        f"AEO Engine queue: {len(open_rows)} open actions, {owner_rows} awaiting the owner, "
        f"P1 {by_priority.get('P1', 0)}, P2 {by_priority.get('P2', 0)}{lead}"
    )
    return payload, summary


def impact_payload(
    doc: Any, path: str, owners: Ownership | None, today: date, stale_days: int
) -> tuple[dict[str, Any], str]:
    if not isinstance(doc, dict) or not isinstance(doc.get("works"), dict):
        raise Unusable("impact file has no works map")
    history = _obj(doc.get("works_history"))
    kinds = []
    for kind, row in sorted(doc["works"].items())[:IMPACT_KINDS]:
        if not isinstance(row, dict):
            continue
        primary = str(row.get("primary") or "")
        metric = _obj(row.get(primary))
        past = [h for h in _dicts(history.get(kind)) if _day(h.get("day"))]
        latest_day = _day(past[-1].get("day")) if past else None
        prior = next((h for h in reversed(past) if _day(h.get("day")) != latest_day), None)
        kinds.append(
            {
                "kind": str(kind)[:40],
                "scope": owners.scope_of(str(kind)) if owners else None,
                "verdict": _text(row.get("verdict"), 40),
                "primary": primary[:30] or None,
                "units": _int(row.get("units")),
                "n": _int(metric.get("n")),
                "clusters": _int(metric.get("clusters")),
                "effect_pct": _num(metric.get("effect_pct")),
                "ci95_pct": [_num(x) for x in metric["ci95_pct"][:2]]
                if isinstance(metric.get("ci95_pct"), list)
                else None,
                "switched_off": _text(row.get("switched_off"), 60),
                "prior_verdict": _text(prior.get("verdict"), 40) if prior else None,
                "prior_day": _text(prior.get("day"), 10) if prior else None,
            }
        )
    verdicts = Counter(k["verdict"] or "none" for k in kinds)
    payload = {
        **provenance(
            path, doc.get("updated"), "impact works (C14.W)", "engine_impact", today, stale_days
        ),
        "comparable": any(k["prior_verdict"] is not None for k in kinds),
        "verdicts": dict(sorted(verdicts.items())),
        "kinds": kinds,
    }
    judged = [f"{k['kind']} {k['verdict']}" for k in kinds if k["verdict"] in ("helps", "hurts")]
    summary = (
        f"AEO Engine 'what works' for {len(kinds)} change kinds: "
        + ", ".join(f"{n} {v}" for v, n in sorted(verdicts.items()))
        + (f"; judged: {', '.join(judged)}" if judged else "")
    )
    return payload, summary


def revenue_payload(
    doc: Any, path: str, today: date, stale_days: int
) -> tuple[dict[str, Any], str]:
    if not isinstance(doc, dict) or doc.get("status") not in REVENUE_STATUS:
        raise Unusable("revenue file has no known status")
    organic = doc.get("organic") if isinstance(doc.get("organic"), dict) else None
    value = doc.get("value_per_visit") if isinstance(doc.get("value_per_visit"), dict) else None
    revenue = (
        organic.get("revenue") if organic and isinstance(organic.get("revenue"), dict) else None
    )
    payload = {
        **provenance(path, doc.get("updated"), "revenue (C9)", "engine_revenue", today, stale_days),
        "comparable": None,
        "status": doc["status"],
        "ga4_status": _text(doc.get("ga4_status"), 20),
        "reason": _text(doc.get("reason")),
        "period": _period(doc.get("period")),
        "currency": _text(doc.get("currency"), 8),
        "revenue_per_organic_visit": _num(doc.get("revenue_per_organic_visit")),
        "organic": {
            "sessions": _int(organic.get("sessions")),
            "revenue": {k: _num(v) for k, v in revenue.items()} if revenue else None,
            "ad_impressions": _int(organic.get("ad_impressions")),
        }
        if organic
        else None,
        "value_per_visit": {
            "value": _num(value.get("value")),
            "source": _text(value.get("source"), 20),
            "currency": _text(value.get("currency"), 8),
        }
        if value
        else None,
        "lower_bound": doc.get("lower_bound") if isinstance(doc.get("lower_bound"), bool) else None,
        "excludes": [str(x)[:60] for x in doc.get("excludes") or []][:5],
        "tracking_gaps": [
            str(g.get("key"))[:40] for g in _dicts(doc.get("tracking_gaps")) if g.get("key")
        ][:10],
    }
    rpv = payload["revenue_per_organic_visit"]
    figure = "no measured revenue per organic visit" if rpv is None else f"{rpv} per organic visit"
    summary = (
        f"AEO Engine revenue: status {doc['status']}, {figure}"
        + (f" ({payload['currency']})" if rpv is not None and payload["currency"] else "")
        + (
            f"; tracking gaps: {', '.join(payload['tracking_gaps'])}"
            if payload["tracking_gaps"]
            else ""
        )
    )
    return payload, summary


def _clicks(value: dict[str, Any]) -> float | None:
    """Google 16-month plus Bing clicks, as the cohort's rank basis adds them; None when both
    sources are missing (never 0)."""
    known = [
        v for key in ("gsc_clicks_16m", "bing_clicks") if (v := _num(value.get(key))) is not None
    ]
    return round(sum(known), 1) if known else None


def recovery_payload(
    doc: Any, path: str, today: date, stale_days: int
) -> tuple[dict[str, Any], str]:
    if not isinstance(doc, dict) or not isinstance(doc.get("rows"), list):
        raise Unusable("recovery file has no rows list")
    rows = _dicts(doc["rows"])
    cohort = {_norm(str(r.get("url") or "")): r for r in rows if r.get("url")}
    top = []
    for row in rows[:RECOVERY_ROWS]:
        value = _obj(row.get("value"))
        cause = _obj(row.get("cause"))
        diagnosis = _obj(row.get("diagnosis"))
        top.append(
            {
                "url": str(row.get("url") or "")[:300],
                "rank": _num(row.get("rank")),
                "cause": _text(cause.get("class"), 40),
                "confirmed": cause.get("confirmed")
                if isinstance(cause.get("confirmed"), bool)
                else None,
                "coverage": _text(diagnosis.get("coverage"), 80),
                "clicks": _clicks(value),
                "ga4_sessions_90d": _num(value.get("ga4_sessions_90d")),
            }
        )
    tracking = []
    raw_tracking = _obj(doc.get("tracking"))
    for entry in list(raw_tracking.values())[:TRACKING_ROWS]:
        if not isinstance(entry, dict) or not entry.get("url"):
            continue
        baseline = _obj(entry.get("baseline"))
        checks = _obj(entry.get("checks"))
        joined = _obj(cohort.get(_norm(str(entry["url"]))))
        value = _obj(joined.get("value"))
        tracking.append(
            {
                "url": str(entry["url"])[:300],
                "first_live": _text(entry.get("first_live"), 10),
                "repairs": len(entry.get("repairs") or []),
                "baseline_state": _text(baseline.get("state"), 80),
                # aeo/recovery.py track: a checkpoint that has passed carries `inspected`
                # (null without an inspection), one still to come only `due` and `state`.
                "checks": {
                    str(n): {
                        "due": _text(c.get("due"), 10),
                        "passed": "inspected" in c,
                        "state": _text(c.get("state"), 80),
                    }
                    for n, c in checks.items()
                    if isinstance(c, dict)
                },
                "inspect_queued": bool(entry.get("inspect_queued")),
                "clicks": _clicks(value) if value else None,
            }
        )
    counts = _obj(doc.get("counts"))
    causes = _obj(counts.get("causes"))
    payload = {
        **provenance(
            path,
            doc.get("updated"),
            "recovery (C30.A, C32.C)",
            "engine_recovery",
            today,
            stale_days,
        ),
        "comparable": None,
        "indexed": _int(doc.get("indexed")),
        "total": _int(doc.get("total")),
        "suppressed": doc.get("suppressed") if isinstance(doc.get("suppressed"), bool) else None,
        "missing": [str(m)[:40] for m in doc.get("missing") or []][:10],
        "counts": {
            "cohort": _int(counts.get("cohort")),
            "owner_checks": _int(counts.get("owner_checks")),
            "redirect_proposals": _int(counts.get("redirect_proposals")),
            "commercial": _int(counts.get("commercial")),
            "causes": {str(k)[:40]: _int(v) for k, v in sorted(causes.items())[:20]},
        },
        "top": top,
        "tracking": tracking,
    }
    summary = (
        f"AEO Engine recovery cohort: {payload['indexed']} of {payload['total']} pages indexed"
        f"{', site suppressed' if payload['suppressed'] else ''}; "
        f"{payload['counts']['cohort']} unindexed URLs with value, {len(tracking)} repairs tracked"
    )
    return payload, summary


def ownership_payload(owners: Ownership, today: date) -> tuple[dict[str, Any], str]:
    payload = {
        "path": OWNERSHIP_PATH,
        "updated": owners.updated,
        "schema": f"ownership v{owners.version} (C29.B, C32.B)",
        "age_days": None if (d := _day(owners.updated)) is None else (today - d).days,
        "stale": False,  # a contract, edited when ownership changes: never stale by age
        "comparable": None,
        "version": owners.version,
        "engines": {
            name: {"repo": e.repo, "owns": list(e.owns)} for name, e in owners.engines.items()
        },
        "writes": dict(sorted(owners.writes.items())),
        "conflicts": sorted(owners.conflicts),
    }
    summary = (
        f"Ownership matrix v{owners.version} ({owners.updated}): "
        + "; ".join(f"{name} owns {', '.join(e.owns)}" for name, e in owners.engines.items())
        + (f"; open conflicts: {', '.join(sorted(owners.conflicts))}" if owners.conflicts else "")
    )
    return payload, summary[:600]


def _evidence(
    site: str | None,
    kind: str,
    summary: str,
    payload: dict[str, Any],
    repo: str,
    observed_at: str,
) -> dict[str, Any]:
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    period = _obj(payload.get("period"))
    return Evidence(
        evidence_id="aeo_"
        + hashlib.sha256(f"{site or '*'}|{kind}|{digest}".encode()).hexdigest()[:24],
        source=SOURCE,
        summary=(f"{site}: " if site else "") + summary,
        site_id=site,
        kind=kind,
        observed_at=observed_at,
        period_start=period.get("start"),
        period_end=period.get("end"),
        source_property=f"{repo}:{payload['path']}",
        payload_hash=digest,
        payload=payload,
    ).model_dump(mode="json")


def _decode(body: bytes | None) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def build_evidence(
    names: list[str],
    files: dict[str, bytes | None],
    repo: str,
    today: date,
    observed_at: str,
    stale_days: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Evidence from the files that were read (path -> body; an absent key was not read) and the
    notes on what was missing or unusable."""
    evidence: list[dict[str, Any]] = []
    notes: list[str] = []
    owners: Ownership | None = None
    if OWNERSHIP_PATH in files:
        try:
            owners = parse_ownership((files[OWNERSHIP_PATH] or b"").decode("utf-8", "replace"))
        except OwnershipError as exc:
            notes.append(f"{OWNERSHIP_PATH} refused: {str(exc)[:160]}")
        else:
            payload, summary = ownership_payload(owners, today)
            evidence.append(
                _evidence(None, "engine_ownership", summary, payload, repo, observed_at)
            )
    action_rows: list[dict[str, Any]] | None = None
    if ACTIONS_PATH in files:
        decoded = _decode(files[ACTIONS_PATH])
        if isinstance(decoded, list):
            action_rows = _dicts(decoded)
        else:
            notes.append(f"{ACTIONS_PATH} unusable: not a JSON list")
    updated = actions_updated(action_rows) if action_rows is not None else None
    builders: dict[str, Callable[[Any, str], tuple[dict[str, Any], str]]] = {
        "ai_visibility": lambda doc, path: ai_visibility_payload(doc, path, today, stale_days),
        "engine_impact": lambda doc, path: impact_payload(doc, path, owners, today, stale_days),
        "engine_revenue": lambda doc, path: revenue_payload(doc, path, today, stale_days),
        "engine_recovery": lambda doc, path: recovery_payload(doc, path, today, stale_days),
    }
    for name in names:
        for kind, template in SITE_FILES.items():
            path = template.format(site=name)
            if path not in files:
                continue
            try:
                payload, summary = builders[kind](_decode(files[path]), path)
            except Unusable as exc:
                notes.append(f"{name} {kind} unusable: {exc}")
                continue
            evidence.append(_evidence(name, kind, summary, payload, repo, observed_at))
        if action_rows is not None:
            built = actions_payload(action_rows, name, updated, owners, today, stale_days)
            if built is not None:
                payload, summary = built
                evidence.append(
                    _evidence(name, "engine_actions", summary, payload, repo, observed_at)
                )
    return evidence, notes


def paths_for(names: list[str]) -> list[str]:
    return [
        OWNERSHIP_PATH,
        ACTIONS_PATH,
        *(template.format(site=n) for n in names for template in SITE_FILES.values()),
    ]


async def read_files(
    repo: str,
    paths: list[str],
    token: str | None,
    purpose: str = "engine-evidence",
    cache: repo_files.Cache | None = None,
) -> tuple[dict[str, bytes | None], list[str], list[str]]:
    """(path -> body for status 200, paths answering 404, errors), CONCURRENCY reads at a time.
    `cache` defaults to this module's process cache; pass {} for a read that is never cached."""
    client = shared_client(purpose, timeout=30.0)
    store = _cache if cache is None else cache
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(path: str) -> tuple[str, int, bytes | None, str | None]:
        async with gate:
            try:
                status, body = await repo_files.fetch_bounded(
                    client,
                    repo_files.raw_url(repo, path),
                    token,
                    cache=store,
                    max_bytes=ACTIONS_MAX_BYTES if path == ACTIONS_PATH else MAX_BYTES,
                )
            except (httpx.HTTPError, ExportTooLarge, ValueError) as exc:
                return path, 0, None, f"{type(exc).__name__}: {str(exc)[:160]}"
            return path, status, body, None

    files: dict[str, bytes | None] = {}
    missing: list[str] = []
    errors: list[str] = []
    for path, status, body, error in await asyncio.gather(*(one(p) for p in paths)):
        if error:
            errors.append(f"engine_evidence: {path}: {error}")
        elif status == 200:
            files[path] = body
        elif status == 404:
            missing.append(path)
        else:
            errors.append(f"engine_evidence: {path}: HTTP {status}")
    return files, missing, errors


@activity.defn
async def collect_engine_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    settings = get_settings()
    if not settings.engine_evidence_enabled:
        return {
            "evidence": [],
            "note": "AEO Engine evidence disabled (ENGINE_EVIDENCE_ENABLED).",
            "errors": [],
        }
    repo = settings.aeo_engine_repo
    names = sorted({site_key(str(s.get("site") or "")) for s in sites} - {""})
    files, missing, errors = await read_files(repo, paths_for(names), settings.coordination_token)
    today = datetime.now(UTC).date()
    observed_at = datetime.now(UTC).isoformat()
    evidence, notes = build_evidence(
        names, files, repo, today, observed_at, settings.engine_evidence_stale_days
    )
    kinds = Counter(str(e["kind"]) for e in evidence)
    note = (
        f"AEO Engine data ({repo}) for {len(names)} sites: {len(evidence)} evidence items ("
        + ", ".join(f"{k} {kinds.get(k, 0)}" for k in KINDS)
        + "). AI-answer intelligence not read (no verified sample)."
    )
    if missing:
        note += " Not published: " + ", ".join(missing) + "."
    if notes:
        note += " " + " ".join(notes)
    return {"evidence": evidence, "note": note, "errors": errors}
