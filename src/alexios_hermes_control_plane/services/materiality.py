"""Incremental evidence: did the evidence change, since an earlier original analysis, in a way that
could change that analysis?

GSC windows roll every day, so evidence ids and the exact analysis fingerprint change daily even
when nothing meaningful moved. Two pieces decide reuse instead:

1. context_hash: everything except the evidence values must be identical (objective, mode, sites,
   rules, feedback and outcome memory, prompt version, model routing, which evidence kinds exist
   per site, and which connectors were unavailable or failing, with digits masked).
2. signature comparison against the run that would be reused (always an original analysis, so
   drift accumulates against it and cannot creep through a chain of reuses). Material when:
   - property totals: clicks or impressions moved by more than REL (20%) and more than an absolute
     floor (clicks 20, impressions 300), or average position moved by more than
     max(1.0, 10% of the old position);
   - top pages / top queries: the set of the top 5 by clicks among rows with at least 5 clicks
     changed, or one of them moved by more than REL and the absolute floor, or its position by
     more than max(2.0, 10% of the old position);
   - noise floors: a position change counts only when both windows have at least 100 impressions
     (an average over fewer impressions swings by whole pages on a single query), and the
     relative position limit reflects how flat click-through is beyond the first page;
   - GA4/Bing exports (ga4_traffic, bing_performance, bing_crawl): their 28-day counts moved by
     more than REL and the kind's absolute floor (COUNT_FLOORS), or a flag changed (export went
     stale, comparison became possible) or the set of top 4xx/5xx URLs changed;
   - technical_health, index_health and any other kind: any change to the payload outside
     volatile fields (timestamps, ages, latencies). Crawl, status, robots, sitemap and index
     changes are always material.
Thresholds compare raw values, so there are no band edges to flap on. Anything not understood is
material (the safe direction: a fresh analysis).
"""

import hashlib
import json
import re
from typing import Any

MATERIALITY_VERSION = "materiality-v3"
TOP_N = 5
REL = 0.20
FLOOR = {"clicks": 20.0, "impressions": 300.0}
POSITION_TOTAL = 1.0
POSITION_ROW = 2.0
POSITION_REL = 0.10
MIN_IMPRESSIONS_FOR_POSITION = 100.0
MIN_CLICKS_FOR_TOP = 5.0
COUNT_FLOORS = {
    "organic_sessions": 30.0,
    "sessions": 50.0,
    "amazon_clicks": 10.0,
    "clicks": 20.0,
    "impressions": 300.0,
    "in_index": 50.0,
    "code_4xx": 10.0,
    "code_5xx": 5.0,
    "crawl_errors": 10.0,
    "blocked_by_robots": 10.0,
    "error_urls": 5.0,
}
_VOLATILE = frozenset(
    {
        "observed_at",
        "collected_at",
        "fetched_at",
        "generated_at",
        "checked_at",
        "age_hours",
        "latency_ms",
        "elapsed_ms",
        "duration_ms",
        "window",
    }
)


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in sorted(value.items()) if k not in _VOLATILE}
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _metrics(row: object) -> dict[str, float | None]:
    data = row if isinstance(row, dict) else {}
    return {
        "clicks": _num(data.get("clicks")),
        "impressions": _num(data.get("impressions")),
        "position": _num(data.get("position")),
    }


def _item_signature(item: dict[str, Any]) -> dict[str, Any]:
    kind = str(item.get("kind", ""))
    raw = item.get("payload")
    payload: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if kind == "search_performance_summary":
        return {"type": "totals", "current": _metrics(payload.get("current"))}
    if kind in ("top_pages", "top_queries"):
        key = "page" if kind == "top_pages" else "query"
        rows = [
            row
            for row in payload.get("rows") or []
            if isinstance(row, dict) and (_num(row.get("clicks")) or 0.0) >= MIN_CLICKS_FOR_TOP
        ]
        top = sorted(rows, key=lambda r: (-(_num(r.get("clicks")) or 0.0), str(r.get(key))))
        return {"type": "rows", "top": {str(row.get(key)): _metrics(row) for row in top[:TOP_N]}}
    if kind in ("ga4_traffic", "bing_performance", "bing_crawl"):
        return _count_signature(kind, payload)
    return {"type": "exact", "digest": _digest(_strip(payload))}


def _count_signature(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    daily = payload.get("organic_daily") or payload.get("daily") or {}
    current = daily.get("current") if isinstance(daily, dict) else None
    current = current if isinstance(current, dict) else {}
    flags: dict[str, Any] = {"stale": payload.get("stale")}
    values: dict[str, float | None] = {}
    if kind == "ga4_traffic":
        flags["comparable"] = daily.get("comparable") if isinstance(daily, dict) else None
        values = {
            "organic_sessions": _num(current.get("organic_sessions")),
            "sessions": _num(current.get("sessions")),
            "amazon_clicks": _num(payload.get("amazon_clicks_on_tracked_pages")),
        }
    elif kind == "bing_performance":
        flags["comparable"] = daily.get("comparable") if isinstance(daily, dict) else None
        values = {
            "clicks": _num(current.get("clicks")),
            "impressions": _num(current.get("impressions")),
        }
    else:
        raw_latest = payload.get("latest")
        latest: dict[str, Any] = raw_latest if isinstance(raw_latest, dict) else {}
        values = {
            name: _num(latest.get(name))
            for name in ("in_index", "code_4xx", "code_5xx", "crawl_errors", "blocked_by_robots")
        }
        values["error_urls"] = _num(payload.get("error_urls"))
        flags["top_error_urls"] = sorted(
            str(row.get("url"))
            for row in payload.get("top_error_urls") or []
            if isinstance(row, dict)
        )
    return {"type": "counts", "values": values, "flags": flags}


def signature(
    *,
    objective: str,
    mode: str,
    context: dict[str, Any],
    prompt_version: str,
    routing: dict[str, str],
) -> dict[str, Any]:
    evidence: dict[str, dict[str, Any]] = {}
    for item in context.get("evidence", []):
        if isinstance(item, dict):
            key = f"{item.get('site_id', '')}|{item.get('kind', '')}"
            while key in evidence:  # several items of one kind for one site
                key += "+"
            evidence[key] = _item_signature(item)
    shape = {
        "version": MATERIALITY_VERSION,
        "objective": objective.strip(),
        "mode": mode,
        "prompt_version": prompt_version,
        "routing": dict(sorted(routing.items())),
        "sites": _strip(context.get("sites", [])),
        "operating_rules": _strip(context.get("operating_rules", [])),
        "feedback_memory": _strip(context.get("feedback_memory", [])),
        "outcome_memory": _strip(context.get("outcome_memory", [])),
        "evidence_note": re.sub(r"\d+", "#", str(context.get("evidence_note", ""))),
        "evidence_keys": sorted(evidence),
    }
    return {"version": MATERIALITY_VERSION, "context_hash": _digest(shape), "evidence": evidence}


def _moved(old: float | None, new: float | None, floor: float) -> bool:
    if old is None or new is None:
        return (old is None) != (new is None)
    change = abs(new - old)
    return change > floor and change > REL * max(abs(old), 1.0)


def _metric_changes(
    old: dict[str, Any], new: dict[str, Any], limit: float, label: str
) -> list[str]:
    reasons = [
        f"{label} {name} {old.get(name)} -> {new.get(name)}"
        for name, floor in FLOOR.items()
        if _moved(old.get(name), new.get(name), floor)
    ]
    before, after = old.get("position"), new.get("position")
    seen = min(old.get("impressions") or 0.0, new.get("impressions") or 0.0)
    if (
        before is not None
        and after is not None
        and seen >= MIN_IMPRESSIONS_FOR_POSITION
        and abs(after - before) > max(limit, POSITION_REL * before)
    ):
        reasons.append(f"{label} position {before} -> {after}")
    return reasons


def material_changes(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Reasons the new evidence is material relative to the old; empty means immaterial."""
    if old.get("version") != MATERIALITY_VERSION or new.get("version") != MATERIALITY_VERSION:
        return ["signature version differs"]
    if old.get("context_hash") != new.get("context_hash"):
        return ["context differs (inputs other than evidence values, or evidence coverage)"]
    reasons: list[str] = []
    old_ev, new_ev = old.get("evidence") or {}, new.get("evidence") or {}
    for key in sorted(set(old_ev) | set(new_ev)):
        before, after = old_ev.get(key), new_ev.get(key)
        if not isinstance(before, dict) or not isinstance(after, dict):
            reasons.append(f"{key}: appeared or disappeared")
        elif before.get("type") != after.get("type"):
            reasons.append(f"{key}: evidence type changed")
        elif before["type"] == "exact":
            if before.get("digest") != after.get("digest"):
                reasons.append(f"{key}: changed")
        elif before["type"] == "totals":
            reasons += _metric_changes(before["current"], after["current"], POSITION_TOTAL, key)
        elif before["type"] == "rows":
            old_top, new_top = before.get("top") or {}, after.get("top") or {}
            if set(old_top) != set(new_top):
                reasons.append(f"{key}: top {TOP_N} changed")
                continue
            for name in sorted(new_top):
                reasons += _metric_changes(
                    old_top[name], new_top[name], POSITION_ROW, f"{key} {name}"
                )
        elif before["type"] == "counts":
            if before.get("flags") != after.get("flags"):
                reasons.append(f"{key}: state changed")
            old_values, new_values = before.get("values") or {}, after.get("values") or {}
            for name in sorted(set(old_values) | set(new_values)):
                if _moved(old_values.get(name), new_values.get(name), COUNT_FLOORS.get(name, 0.0)):
                    reasons.append(f"{key} {name} {old_values.get(name)} -> {new_values.get(name)}")
        else:
            reasons.append(f"{key}: unknown signature type")
    return reasons
