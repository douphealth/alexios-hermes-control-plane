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
"""

import hashlib
import math
import statistics
from collections.abc import Iterable
from typing import Any

from alexios_hermes_control_plane.services.identity import same_resource, site_aliases, site_key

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

# code: (pathway, uncertainty, risk, reversibility, time_to_signal_days, cost, title)
PRIORS: dict[str, tuple[str, float, float, float, int, float, str]] = {
    "ROBOTS_BLOCKS_HOMEPAGE": (RECOVERY, 0.1, 0.2, 1.0, 7, 0.1, "robots.txt blocks the homepage"),
    "AI_CRAWLER_BLOCKED": (RECOVERY, 0.2, 0.3, 1.0, 7, 0.2, "AI search crawler policy blocks"),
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


def detect(
    evidence: list[dict[str, Any]], sites: list[dict[str, Any]] | None = None
) -> tuple[list[dict[str, Any]], set[tuple[str, str]]]:
    """Detect by registered domain, joining short-ID and hostname evidence."""
    aliases = site_aliases(sites or [])
    by_site: dict[str, dict[str, dict[str, Any]]] = {}
    for item in evidence:
        if not isinstance(item, dict) or not item.get("site_id") or not item.get("kind"):
            continue
        key = site_key(str(item["site_id"]))
        site = aliases.get(key, key if not aliases else "")
        if not site:
            continue
        by_site.setdefault(site, {}).setdefault(str(item["kind"]), item)
    found: list[dict[str, Any]] = []
    covered: set[tuple[str, str]] = set()
    for site, kinds in sorted(by_site.items()):
        for kind in kinds:
            covered.update((site, code) for code in CODES_BY_KIND.get(kind, ()))
        ai = kinds.get("ai_crawler_access")
        if ai:
            access = ai.get("payload") or {}
            if access.get("coverage_complete") and not access.get("stale"):
                covered.add((site, "AI_CRAWLER_BLOCKED"))
                blocked = access.get("search_blocks") or {}
                if blocked:
                    found.append(
                        _make(
                            site,
                            "AI_CRAWLER_BLOCKED",
                            f"https://{site}/",
                            evidence_ids=[str(ai["evidence_id"])],
                            observed={"search_blocks": blocked},
                            stake=max(float(row["urls"]) for row in blocked.values()),
                            stake_unit="blocked sitemap URLs (largest individual bot count)",
                            criteria=[
                                {"check": "approved retrieval bots allowed on intended URLs"}
                            ],
                            reasons=sorted(blocked),
                        )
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
    unique = {
        item["opportunity_id"]: item
        for item in found
        if site_key(item["target"]) == item["site_id"]
    }
    return sorted(unique.values(), key=lambda o: (-o["priority"], o["opportunity_id"])), covered


def clearance_targets(
    evidence: list[dict[str, Any]], sites: list[dict[str, Any]] | None = None
) -> set[tuple[str, str, str]]:
    """Only explicit, successful observations can close an incident.

    Top-N, sampled, unavailable and stale evidence cannot prove absence. Growth and
    revenue incidents stay open until a dedicated measurement or operator resolves them.
    """
    aliases = site_aliases(sites or [])
    cleared: set[tuple[str, str, str]] = set()
    for item in evidence:
        if not isinstance(item, dict):
            continue
        key = site_key(str(item.get("site_id") or ""))
        site = aliases.get(key, key if not aliases else "")
        payload = item.get("payload") or {}
        if not site or not isinstance(payload, dict) or payload.get("stale"):
            continue
        kind = item.get("kind")
        if kind == "ai_crawler_access":
            if payload.get("coverage_complete") is True and payload.get("search_blocks") == {}:
                cleared.add((site, "AI_CRAWLER_BLOCKED", f"https://{site}/"))
            continue
        if kind != "technical_health":
            continue
        robots = payload.get("robots") or {}
        robots_ok = robots.get("status") == 200 and not robots.get("error")
        if robots_ok and robots.get("homepage_allowed_for_googlebot") is True:
            target = str(robots.get("url") or "")
            if site_key(target) == site:
                cleared.add((site, "ROBOTS_BLOCKS_HOMEPAGE", target))
        for probe in payload.get("probes") or []:
            if not isinstance(probe, dict):
                continue
            url = str(probe.get("url") or "")
            if (
                site_key(url) != site
                or probe.get("status") != 200
                or probe.get("error")
                or probe.get("truncated") is not False
                or probe.get("redirects") != []
            ):
                continue
            cleared.add((site, "URL_ERROR", url))
            cleared.add((site, "REDIRECT_CHAIN", url))
            if robots_ok and probe.get("googlebot_allowed") is True:
                cleared.add((site, "BLOCKED_BY_ROBOTS", url))
            if "html" not in str(probe.get("content_type") or "").lower():
                continue
            if probe.get("noindex") is False:
                cleared.add((site, "NOINDEX_IN_SITEMAP", url))
            if probe.get("canonical_count") == 1:
                cleared.add((site, "MULTIPLE_CANONICALS", url))
                canonical = probe.get("canonical")
                if isinstance(canonical, str) and same_resource(canonical, url):
                    cleared.add((site, "CANONICAL_ELSEWHERE", url))
    return cleared
