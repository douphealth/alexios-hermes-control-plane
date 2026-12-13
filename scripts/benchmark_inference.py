"""Replay real Search Console history through the analysis-reuse policies and count model calls.

Input: a directory with one folder per site holding the amazon-optimization GSC exports
(data/gsc/<site>/daily.csv and page_weekly.csv; "date,clicks,impressions,position" and
"page,week_start,clicks,impressions,position"). For every simulated day of a daily portfolio
schedule it builds the evidence Hermes would collect: per site a 28-day final-data window ending
GSC_FINAL_LAG_DAYS before the day (totals vs the previous 28 days) and the window's top pages
(from whole weeks inside the window), then asks each policy whether that day's run needs a fresh
analysis (5 model calls: 3 specialists, verifier, judge) or reuses one (0 calls):

- before: exact-input reuse only (ANALYSIS_REUSE_MAX_AGE_HOURS=20);
- after: exact-input reuse, then immaterial-change reuse against the latest original analysis
  (ANALYSIS_MATERIALITY_MAX_AGE_HOURS=72, services/materiality.py).

Limits, stated in the output: top queries have no history in these exports and are left out;
technical and index evidence are held constant (any change there forces a fresh analysis, so
real reuse can only be lower on days such a change happens); page rows are weekly.

  python scripts/benchmark_inference.py <gsc_dir> [--json]
"""

import csv
import json
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from alexios_hermes_control_plane.services.fingerprint import analysis_fingerprint
from alexios_hermes_control_plane.services.materiality import material_changes, signature

WINDOW = 28
LAG = 3
CALLS_PER_ANALYSIS = 5
EXACT_HOURS = 20
MATERIAL_HOURS = 72


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _totals(
    daily: dict[date, tuple[float, float, float]], start: date, end: date
) -> dict[str, Any]:
    clicks = impressions = weighted = 0.0
    day = start
    while day <= end:
        c, i, p = daily.get(day, (0.0, 0.0, 0.0))
        clicks, impressions, weighted = clicks + c, impressions + i, weighted + p * i
        day += timedelta(days=1)
    return {
        "clicks": clicks,
        "impressions": impressions,
        "ctr": clicks / impressions if impressions else None,
        "position": round(weighted / impressions, 2) if impressions else None,
    }


def _pct(new: float | None, old: float | None) -> float | None:
    if new is None or old in (None, 0):
        return None
    return round((new - old) / old * 100, 2)  # type: ignore[operator]


def site_evidence(site: str, folder: Path, end: date) -> list[dict[str, Any]]:
    daily = {
        date.fromisoformat(r["date"]): (
            float(r["clicks"]),
            float(r["impressions"]),
            float(r["position"] or 0),
        )
        for r in _read(folder / "daily.csv")
    }
    start = end - timedelta(days=WINDOW - 1)
    current = _totals(daily, start, end)
    previous = _totals(daily, start - timedelta(days=WINDOW), start - timedelta(days=1))
    pages: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for row in _read(folder / "page_weekly.csv"):
        week = date.fromisoformat(row["week_start"])
        if start <= week and week + timedelta(days=6) <= end:
            agg = pages[row["page"]]
            impressions = float(row["impressions"])
            agg[0] += float(row["clicks"])
            agg[1] += impressions
            agg[2] += float(row["position"] or 0) * impressions
    rows = [
        {
            "page": page,
            "clicks": c,
            "impressions": i,
            "position": round(w / i, 2) if i else None,
        }
        for page, (c, i, w) in pages.items()
    ]
    window = {"current": [start.isoformat(), end.isoformat()]}
    summary = {
        "window": window,
        "current": current,
        "previous": previous,
        "delta": {
            "clicks_pct": _pct(current["clicks"], previous["clicks"]),
            "impressions_pct": _pct(current["impressions"], previous["impressions"]),
        },
    }
    return [
        {
            "evidence_id": f"{site}|summary|{end}",
            "site_id": site,
            "kind": "search_performance_summary",
            "payload": summary,
        },
        {
            "evidence_id": f"{site}|pages|{end}",
            "site_id": site,
            "kind": "top_pages",
            "payload": {"window": window, "rows": rows},
        },
        {
            "evidence_id": f"{site}|tech",
            "site_id": site,
            "kind": "technical_health",
            "payload": {"held_constant": True},
        },
    ]


def simulate(root: Path, only: list[str] | None = None, material_hours: int = 72) -> dict[str, Any]:
    sites = only or sorted(p.name for p in root.iterdir() if (p / "daily.csv").exists())
    last = max(date.fromisoformat(_read(root / s / "daily.csv")[-1]["date"]) for s in sites)
    first = min(date.fromisoformat(_read(root / s / "daily.csv")[0]["date"]) for s in sites)
    first_end = first + timedelta(days=2 * WINDOW - 1)
    days = []
    end = first_end
    while end <= last:
        days.append(end)
        end += timedelta(days=1)

    def context(end: date) -> dict[str, Any]:
        evidence = [item for s in sites for item in site_evidence(s, root / s, end)]
        return {
            "sites": [{"site_id": s} for s in sites],
            "evidence": evidence,
            "evidence_note": "GSC final data.",
            "operating_rules": [],
        }

    common: dict[str, Any] = {
        "objective": "grow",
        "mode": "READ_ONLY",
        "prompt_version": "p",
        "routing": {},
    }
    before = after = 0
    originals: list[tuple[int, dict[str, Any]]] = []  # (hour, signature) of fresh analyses
    exact_seen: list[tuple[int, str]] = []
    reasons: dict[str, int] = defaultdict(int)
    timeline = []
    for index, end in enumerate(days):
        hour = index * 24
        ctx = context(end)
        exact = analysis_fingerprint(context=ctx, **common)
        material = signature(context=ctx, **common)
        exact_hit = any(fp == exact and hour - h <= EXACT_HOURS for h, fp in exact_seen)
        before += 0 if exact_hit else 1
        fresh = True
        why: list[str] = []
        if exact_hit:
            fresh = False
        elif originals and hour - originals[-1][0] <= material_hours:
            why = material_changes(originals[-1][1], material)
            fresh = bool(why)
        elif originals:
            why = [f"latest original analysis older than {material_hours}h"]
        else:
            why = ["first run"]
        if fresh:
            after += 1
            originals.append((hour, material))
            exact_seen.append((hour, exact))
            for reason in why:
                reasons[_reason_kind(reason)] += 1
        timeline.append({"window_end": end.isoformat(), "fresh": fresh, "why": why[:3]})
    runs = len(days)
    return {
        "sites": sites,
        "simulated_daily_runs": runs,
        "window_ends": [days[0].isoformat(), days[-1].isoformat()],
        "before": {"fresh_analyses": before, "model_calls": before * CALLS_PER_ANALYSIS},
        "after": {"fresh_analyses": after, "model_calls": after * CALLS_PER_ANALYSIS},
        "reduction_pct": round((1 - after / before) * 100, 1) if before else None,
        "fresh_reasons": dict(sorted(reasons.items())),
        "timeline": timeline,
        "limits": [
            "top queries left out (no history in the exports)",
            "technical/index evidence held constant",
            "page rows are weekly aggregates",
            f"{CALLS_PER_ANALYSIS} model calls per fresh analysis (3 specialists, verifier, judge)",
        ],
    }


def _reason_kind(reason: str) -> str:
    if "top 5 changed" in reason:
        return "top-5 pages changed"
    if "position" in reason:
        return "position moved"
    if "clicks" in reason or "impressions" in reason:
        return "clicks/impressions moved"
    return reason


def per_site(root: Path, material_hours: int = 72) -> dict[str, Any]:
    """Upper bound for a per-site incremental design (not implemented): each site re-analysed
    only when its own evidence changed materially. Counted in site-analyses, the unit that
    drives prompt size (the portfolio prompt carries every site's evidence)."""
    sites = sorted(p.name for p in root.iterdir() if (p / "daily.csv").exists())
    fresh = {s: simulate(root, [s], material_hours)["after"]["fresh_analyses"] for s in sites}
    runs = simulate(root, sites[:1], material_hours)["simulated_daily_runs"]
    before = runs * len(sites)
    after = sum(fresh.values())
    return {
        "site_analyses_before": before,
        "site_analyses_after": after,
        "reduction_pct": round((1 - after / before) * 100, 1),
        "fresh_by_site": fresh,
    }


def main() -> None:
    hours = MATERIAL_HOURS
    for arg in sys.argv:
        if arg.startswith("--material-hours="):
            hours = int(arg.split("=", 1)[1])
    result = simulate(Path(sys.argv[1]), material_hours=hours)
    result["per_site_upper_bound"] = per_site(Path(sys.argv[1]), hours)
    if "--json" in sys.argv:
        print(json.dumps(result, indent=1))  # noqa: T201
        return
    print(  # noqa: T201
        f"sites={len(result['sites'])} daily runs={result['simulated_daily_runs']} "
        f"windows ending {result['window_ends'][0]}..{result['window_ends'][1]}\n"
        f"before: {result['before']['fresh_analyses']} fresh analyses, "
        f"{result['before']['model_calls']} model calls\n"
        f"after:  {result['after']['fresh_analyses']} fresh analyses, "
        f"{result['after']['model_calls']} model calls\n"
        f"reduction: {result['reduction_pct']}%\n"
        f"why fresh (after): {result['fresh_reasons']}\n"
        f"per-site design upper bound: {result['per_site_upper_bound']['site_analyses_before']}"
        f" -> {result['per_site_upper_bound']['site_analyses_after']} site-analyses "
        f"({result['per_site_upper_bound']['reduction_pct']}%)\n"
        f"limits: {'; '.join(result['limits'])}"
    )


if __name__ == "__main__":
    main()
