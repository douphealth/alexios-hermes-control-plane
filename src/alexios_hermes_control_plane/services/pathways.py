"""Deterministic opportunity detection: RECOVERY, GROWTH and MONETIZATION, before any model call.

Every detector reads only evidence collected for this run and cites the evidence ids it used. A
detector that had no evidence for a site this run does not mark (site, code) as covered, so an
open opportunity is never closed because a connector was missing (missing is not "fixed").

Scores are rule-based priors, not calibrated predictions; services/learning.py reports how each
code actually performed once outcomes exist, and the priors stay visible on every row:
  stake            the volume at stake over 28 days, in the unit named by `stake_unit`
                   (clicks, sessions, impressions, linked URLs), from the evidence itself;
  impact           0-10, 2.5 * log10(1 + stake), so ten times the stake adds 2.5;
  uncertainty      0-1, how likely the signal is noise or the fix does not move it;
  risk             0-1, how much a wrong change could harm;
  reversibility    0-1, 1 = an exact revert exists;
  time_to_signal   days until the acceptance criteria can be checked;
  cost             0-1, relative effort;
  priority         impact*(1-uncertainty)*(0.5+0.5*reversibility)*(1-0.5*risk)/(0.5+cost).
RECOVERY needs no GSC: technical probes, Bing crawl/performance and GA4 organic sessions each
detect on their own.

AEO Engine evidence (activities/engine_evidence.py) adds codes that read only what that engine
measured, each carrying `scope`, the ownership scope it belongs to (contracts/ownership.yaml), so a
later step can route it to the owning engine; `scope` is also kept in `observed`, which is stored:
  AI_VISIBILITY_LOSS      ai_visibility.losses, only when losses_status is "evaluated" (a held
                          or missing evaluation judges nothing and covers nothing);
  AI_CRAWLER_BLOCKED      an AI landing page with sessions whose crawlers_ok is false;
  NOT_ANSWER_FIRST        an AI landing page with AI_PAGE_MIN_SESSIONS+ sessions whose
                          answer_first is false (the AEO Engine's own heuristic);
  SITE_INDEX_SUPPRESSED   the AEO Engine's recovery file flags the whole site as suppressed in
                          Google's index (its own `suppressed`), or its own counts show fewer than
                          SITE_INDEXED_SHARE_FLOOR of SITE_INDEX_MIN_PAGES+ pages indexed: one
                          site-level RECOVERY opportunity, staked on the unindexed cohort's clicks;
  INDEX_RECOVERY_STALLED  a recovery repair went live and the URL Inspection state at the latest
                          passed 14- or 28-day checkpoint is known and not indexed (no inspection:
                          unknown, never stalled);
  ENGINE_ACTION_HIGH_VALUE  a P1/P2 AEO action valued in clicks or AI sessions that waits for the
                          owner (executor owner, HUMAN_APPROVAL_REQUIRED), among the engine's own
                          top rows; scope from the row's handler or source.
Their PRIORS rows are priors like the others, set conservatively: AI-assistant session counts are
small, and the AEO Engine's values are its own estimates (its confidence adds uncertainty).

Calibration (optional, services/calibration.py): when detect() is given the stored calibration of
an opportunity code, each opportunity of that code gets `observed.calibration` (n, window, the
matched-control clicks/week effect with its 90% interval, baseline, multiplier, prior priority,
whether it was applied and why not). It is applied (priority = prior priority * multiplier,
multiplier within CALIBRATION_BOUNDS) only when the calibration has a multiplier, i.e. at least
learning.MIN_N analysed edits, and never to MONETIZATION, whose outcome (Amazon clicks) the
calibration does not measure. Without calibration nothing changes: no field, the prior priority.
"""

import hashlib
import math
import statistics
from collections.abc import Iterable, Mapping
from typing import Any

from alexios_hermes_control_plane.services.identity import site_key

RECOVERY, GROWTH, MONETIZATION = "RECOVERY", "GROWTH", "MONETIZATION"
DROP_REL = 0.25
DROP_FLOOR = {"clicks": 20.0, "sessions": 30.0}
LOW_CTR_MIN_IMPRESSIONS = 200.0
LOW_CTR_RATIO = 0.5
STRIKING_MIN_IMPRESSIONS = 100.0
STRIKING_POSITIONS = (8.0, 20.0)
MONETIZE_MIN_SESSIONS = 20.0
MONETIZE_SITE_MIN_CLICKS = 5.0
MAX_PER_SITE_CODE = 5
AI_PAGE_MIN_SESSIONS = 2.0
ENGINE_ACTION_PRIORITIES = frozenset({"P1", "P2"})
ENGINE_ACTION_UNITS = {
    "clicks/28d": "clicks per 28 days (AEO Engine estimate)",
    "ai_sessions/28d": "AI-assistant sessions per 28 days (AEO Engine estimate)",
}
CONFIDENCE_UNCERTAINTY = {"high": 0.0, "medium": 0.1, "low": 0.2}
STALL_CHECKPOINTS = (14, 28)
CALIBRATION_BOUNDS = (0.5, 2.0)

# code: (pathway, uncertainty, risk, reversibility, time_to_signal_days, cost, title)
PRIORS: dict[str, tuple[str, float, float, float, int, float, str]] = {
    "ROBOTS_BLOCKS_HOMEPAGE": (RECOVERY, 0.1, 0.2, 1.0, 7, 0.1, "robots.txt blocks the homepage"),
    "NO_READABLE_SITEMAP": (RECOVERY, 0.2, 0.1, 1.0, 7, 0.2, "No sitemap could be read"),
    "DECLARED_SITEMAP_ERROR": (RECOVERY, 0.2, 0.1, 1.0, 7, 0.1, "Declared sitemap fails"),
    "URL_ERROR": (RECOVERY, 0.3, 0.2, 1.0, 14, 0.2, "Sitemap URL does not return 200"),
    "NOINDEX_IN_SITEMAP": (RECOVERY, 0.3, 0.3, 1.0, 14, 0.1, "noindex URL listed in sitemap"),
    "CANONICAL_ELSEWHERE": (RECOVERY, 0.4, 0.3, 1.0, 14, 0.2, "Canonical points elsewhere"),
    "MULTIPLE_CANONICALS": (RECOVERY, 0.3, 0.2, 1.0, 14, 0.2, "Multiple canonical tags"),
    "BLOCKED_BY_ROBOTS": (RECOVERY, 0.3, 0.2, 1.0, 14, 0.1, "Sitemap URL blocked by robots"),
    "REDIRECT_CHAIN": (RECOVERY, 0.5, 0.1, 1.0, 14, 0.2, "Redirect chain on a sitemap URL"),
    "LINKED_URL_ERROR": (RECOVERY, 0.4, 0.1, 1.0, 28, 0.2, "Linked URL returns 4xx/5xx"),
    "BING_INDEX_DROP": (RECOVERY, 0.5, 0.1, 1.0, 28, 0.3, "Bing indexed pages dropped"),
    "BING_5XX": (RECOVERY, 0.4, 0.1, 1.0, 14, 0.3, "Bing sees server errors"),
    "GSC_CLICKS_DROP": (RECOVERY, 0.5, 0.2, 0.8, 28, 0.5, "Google clicks dropped"),
    "GA4_ORGANIC_DROP": (RECOVERY, 0.5, 0.2, 0.8, 28, 0.5, "Organic sessions dropped"),
    "BING_CLICKS_DROP": (RECOVERY, 0.6, 0.2, 0.8, 28, 0.5, "Bing clicks dropped"),
    "LOW_CTR": (GROWTH, 0.5, 0.2, 1.0, 28, 0.2, "CTR below the site's own norm"),
    "STRIKING_DISTANCE": (GROWTH, 0.6, 0.3, 0.9, 28, 0.4, "Ranks 8-20 with demand"),
    "UNMONETIZED_TRAFFIC": (MONETIZATION, 0.6, 0.3, 1.0, 28, 0.3, "Traffic without Amazon clicks"),
    "AI_VISIBILITY_LOSS": (RECOVERY, 0.5, 0.2, 0.8, 28, 0.4, "AI landing page lost its AI visits"),
    "AI_CRAWLER_BLOCKED": (RECOVERY, 0.3, 0.2, 1.0, 14, 0.2, "AI crawlers cannot read the page"),
    "NOT_ANSWER_FIRST": (GROWTH, 0.6, 0.2, 1.0, 28, 0.3, "AI landing page does not answer first"),
    "INDEX_RECOVERY_STALLED": (
        RECOVERY,
        0.5,
        0.2,
        0.9,
        28,
        0.4,
        "Recovery repair live, not indexed",
    ),
    "ENGINE_ACTION_HIGH_VALUE": (GROWTH, 0.5, 0.3, 0.8, 28, 0.4, "AEO action awaits the owner"),
    "SITE_INDEX_SUPPRESSED": (
        RECOVERY,
        0.3,
        0.2,
        0.9,
        56,
        0.6,
        "Most of the site is not indexed",
    ),
}
# SITE_INDEX_SUPPRESSED without the AEO Engine's own flag: indexed / total below this share, on a
# site with at least this many pages (the AEO Engine's counts, as published).
SITE_INDEXED_SHARE_FLOOR = 0.05
SITE_INDEX_MIN_PAGES = 20
# Ownership scope (contracts/ownership.yaml) of the AEO Engine codes; ENGINE_ACTION_HIGH_VALUE takes
# the scope of the action row itself.
SCOPES: dict[str, str] = {
    "AI_VISIBILITY_LOSS": "answerability",
    "AI_CRAWLER_BLOCKED": "answerability",
    "NOT_ANSWER_FIRST": "answerability",
    "INDEX_RECOVERY_STALLED": "canonical_redirect_index_recovery",
    "SITE_INDEX_SUPPRESSED": "canonical_redirect_index_recovery",
}
_PROBE_CODES = (
    ("NOINDEX_IN_SITEMAP", "NOINDEX_IN_SITEMAP"),
    ("CANONICAL_POINTS_ELSEWHERE", "CANONICAL_ELSEWHERE"),
    ("MULTIPLE_CANONICALS", "MULTIPLE_CANONICALS"),
    ("BLOCKED_BY_ROBOTS_TXT", "BLOCKED_BY_ROBOTS"),
)
CODES_BY_KIND: dict[str, tuple[str, ...]] = {
    "technical_health": (
        "ROBOTS_BLOCKS_HOMEPAGE",
        "NO_READABLE_SITEMAP",
        "DECLARED_SITEMAP_ERROR",
        "URL_ERROR",
        "NOINDEX_IN_SITEMAP",
        "CANONICAL_ELSEWHERE",
        "MULTIPLE_CANONICALS",
        "BLOCKED_BY_ROBOTS",
        "REDIRECT_CHAIN",
    ),
    "bing_crawl": ("LINKED_URL_ERROR", "BING_INDEX_DROP", "BING_5XX"),
    "search_performance_summary": ("GSC_CLICKS_DROP",),
    "ga4_traffic": ("GA4_ORGANIC_DROP", "UNMONETIZED_TRAFFIC"),
    "bing_performance": ("BING_CLICKS_DROP",),
    "top_pages": ("LOW_CTR", "STRIKING_DISTANCE"),
    "ai_visibility": ("AI_VISIBILITY_LOSS", "AI_CRAWLER_BLOCKED", "NOT_ANSWER_FIRST"),
    "engine_recovery": ("SITE_INDEX_SUPPRESSED", "INDEX_RECOVERY_STALLED"),
    "engine_actions": ("ENGINE_ACTION_HIGH_VALUE",),
}


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def opportunity_id(site: str, code: str, target: str) -> str:
    return "opp_" + hashlib.sha256(f"{site}|{code}|{target}".encode()).hexdigest()[:20]


def priority(
    impact: float, uncertainty: float, risk: float, reversibility: float, cost: float
) -> float:
    value = (
        impact * (1 - uncertainty) * (0.5 + 0.5 * reversibility) * (1 - 0.5 * risk) / (0.5 + cost)
    )
    return round(value, 3)


def _make(
    site: str,
    code: str,
    target: str,
    *,
    evidence_ids: Iterable[str],
    observed: dict[str, Any],
    stake: float,
    stake_unit: str,
    criteria: list[dict[str, Any]],
    reasons: list[str],
    uncertainty_add: float = 0.0,
) -> dict[str, Any]:
    pathway, uncertainty, risk, reversibility, days, cost, title = PRIORS[code]
    uncertainty = round(min(0.95, uncertainty + uncertainty_add), 2)
    impact = round(min(10.0, 2.5 * math.log10(1 + max(stake, 0.0))), 2)
    return {
        "opportunity_id": opportunity_id(site, code, target),
        "pathway": pathway,
        "code": code,
        "site_id": site,
        "target": target,
        "title": f"{title}: {target}"[:300],
        "reason_codes": [code, *reasons],
        "evidence_ids": sorted(set(evidence_ids)),
        "observed": {**observed, "stake": round(stake, 2), "stake_unit": stake_unit},
        "acceptance_criteria": criteria,
        "impact": impact,
        "uncertainty": uncertainty,
        "risk": risk,
        "reversibility": reversibility,
        "time_to_signal_days": days,
        "cost": cost,
        "priority": priority(impact, uncertainty, risk, reversibility, cost),
    }


def _page_clicks(index: dict[str, dict[str, Any]], url: str) -> float:
    row = index.get(url.rstrip("/").lower())
    return (_num(row.get("clicks")) or 0.0) if row else 0.0


def _technical(
    site: str, item: dict[str, Any], pages: dict[str, dict[str, Any]], site_clicks: float
) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    found: list[dict[str, Any]] = []
    robots = payload.get("robots") or {}
    if robots.get("status") == 200 and robots.get("homepage_allowed_for_googlebot") is False:
        found.append(
            _make(
                site,
                "ROBOTS_BLOCKS_HOMEPAGE",
                robots.get("url") or f"https://{site}/robots.txt",
                evidence_ids=ids,
                observed={"robots_status": 200, "homepage_allowed_for_googlebot": False},
                stake=max(site_clicks, 100.0),
                stake_unit="clicks (site, or a 100 floor)",
                criteria=[{"check": "robots.txt allows Googlebot on /", "within_days": 7}],
                reasons=["ROBOTS_DISALLOW"],
            )
        )
    sitemaps = [s for s in payload.get("sitemaps") or [] if isinstance(s, dict)]
    declared = {str(u) for u in robots.get("sitemaps_declared") or []}
    if sitemaps and not any(s.get("status") == 200 for s in sitemaps):
        found.append(
            _make(
                site,
                "NO_READABLE_SITEMAP",
                f"https://{site}/",
                evidence_ids=ids,
                observed={"sitemaps": [(s.get("url"), s.get("status")) for s in sitemaps]},
                stake=max(site_clicks, 50.0),
                stake_unit="clicks (site, or a 50 floor)",
                criteria=[{"check": "a declared sitemap returns 200 with URLs", "within_days": 7}],
                reasons=["SITEMAP_UNREADABLE"],
            )
        )
    else:
        for entry in sitemaps:
            if str(entry.get("url")) in declared and entry.get("status") != 200:
                found.append(
                    _make(
                        site,
                        "DECLARED_SITEMAP_ERROR",
                        str(entry.get("url")),
                        evidence_ids=ids,
                        observed={"status": entry.get("status"), "error": entry.get("error")},
                        stake=10.0,
                        stake_unit="prior (no volume known)",
                        criteria=[{"check": "sitemap returns 200", "within_days": 7}],
                        reasons=[f"STATUS_{entry.get('status')}"],
                    )
                )
    for probe in payload.get("probes") or []:
        if not isinstance(probe, dict):
            continue
        url = str(probe.get("url") or "")
        issues = [str(i) for i in probe.get("issues") or []]
        clicks = _page_clicks(pages, url)
        stake, unit = (clicks, "clicks (page, GSC)") if clicks else (5.0, "prior (no volume known)")
        for issue in issues:
            code = None
            if issue.startswith("FETCH_ERROR"):
                continue  # one failed fetch from one vantage point is not a site fault
            if issue.startswith("STATUS_"):
                code = "URL_ERROR"
                criteria = [
                    {"check": "URL returns 200 or is removed from the sitemap", "within_days": 14}
                ]
            elif issue.startswith("REDIRECTS_") and issue[10:].isdigit() and int(issue[10:]) >= 2:
                code = "REDIRECT_CHAIN"
                criteria = [
                    {"check": "sitemap lists the final URL (0 redirects)", "within_days": 14}
                ]
            else:
                code = next((c for i, c in _PROBE_CODES if i == issue), None)
                criteria = [{"check": f"{issue} no longer reported for the URL", "within_days": 14}]
            if code:
                found.append(
                    _make(
                        site,
                        code,
                        url,
                        evidence_ids=ids,
                        observed={"status": probe.get("status"), "issues": issues},
                        stake=stake,
                        stake_unit=unit,
                        criteria=criteria,
                        reasons=[issue],
                    )
                )
    return found


def _drop(current: float | None, previous: float | None, floor: float) -> tuple[bool, float]:
    if current is None or previous is None or previous <= 0:
        return False, 0.0
    lost = previous - current
    return lost > floor and lost > DROP_REL * previous, lost


def _bing_crawl(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    stale = bool(payload.get("stale"))
    extra = 0.2 if stale else 0.0
    found: list[dict[str, Any]] = []
    for row in (payload.get("top_error_urls") or [])[:MAX_PER_SITE_CODE]:
        links = _num(row.get("in_links")) or 0.0
        if links <= 0:
            continue
        found.append(
            _make(
                site,
                "LINKED_URL_ERROR",
                str(row.get("url")),
                evidence_ids=ids,
                observed={"http_code": row.get("http_code"), "in_links": links},
                stake=links,
                stake_unit="inbound links (Bing)",
                criteria=[
                    {"check": "URL returns 200 or 301s to the closest live page", "within_days": 28}
                ],
                reasons=[f"HTTP_{row.get('http_code')}"],
                uncertainty_add=extra,
            )
        )
    latest, baseline = payload.get("latest") or {}, payload.get("baseline") or {}
    dropped, lost = _drop(_num(latest.get("in_index")), _num(baseline.get("in_index")), 50.0)
    if dropped:
        found.append(
            _make(
                site,
                "BING_INDEX_DROP",
                f"https://{site}/",
                evidence_ids=ids,
                observed={
                    "in_index": [baseline.get("in_index"), latest.get("in_index")],
                    "dates": [baseline.get("date"), latest.get("date")],
                },
                stake=lost,
                stake_unit="indexed pages lost (Bing)",
                criteria=[
                    {"check": "Bing in_index back within 10% of the baseline", "within_days": 28}
                ],
                reasons=["IN_INDEX_DOWN"],
                uncertainty_add=extra,
            )
        )
    mean = payload.get("recent_7d_mean") or {}
    errors_5xx = _num(mean.get("code_5xx")) or 0.0  # daily counts are noisy: 7-day mean
    if errors_5xx >= 5:
        found.append(
            _make(
                site,
                "BING_5XX",
                f"https://{site}/",
                evidence_ids=ids,
                observed={"code_5xx_7d_mean": errors_5xx, "date": latest.get("date")},
                stake=errors_5xx,
                stake_unit="URLs answering 5xx per day (Bing, 7-day mean)",
                criteria=[{"check": "Bing code_5xx 7-day mean below 5", "within_days": 14}],
                reasons=["SERVER_ERRORS"],
                uncertainty_add=extra,
            )
        )
    return found


def _traffic_drop(
    site: str, item: dict[str, Any], code: str, metric: str, unit: str
) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    if code == "GSC_CLICKS_DROP":
        current = _num((payload.get("current") or {}).get("clicks"))
        previous = _num((payload.get("previous") or {}).get("clicks"))
        stale = False
    else:
        daily = payload.get("organic_daily") or payload.get("daily") or {}
        if not daily.get("comparable"):
            return []
        current = _num((daily.get("current") or {}).get(metric))
        previous = _num((daily.get("previous") or {}).get(metric))
        stale = bool(payload.get("stale"))
    floor = DROP_FLOOR["sessions" if metric == "organic_sessions" else "clicks"]
    dropped, lost = _drop(current, previous, floor)
    if not dropped:
        return []
    return [
        _make(
            site,
            code,
            f"https://{site}/",
            evidence_ids=ids,
            observed={metric: [previous, current]},
            stake=lost,
            stake_unit=unit,
            criteria=[
                {
                    "check": f"{metric} back within 10% of {previous:.0f} per 28 days",
                    "within_days": 28,
                }
            ],
            reasons=[f"{metric.upper()}_DOWN_{round(100 * lost / (previous or 1))}PCT"],
            uncertainty_add=0.2 if stale else 0.0,
        )
    ]


def _bucket(position: float) -> str | None:
    if position <= 3:
        return "1-3"
    if position <= 6:
        return "4-6"
    if position <= 10:
        return "7-10"
    return None


def _growth(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    rows = [r for r in payload.get("rows") or [] if isinstance(r, dict) and r.get("page")]
    medians: dict[str, float] = {}
    by_bucket: dict[str, list[float]] = {}
    for row in rows:
        position, impressions = _num(row.get("position")), _num(row.get("impressions")) or 0.0
        if position is None or impressions < LOW_CTR_MIN_IMPRESSIONS:
            continue
        bucket = _bucket(position)
        if bucket:
            by_bucket.setdefault(bucket, []).append((_num(row.get("clicks")) or 0.0) / impressions)
    medians = {b: statistics.median(v) for b, v in by_bucket.items() if len(v) >= 3}
    low_ctr: list[dict[str, Any]] = []
    striking: list[dict[str, Any]] = []
    for row in rows:
        page = str(row["page"])
        clicks = _num(row.get("clicks")) or 0.0
        impressions = _num(row.get("impressions")) or 0.0
        position = _num(row.get("position"))
        if position is None or impressions <= 0:
            continue
        ctr = clicks / impressions
        bucket = _bucket(position)
        norm = medians.get(bucket or "")
        if norm and impressions >= LOW_CTR_MIN_IMPRESSIONS and ctr < LOW_CTR_RATIO * norm:
            low_ctr.append(
                _make(
                    site,
                    "LOW_CTR",
                    page,
                    evidence_ids=ids,
                    observed={
                        "ctr": round(ctr, 4),
                        "site_median_ctr": round(norm, 4),
                        "bucket": bucket,
                        "position": position,
                        "impressions": impressions,
                        "clicks": clicks,
                    },
                    stake=impressions * (norm - ctr),
                    stake_unit="clicks (gap to the site's median CTR at this position)",
                    criteria=[
                        {
                            "check": f"CTR >= {norm:.2%} with position within 1 of {position:.1f}",
                            "within_days": 28,
                        }
                    ],
                    reasons=[f"CTR_BELOW_HALF_MEDIAN_{bucket}"],
                )
            )
        low, high = STRIKING_POSITIONS
        if low <= position <= high and impressions >= STRIKING_MIN_IMPRESSIONS:
            target_ctr = medians.get("4-6")
            if target_ctr is not None:
                stake, unit, extra = (
                    impressions * max(target_ctr - ctr, 0.0),
                    "clicks (gap to the site's median CTR at positions 4-6)",
                    0.0,
                )
            else:
                stake, unit, extra = (impressions * 0.01, "prior: +1% CTR on impressions", 0.2)
            striking.append(
                _make(
                    site,
                    "STRIKING_DISTANCE",
                    page,
                    evidence_ids=ids,
                    observed={
                        "position": position,
                        "impressions": impressions,
                        "clicks": clicks,
                        "ctr": round(ctr, 4),
                    },
                    stake=stake,
                    stake_unit=unit,
                    criteria=[
                        {
                            "check": "position <= 7 or clicks +50% at equal impressions",
                            "within_days": 28,
                        }
                    ],
                    reasons=["POSITION_8_20"],
                    uncertainty_add=extra,
                )
            )
    pick = sorted(low_ctr, key=lambda o: -o["priority"])[:MAX_PER_SITE_CODE]
    return pick + sorted(striking, key=lambda o: -o["priority"])[:MAX_PER_SITE_CODE]


def _monetization(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    site_clicks = _num(payload.get("amazon_clicks_on_tracked_pages")) or 0.0
    if site_clicks < MONETIZE_SITE_MIN_CLICKS:
        return []  # Amazon clicks are not measured, or the site does not monetize via Amazon
    found = []
    for row in payload.get("landing_pages") or []:
        page = str(row.get("page") or "")
        sessions = _num(row.get("sessions")) or 0.0
        if page in ("", "/") or sessions < MONETIZE_MIN_SESSIONS or row.get("amazon_clicks"):
            continue
        listing = any(part in page for part in ("/category/", "/tag/", "/page/", "/author/"))
        found.append(
            _make(
                site,
                "UNMONETIZED_TRAFFIC",
                f"https://{site}{page}",
                evidence_ids=ids,
                observed={
                    "sessions_4w": sessions,
                    "amazon_clicks_4w": 0,
                    "site_amazon_clicks_4w": site_clicks,
                },
                stake=sessions,
                stake_unit="organic sessions (4 weeks, GA4)",
                criteria=[
                    {
                        "check": "Amazon clicks > 0 on the page with sessions within 20%",
                        "within_days": 28,
                    },
                    {
                        "check": "affiliate disclosure present where links are added",
                        "within_days": 0,
                    },
                ],
                reasons=["ZERO_AMAZON_CLICKS", *(["LISTING_PAGE"] if listing else [])],
                uncertainty_add=(0.2 if listing else 0.0) + (0.2 if payload.get("stale") else 0),
            )
        )
    return sorted(found, key=lambda o: -o["priority"])[:MAX_PER_SITE_CODE]


def _scoped(opportunity: dict[str, Any], scope: str | None) -> dict[str, Any]:
    opportunity["scope"] = scope
    opportunity["observed"]["scope"] = scope
    return opportunity


def _top(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(found, key=lambda o: (-o["priority"], o["target"]))[:MAX_PER_SITE_CODE]


def _ai_visibility(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    stale = 0.2 if payload.get("stale") else 0.0
    window = {"period": payload.get("period"), "prior_period": payload.get("prior")}
    losses: list[dict[str, Any]] = []
    if payload.get("losses_status") == "evaluated":
        for row in payload.get("losses") or []:
            prior, recent = _num(row.get("prior")), _num(row.get("recent"))
            if not row.get("url") or prior is None or recent is None or prior <= recent:
                continue
            losses.append(
                _make(
                    site,
                    "AI_VISIBILITY_LOSS",
                    str(row["url"]),
                    evidence_ids=ids,
                    observed={"ai_sessions": [prior, recent], **window},
                    stake=prior - recent,
                    stake_unit="AI-assistant sessions lost (GA4, AEO Engine's lost pages)",
                    criteria=[
                        {
                            "check": "the page has AI-assistant sessions again in the AEO "
                            "Engine's next 28-day period",
                            "within_days": 28,
                        }
                    ],
                    reasons=["AI_SESSIONS_TO_ZERO" if recent == 0 else "AI_SESSIONS_DOWN"],
                    uncertainty_add=stale,
                )
            )
    blocked: list[dict[str, Any]] = []
    not_first: list[dict[str, Any]] = []
    if payload.get("status") in ("measured", "too_few"):
        extra = stale + (0.2 if payload.get("status") == "too_few" else 0.0)
        for page in payload.get("pages") or []:
            url, sessions = str(page.get("url") or ""), _num(page.get("sessions"))
            if not url or sessions is None or sessions <= 0:
                continue
            seen = {"ai_sessions_28d": sessions, "google_index": page.get("google_index"), **window}
            unit = "AI-assistant sessions (28 days, GA4)"
            if page.get("crawlers_ok") is False:
                blocked.append(
                    _make(
                        site,
                        "AI_CRAWLER_BLOCKED",
                        url,
                        evidence_ids=ids,
                        observed={**seen, "crawlers_ok": False},
                        stake=sessions,
                        stake_unit=unit,
                        criteria=[
                            {
                                "check": "crawlers_ok true for the page in the AEO Engine's "
                                "ai_visibility (robots.txt and GPTBot fetch)",
                                "within_days": 14,
                            }
                        ],
                        reasons=["CRAWLERS_OK_FALSE"],
                        uncertainty_add=extra,
                    )
                )
            if page.get("answer_first") is False and sessions >= AI_PAGE_MIN_SESSIONS:
                not_first.append(
                    _make(
                        site,
                        "NOT_ANSWER_FIRST",
                        url,
                        evidence_ids=ids,
                        observed={**seen, "answer_first": False},
                        stake=sessions,
                        stake_unit=unit,
                        criteria=[
                            {
                                "check": "answer_first true for the page in the AEO Engine's "
                                "ai_visibility",
                                "within_days": 28,
                            },
                            {
                                "check": f"AI-assistant sessions on the page not below "
                                f"{sessions:.0f} per 28 days",
                                "within_days": 56,
                            },
                        ],
                        reasons=["ANSWER_FIRST_FALSE"],
                        uncertainty_add=extra,
                    )
                )
    found = [*_top(losses), *_top(blocked), *_top(not_first)]
    return [_scoped(o, SCOPES[o["code"]]) for o in found]


def _site_suppressed(
    site: str, payload: dict[str, Any], ids: list[str], stale: float
) -> list[dict[str, Any]]:
    """One site-level opportunity when the AEO Engine reports the site suppressed (its flag as
    published: only an explicit True counts) or its own counts show almost nothing indexed."""
    indexed, total = _num(payload.get("indexed")), _num(payload.get("total"))
    share = indexed / total if indexed is not None and total else None
    if payload.get("suppressed") is True:
        reason = "AEO_REPORTS_SUPPRESSED"
    elif (
        share is not None
        and total is not None
        and total >= SITE_INDEX_MIN_PAGES
        and share < SITE_INDEXED_SHARE_FLOOR
    ):
        reason = f"INDEXED_SHARE_BELOW_{round(SITE_INDEXED_SHARE_FLOOR * 100)}PCT"
    else:
        return []
    counts = payload.get("counts") or {}
    clicks = sum(_num(row.get("clicks")) or 0.0 for row in payload.get("top") or [])
    stake, unit = (
        (clicks, "clicks (Google 16 months + Bing) of the AEO Engine's top unindexed URLs")
        if clicks
        else (50.0, "prior (no volume known)")
    )
    criteria: list[dict[str, Any]] = [
        {
            "check": "the AEO Engine recovery file no longer reports the site suppressed and "
            f"at least {round(SITE_INDEXED_SHARE_FLOOR * 100)}% of its pages indexed",
            "within_days": 56,
        }
    ]
    if indexed is not None:
        criteria.append({"check": f"more than {int(indexed)} pages indexed", "within_days": 28})
    opportunity = _make(
        site,
        "SITE_INDEX_SUPPRESSED",
        site,
        evidence_ids=ids,
        observed={
            "indexed": indexed,
            "total": total,
            "indexed_share": round(share, 4) if share is not None else None,
            "aeo_suppressed": payload.get("suppressed"),
            "unindexed_with_value": _num(counts.get("cohort")),
            "commercial": _num(counts.get("commercial")),
            "causes": counts.get("causes") or {},
        },
        stake=stake,
        stake_unit=unit,
        criteria=criteria,
        reasons=[reason],
        uncertainty_add=stale,
    )
    return [_scoped(opportunity, SCOPES["SITE_INDEX_SUPPRESSED"])]


def _engine_recovery(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    stale = 0.2 if payload.get("stale") else 0.0
    suppressed = _site_suppressed(site, payload, ids, stale)
    found: list[dict[str, Any]] = []
    for entry in payload.get("tracking") or []:
        checks = entry.get("checks") or {}
        passed = [
            (days, checks[str(days)])
            for days in STALL_CHECKPOINTS
            if isinstance(checks.get(str(days)), dict) and checks[str(days)].get("passed")
        ]
        if not entry.get("url") or not passed:
            continue
        days, check = passed[-1]
        state = check.get("state")
        if state is None or state == "indexed":
            continue  # no inspection in the window is unknown, never "not indexed"
        clicks = _num(entry.get("clicks"))
        stake, unit = (
            (clicks, "clicks (Google 16 months + Bing, AEO recovery cohort)")
            if clicks
            else (5.0, "prior (no volume known)")
        )
        found.append(
            _make(
                site,
                "INDEX_RECOVERY_STALLED",
                str(entry["url"]),
                evidence_ids=ids,
                observed={
                    "first_live": entry.get("first_live"),
                    "repairs": entry.get("repairs"),
                    "baseline_state": entry.get("baseline_state"),
                    "checkpoint_days": days,
                    "state": state,
                },
                stake=stake,
                stake_unit=unit,
                criteria=[{"check": "URL Inspection reports the page indexed", "within_days": 28}],
                reasons=[f"NOT_INDEXED_AT_{days}D"],
                uncertainty_add=stale,
            )
        )
    return suppressed + [_scoped(o, SCOPES[o["code"]]) for o in _top(found)]


def _engine_actions(site: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    payload = item.get("payload") or {}
    ids = [str(item.get("evidence_id"))]
    stale = 0.2 if payload.get("stale") else 0.0
    found: list[dict[str, Any]] = []
    for row in payload.get("top") or []:
        value, unit = _num(row.get("value")), str(row.get("unit") or "")
        if (
            row.get("executor") != "owner"
            or row.get("execution") != "HUMAN_APPROVAL_REQUIRED"
            or row.get("priority") not in ENGINE_ACTION_PRIORITIES
            or unit not in ENGINE_ACTION_UNITS
            or value is None
            or value <= 0
        ):
            continue
        confidence = str(row.get("confidence") or "low")
        target = str(row.get("link") or "") or f"https://{site}/#aeo-action-{row.get('id')}"
        opportunity = _make(
            site,
            "ENGINE_ACTION_HIGH_VALUE",
            target,
            evidence_ids=ids,
            observed={
                "aeo_action_id": row.get("id"),
                "priority": row.get("priority"),
                "action": row.get("action"),
                "source": row.get("source"),
                "value": value,
                "unit": unit,
                "basis": row.get("basis"),
                "confidence": confidence,
                "risk": row.get("risk"),
            },
            stake=value,
            stake_unit=ENGINE_ACTION_UNITS[unit],
            criteria=[
                {
                    "check": f"AEO Engine action {row.get('id')} closed with evidence "
                    "or no longer raised",
                    "within_days": 28,
                }
            ],
            reasons=[f"AEO_{row.get('priority')}", f"CONFIDENCE_{confidence.upper()}"],
            uncertainty_add=CONFIDENCE_UNCERTAINTY.get(confidence, 0.2) + stale,
        )
        found.append(_scoped(opportunity, row.get("scope")))
    return _top(found)


def _calibrated(opportunity: dict[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
    """The opportunity with `observed.calibration` and, when it applies, the calibrated priority."""
    prior = opportunity["priority"]
    multiplier = _num(entry.get("multiplier"))
    reason = entry.get("reason")
    if opportunity["pathway"] == MONETIZATION:
        multiplier, reason = None, "not applied: calibration measures organic clicks, not Amazon"
    elif multiplier is None:
        reason = reason or "no multiplier: prior stands"
    else:
        low, high = CALIBRATION_BOUNDS
        multiplier = min(high, max(low, multiplier))
    opportunity["observed"]["calibration"] = {
        "n": entry.get("n"),
        "window_weeks": entry.get("window_weeks"),
        "effect_clicks_per_week": entry.get("effect_clicks_per_week"),
        "baseline_clicks_per_week": entry.get("baseline_clicks_per_week"),
        "multiplier": multiplier,
        "applied": multiplier is not None,
        "reason": None if multiplier is not None else reason,
        "prior_priority": prior,
        "computed_at": entry.get("computed_at"),
        "method": entry.get("method"),
    }
    if multiplier is not None:
        opportunity["priority"] = round(prior * multiplier, 3)
    return opportunity


def _judged(kind: str, item: dict[str, Any], code: str) -> bool:
    """Whether this run's evidence could judge (site, code): an AEO Engine block that reports its
    own data missing or held covers nothing, so an open opportunity is not closed by it."""
    payload = item.get("payload") or {}
    if code == "AI_VISIBILITY_LOSS":
        return bool(payload.get("losses_status") == "evaluated")
    if kind == "ai_visibility":
        return payload.get("status") in ("measured", "too_few")
    return True


def detect(
    evidence: list[dict[str, Any]],
    calibration: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], set[tuple[str, str]]]:
    """(opportunities, covered (site, code) pairs) from one run's evidence; `calibration` (by
    opportunity code, services/calibration.load_for_pathways) adjusts priorities as above."""
    by_site: dict[str, dict[str, dict[str, Any]]] = {}
    for item in evidence:
        if not isinstance(item, dict) or not item.get("site_id") or not item.get("kind"):
            continue
        by_site.setdefault(site_key(str(item["site_id"])), {}).setdefault(str(item["kind"]), item)
    found: list[dict[str, Any]] = []
    covered: set[tuple[str, str]] = set()
    for site, kinds in sorted(by_site.items()):
        for kind, item in kinds.items():
            covered.update(
                (site, code) for code in CODES_BY_KIND.get(kind, ()) if _judged(kind, item, code)
            )
        pages_item = kinds.get("top_pages") or {}
        pages = {
            str(row.get("page", "")).rstrip("/").lower(): row
            for row in (pages_item.get("payload") or {}).get("rows") or []
            if isinstance(row, dict)
        }
        summary = kinds.get("search_performance_summary")
        current = ((summary or {}).get("payload") or {}).get("current")
        site_clicks = _num(current.get("clicks")) if isinstance(current, dict) else None
        if "technical_health" in kinds:
            found += _technical(site, kinds["technical_health"], pages, site_clicks or 0.0)
        if "bing_crawl" in kinds:
            found += _bing_crawl(site, kinds["bing_crawl"])
        if summary:
            found += _traffic_drop(site, summary, "GSC_CLICKS_DROP", "clicks", "clicks (Google)")
        if "ga4_traffic" in kinds:
            found += _traffic_drop(
                site,
                kinds["ga4_traffic"],
                "GA4_ORGANIC_DROP",
                "organic_sessions",
                "organic sessions (GA4)",
            )
            found += _monetization(site, kinds["ga4_traffic"])
        if "bing_performance" in kinds:
            found += _traffic_drop(
                site, kinds["bing_performance"], "BING_CLICKS_DROP", "clicks", "clicks (Bing)"
            )
        if pages_item:
            found += _growth(site, pages_item)
        if "ai_visibility" in kinds:
            found += _ai_visibility(site, kinds["ai_visibility"])
        if "engine_recovery" in kinds:
            found += _engine_recovery(site, kinds["engine_recovery"])
        if "engine_actions" in kinds:
            found += _engine_actions(site, kinds["engine_actions"])
    unique = {item["opportunity_id"]: item for item in found}
    if calibration:
        for item in unique.values():
            entry = calibration.get(item["code"])
            if entry is not None:
                _calibrated(item, entry)
    return sorted(unique.values(), key=lambda o: (-o["priority"], o["opportunity_id"])), covered
