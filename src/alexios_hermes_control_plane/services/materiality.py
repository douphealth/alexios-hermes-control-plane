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
   - GA4/Bing exports (ga4_traffic, bing_performance, bing_crawl) and the AEO Engine's evidence
     (ai_visibility, engine_actions, engine_impact, engine_revenue, engine_recovery,
     engine_ownership): the models see these only as one-line summaries and the deterministic
     detectors (services/pathways.py) watch their values, so they are material when the
     detectors find something the original analysis did not have (cleared findings are not: they
     need no model work) or a state flag changes (export went stale, a 28-day comparison became
     possible);
   - technical_health, index_health and any other kind: any change to the payload outside
     volatile fields (timestamps, ages, latencies). Crawl, status, robots, sitemap and index
     changes are always material.
Thresholds compare raw values, so there are no band edges to flap on. Anything not understood is
material (the safe direction: a fresh analysis).

Per site (site_material_changes): the same comparison restricted to one site's evidence, against
that site's own latest original analysis. shared_hash covers everything except the per-site
evidence (portfolio-level evidence without a site included, exactly), so a change to anything the
specialists see for every site makes every site material.
"""

import hashlib
import json
import re
from typing import Any

from alexios_hermes_control_plane.services.identity import site_key

MATERIALITY_VERSION = "materiality-v3"
TOP_N = 5
REL = 0.20
FLOOR = {"clicks": 20.0, "impressions": 300.0}
POSITION_TOTAL = 1.0
POSITION_ROW = 2.0
POSITION_REL = 0.10
MIN_IMPRESSIONS_FOR_POSITION = 100.0
MIN_CLICKS_FOR_TOP = 5.0
# Kinds the deterministic detectors own (services/pathways.py): GA4/Bing exports and the AEO
# Engine's evidence (activities/engine_evidence.py).
DETECTOR_KINDS = frozenset(
    {
        "ga4_traffic",
        "bing_performance",
        "bing_crawl",
        "ai_visibility",
        "engine_actions",
        "engine_impact",
        "engine_revenue",
        "engine_recovery",
        "engine_ownership",
    }
)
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
    if kind in DETECTOR_KINDS:
        return _detector_signature(item, payload)
    return {"type": "exact", "digest": _digest(_strip(payload))}


def _detector_signature(item: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """GA4/Bing evidence is owned by the deterministic detectors (services/pathways.py): the models
    see only its one-line summary. It is material when what the detectors find changes (an
    opportunity appears or clears) or its state flags change, not when counters drift."""
    from alexios_hermes_control_plane.services import pathways

    found, _ = pathways.detect([{**item, "site_id": item.get("site_id") or "-"}])
    daily = payload.get("organic_daily") or payload.get("daily") or {}
    if isinstance(daily, dict) and daily:
        comparable = daily.get("comparable")
    else:  # AEO Engine evidence states whether a prior period exists on the payload itself
        comparable = payload.get("comparable") if not daily else None
    flags = {"stale": payload.get("stale"), "comparable": comparable}
    detections = sorted(f"{o['code']}|{o['target']}" for o in found)
    return {"type": "detections", "detections": detections, "flags": flags}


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
    shared = {k: v for k, v in shape.items() if k != "evidence_keys"}
    shared["portfolio_evidence"] = {k: v for k, v in evidence.items() if not key_site(k)}
    return {
        "version": MATERIALITY_VERSION,
        "context_hash": _digest(shape),
        "shared_hash": _digest(shared),
        "evidence": evidence,
    }


def key_site(key: str) -> str:
    """The site of a signature evidence key (`site_id|kind`), normalized; "" for portfolio-level."""
    raw = key.split("|", 1)[0]
    return site_key(raw) if raw else ""


def item_site(item: dict[str, Any]) -> str:
    """The site an evidence item belongs to, normalized like key_site; "" for portfolio-level."""
    raw = str(item.get("site_id") or "")
    return site_key(raw) if raw else ""


def sites_of(material: dict[str, Any]) -> list[str]:
    """The sites with evidence in a signature."""
    return sorted({key_site(k) for k in material.get("evidence") or {}} - {""})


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
    return _evidence_changes(old.get("evidence") or {}, new.get("evidence") or {})


def site_material_changes(old: dict[str, Any], new: dict[str, Any], site: str) -> list[str]:
    """Reasons `site`'s evidence in `new` is material relative to `old` (that site's latest
    original analysis); empty means immaterial. Anything outside the site's own evidence must be
    identical (shared_hash), and the site's evidence kinds must be the same."""
    if old.get("version") != MATERIALITY_VERSION or new.get("version") != MATERIALITY_VERSION:
        return ["signature version differs"]
    if not old.get("shared_hash") or old.get("shared_hash") != new.get("shared_hash"):
        return ["portfolio context differs (inputs other than this site's evidence)"]

    def own(material: dict[str, Any]) -> dict[str, Any]:
        evidence = material.get("evidence") or {}
        return {k: v for k, v in evidence.items() if key_site(k) == site}

    old_ev, new_ev = own(old), own(new)
    if not old_ev or not new_ev:
        return [f"{site}: no evidence in one of the analyses"]
    return _evidence_changes(old_ev, new_ev)


def _evidence_changes(old_ev: dict[str, Any], new_ev: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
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
        elif before["type"] == "detections":
            if before.get("flags") != after.get("flags"):
                reasons.append(f"{key}: state changed")
            # Only a new finding is material. A cleared one creates no model work (the opportunity
            # is superseded deterministically), and comparing against the original analysis means
            # a finding that flaps around its threshold counts once, not every time it reappears.
            added = sorted(set(after["detections"]) - set(before["detections"]))
            if added:
                reasons.append(f"{key}: new detections {added[:3]}")
        else:
            reasons.append(f"{key}: unknown signature type")
    return reasons
