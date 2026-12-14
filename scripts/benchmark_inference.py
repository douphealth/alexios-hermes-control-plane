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

With --exports=<dir> (ACE data/ layout: ga4/<site>/ and bing/<site>/), each day also carries the
GA4/Bing evidence Hermes collects from the exports as they stood that day (rows dated after the
day are dropped, the pull date is the day); the Bing crawl-issue list has no history and is held
at its current snapshot.

With --per-site the same schedule also runs through the per-site decision chain the workflow uses
under per-site-analysis-v1, with the production functions: exact reuse, then whole-run
immaterial reuse against original analyses that carried no site, then services/site_analysis.plan
(each site against its own latest original analysis): no site changed = reuse, some changed =
those sites re-analysed (5 calls, a smaller prompt), all changed = full analysis. It reports model
calls, site-analyses, the specialists' context size and, for carried sites, how often the
evidence ids their findings would cite were still current (a carried finding needs all of them).

  python scripts/benchmark_inference.py <gsc_dir> [--exports=<dir>] [--material-hours=N]
      [--per-site] [--json]
"""

import csv
import json
import sys
from collections import defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from alexios_hermes_control_plane.activities import ace_exports
from alexios_hermes_control_plane.activities.agents import _compact_context_for_role
from alexios_hermes_control_plane.prompts import SPECIALIST_ROLES
from alexios_hermes_control_plane.services import site_analysis
from alexios_hermes_control_plane.services.fingerprint import analysis_fingerprint
from alexios_hermes_control_plane.services.materiality import item_site, material_changes, signature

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


def export_evidence(site: str, root: Path, day: date) -> list[dict[str, Any]]:
    """GA4/Bing evidence for `site` as the exports stood on `day` (activities/ace_exports.py)."""
    out: list[dict[str, Any]] = []
    ga4, bing = root / "ga4" / site, root / "bing" / site
    if (ga4 / "meta.json").exists():
        meta = {**json.loads((ga4 / "meta.json").read_text()), "pulled": day.isoformat()}
        daily = [r for r in _read(ga4 / "daily.csv") if r["date"] <= day.isoformat()]
        weekly = [
            r
            for r in _read(ga4 / "page_weekly.csv")
            if date.fromisoformat(r["week_start"]) + timedelta(days=6) <= day
        ]
        payload = ace_exports.ga4_payload(meta, daily, weekly, day)
        out.append(
            {
                "evidence_id": f"{site}|ga4|{day}",
                "site_id": site,
                "kind": "ga4_traffic",
                "payload": payload,
            }
        )
    if (bing / "meta.json").exists():
        meta = {**json.loads((bing / "meta.json").read_text()), "pulled": day.isoformat()}
        perf, crawl = ace_exports.bing_payloads(
            meta,
            [r for r in _read(bing / "daily.csv") if r["date"] <= day.isoformat()],
            [r for r in _read(bing / "crawl.csv") if r["date"] <= day.isoformat()],
            _read(bing / "crawl_issues.csv") if (bing / "crawl_issues.csv").exists() else [],
            day,
        )
        out.append(
            {
                "evidence_id": f"{site}|bingp|{day}",
                "site_id": site,
                "kind": "bing_performance",
                "payload": perf,
            }
        )
        out.append(
            {
                "evidence_id": f"{site}|bingc|{day}",
                "site_id": site,
                "kind": "bing_crawl",
                "payload": crawl,
            }
        )
    return out


COMMON: dict[str, Any] = {
    "objective": "grow",
    "mode": "READ_ONLY",
    "prompt_version": "p",
    "routing": {},
}


def _schedule(
    root: Path, only: list[str] | None, exports: Path | None
) -> tuple[list[str], list[date], Callable[[date], dict[str, Any]]]:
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
        if exports is not None:
            # The exports are pulled daily; the run on `end + LAG` sees them up to that day.
            evidence += [item for s in sites for item in export_evidence(s, exports, end)]
        return {
            "sites": [{"site_id": s} for s in sites],
            "evidence": evidence,
            "evidence_note": "GSC final data.",
            "operating_rules": [],
        }

    return sites, days, context


def _specialist_bytes(context: dict[str, Any]) -> int:
    """Size of the context JSON the three specialists receive (activities/agents.py)."""
    return sum(
        len(json.dumps(_compact_context_for_role(role, context), separators=(",", ":")))
        for role in SPECIALIST_ROLES
    )


def simulate(
    root: Path,
    only: list[str] | None = None,
    material_hours: int = 72,
    exports: Path | None = None,
) -> dict[str, Any]:
    sites, days, context = _schedule(root, only, exports)
    common = COMMON
    before = after = 0
    before_bytes = after_bytes = 0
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
        before_bytes += 0 if exact_hit else _specialist_bytes(ctx)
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
            after_bytes += _specialist_bytes(ctx)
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
        "before": {
            "fresh_analyses": before,
            "model_calls": before * CALLS_PER_ANALYSIS,
            "site_analyses": before * len(sites),
            "specialist_context_bytes": before_bytes,
        },
        "after": {
            "fresh_analyses": after,
            "model_calls": after * CALLS_PER_ANALYSIS,
            "site_analyses": after * len(sites),
            "specialist_context_bytes": after_bytes,
        },
        "reduction_pct": round((1 - after / before) * 100, 1) if before else None,
        "fresh_reasons": dict(sorted(reasons.items())),
        "timeline": timeline,
        "limits": [
            "top queries left out (no history in the exports)",
            "technical/index evidence held constant",
            "page rows are weekly aggregates",
            *(
                ["GA4/Bing from the ACE exports; Bing crawl issues held at the current snapshot"]
                if exports is not None
                else ["GA4/Bing export evidence not included"]
            ),
            f"{CALLS_PER_ANALYSIS} model calls per fresh analysis (3 specialists, verifier, judge)",
        ],
    }


def _reason_kind(reason: str) -> str:
    if reason == site_analysis.NO_ORIGINAL:
        return "no original of the site within the window"
    if "top 5 changed" in reason:
        return "top-5 pages changed"
    if "position" in reason:
        return "position moved"
    for kind in ("ga4_traffic", "bing_performance", "bing_crawl"):
        if kind in reason:
            return f"{kind} moved"
    if "clicks" in reason or "impressions" in reason:
        return "clicks/impressions moved"
    return reason


def per_site(root: Path, material_hours: int = 72, exports: Path | None = None) -> dict[str, Any]:
    """Each site simulated on its own: re-analysed only when its own evidence changed materially.
    The bound the per-site design approaches; simulate_per_site measures the design itself.
    Counted in site-analyses, the unit that drives prompt size (the portfolio prompt carries every
    site's evidence)."""
    sites = sorted(p.name for p in root.iterdir() if (p / "daily.csv").exists())
    fresh = {
        s: simulate(root, [s], material_hours, exports)["after"]["fresh_analyses"] for s in sites
    }
    runs = simulate(root, sites[:1], material_hours, exports)["simulated_daily_runs"]
    before = runs * len(sites)
    after = sum(fresh.values())
    return {
        "site_analyses_before": before,
        "site_analyses_after": after,
        "reduction_pct": round((1 - after / before) * 100, 1),
        "fresh_by_site": fresh,
    }


def simulate_per_site(
    root: Path, material_hours: int = MATERIAL_HOURS, exports: Path | None = None
) -> dict[str, Any]:
    """The per-site-analysis-v1 decision chain (see the module docstring) on the same schedule."""
    sites, days, context = _schedule(root, None, exports)
    runs: list[dict[str, Any]] = []  # analyses that made model calls, oldest first
    outcomes: dict[str, int] = defaultdict(int)
    calls = site_analyses = context_bytes = 0
    carried_total = carried_all_current = 0
    reasons: dict[str, int] = defaultdict(int)  # first reason per re-analysed site
    kinds_kept: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # kind -> [current, carried]
    timeline = []
    for index, end in enumerate(days):
        hour = index * 24
        ctx = context(end)
        exact = analysis_fingerprint(context=ctx, **COMMON)
        material = signature(context=ctx, **COMMON)
        ids = {
            (item_site(item), str(item["kind"])): str(item["evidence_id"])
            for item in ctx["evidence"]
        }
        recent = [r for r in reversed(runs) if hour - r["hour"] <= material_hours]
        entry: dict[str, Any] = {"window_end": end.isoformat()}
        if any(r["exact"] == exact and hour - r["hour"] <= EXACT_HOURS for r in recent):
            entry["outcome"] = "exact reuse"
        elif any(
            not r["carried"] and not material_changes(r["material"], material) for r in recent
        ):
            entry["outcome"] = "whole-run immaterial reuse"
        else:
            priors = [
                site_analysis.PriorAnalysis(
                    r["run_id"],
                    r["material"],
                    {"site_analysis": {"carried_sites": [{"site_id": s} for s in r["carried"]]}},
                )
                for r in recent
            ]
            plan = site_analysis.plan(material, priors)
            if plan.mode == site_analysis.REUSE:
                entry["outcome"] = "per-site reuse (no site changed)"
            else:
                fresh = sorted(plan.changed) if plan.mode == site_analysis.PARTIAL else plan.sites
                scoped = site_analysis.scoped_context(ctx, fresh) if fresh != plan.sites else ctx
                calls += CALLS_PER_ANALYSIS
                site_analyses += len(fresh)
                context_bytes += _specialist_bytes(scoped)
                carried = sorted(plan.origins) if plan.mode == site_analysis.PARTIAL else []
                origin_ids = {r["run_id"]: r["ids"] for r in recent}
                for site in carried:
                    before = origin_ids[plan.origins[site]]
                    own = [key for key in before if key[0] == site]
                    current = [key for key in own if ids.get(key) == before[key]]
                    carried_total += 1
                    carried_all_current += len(current) == len(own)
                    for key in own:
                        kinds_kept[key[1]][0] += ids.get(key) == before[key]
                        kinds_kept[key[1]][1] += 1
                entry.update({"outcome": plan.mode.lower(), "fresh_sites": fresh})
                for site in fresh:
                    why = plan.changed.get(site) or ["every site changed"]
                    reasons[_reason_kind(why[0])] += 1
                runs.append(
                    {
                        "run_id": f"run-{index}",
                        "hour": hour,
                        "exact": exact,
                        "material": material,
                        "carried": carried,
                        "ids": ids,
                    }
                )
        outcomes[entry["outcome"]] += 1
        timeline.append(entry)
    return {
        "model_calls": calls,
        "runs_with_model_calls": len(runs),
        "site_analyses": site_analyses,
        "specialist_context_bytes": context_bytes,
        "outcomes": dict(sorted(outcomes.items())),
        "fresh_site_reasons": dict(sorted(reasons.items())),
        "carried_site_runs": carried_total,
        "carried_site_runs_all_evidence_ids_current": carried_all_current,
        "carried_evidence_ids_current_by_kind": {
            kind: f"{kept}/{total}" for kind, (kept, total) in sorted(kinds_kept.items())
        },
        "timeline": timeline,
    }


def main() -> None:
    hours = MATERIAL_HOURS
    exports: Path | None = None
    for arg in sys.argv:
        if arg.startswith("--material-hours="):
            hours = int(arg.split("=", 1)[1])
        if arg.startswith("--exports="):
            exports = Path(arg.split("=", 1)[1])
    result = simulate(Path(sys.argv[1]), material_hours=hours, exports=exports)
    result["per_site_upper_bound"] = per_site(Path(sys.argv[1]), hours, exports)
    if "--per-site" in sys.argv:
        result["per_site"] = simulate_per_site(Path(sys.argv[1]), hours, exports)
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
    if "per_site" in result:
        ps, after = result["per_site"], result["after"]
        print(  # noqa: T201
            f"per-site (per-site-analysis-v1): {ps['model_calls']} model calls in "
            f"{ps['runs_with_model_calls']} runs, {ps['site_analyses']} site-analyses "
            f"(portfolio-level: {after['model_calls']} calls, {after['site_analyses']}); "
            f"specialist context {ps['specialist_context_bytes']} bytes "
            f"(portfolio-level: {after['specialist_context_bytes']})\n"
            f"  outcomes: {ps['outcomes']}\n"
            f"  why sites were re-analysed: {ps['fresh_site_reasons']}\n"
            f"  carried site-runs: {ps['carried_site_runs']}, with every evidence id still "
            f"current: {ps['carried_site_runs_all_evidence_ids_current']}; ids current by kind: "
            f"{ps['carried_evidence_ids_current_by_kind']}"
        )


if __name__ == "__main__":
    main()
