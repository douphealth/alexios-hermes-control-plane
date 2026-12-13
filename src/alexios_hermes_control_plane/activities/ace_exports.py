"""Read-only GA4 and Bing Webmaster evidence from the amazon-optimization (ACE) data exports.

Contract, verified against douphealth/amazon-optimization main (data/ layout as committed by its
GA4 and Bing pullers):
  data/ga4/<site>/meta.json        {property, start, end, pulled, sessions, organic_sessions,
                                    engaged_sessions, amazon_clicks, affiliate_click_events, notes}
  data/ga4/<site>/daily.csv        date,sessions,engaged_sessions,organic_sessions
  data/ga4/<site>/page_weekly.csv  page,week_start,amazon_clicks,sessions  (organic landing pages)
  data/bing/<site>/meta.json       {site_url, pulled, start, end, daily_end, ...}
  data/bing/<site>/daily.csv       date,clicks,impressions
  data/bing/<site>/crawl.csv       date,crawled_pages,in_index,code_2xx,code_301,code_302,
                                   code_4xx,code_5xx,crawl_errors,blocked_by_robots,in_links
  data/bing/<site>/crawl_issues.csv url,http_code,issues,in_links

Hermes reads these files; it never calls GA4 or Bing itself and never writes to the repository. A
site without a folder is "not exported", never "zero traffic". Days absent from a daily file are
counted as absent, so a comparison over windows with too few days is reported as insufficient.
"""

import asyncio
import csv
import hashlib
import io
import json
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key

RAW = "https://raw.githubusercontent.com/{repo}/main/data/{path}"
MAX_BYTES = 2_000_000
STALE_DAYS = 7
MEAN_DAYS = 7
WINDOW_DAYS = 28
MIN_DAYS_FOR_COMPARISON = 20
PAGE_ROWS = 15
ISSUE_ROWS = 10
CACHE_SECONDS = 600
CONCURRENCY = 6
GA4_FILES = ("meta.json", "daily.csv", "page_weekly.csv")
BING_FILES = ("meta.json", "daily.csv", "crawl.csv", "crawl_issues.csv")
CRAWL_FIELDS = (
    "crawled_pages",
    "in_index",
    "code_4xx",
    "code_5xx",
    "crawl_errors",
    "blocked_by_robots",
)

_cache: dict[str, tuple[float, int, bytes | None]] = {}


class ExportTooLarge(ValueError):
    pass


async def _fetch(
    client: httpx.AsyncClient, url: str, token: str | None
) -> tuple[int, bytes | None]:
    """(status, body) for one export file, bounded to MAX_BYTES; 404 means not exported."""
    hit = _cache.get(url)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1], hit[2]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with client.stream("GET", url, headers=headers) as response:
        if response.status_code != 200:
            result: tuple[int, bytes | None] = (response.status_code, None)
        else:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ExportTooLarge(f"{url.rsplit('/data/', 1)[-1]} exceeds {MAX_BYTES} bytes")
                chunks.append(chunk)
            result = (200, b"".join(chunks))
    _cache[url] = (time.monotonic(), *result)
    return result


def _float(value: object) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _rows(body: bytes | None) -> list[dict[str, str]]:
    if not body:
        return []
    return [dict(row) for row in csv.DictReader(io.StringIO(body.decode("utf-8", "replace")))]


def _json(body: bytes | None) -> dict[str, Any]:
    if not body:
        return {}
    try:
        value = json.loads(body)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _age_days(pulled: object, today: date) -> int | None:
    day = _date(pulled)
    return None if day is None else (today - day).days


def window_totals(
    rows: list[dict[str, str]], fields: tuple[str, ...], days: int = WINDOW_DAYS
) -> dict[str, Any]:
    """Sums over the last `days` days ending at the newest date, and the `days` before them."""
    dated = [(d, row) for row in rows if (d := _date(row.get("date"))) is not None]
    if not dated:
        return {"end": None, "current": None, "previous": None, "comparable": False}
    end = max(d for d, _ in dated)
    current_start = end - timedelta(days=days - 1)
    previous_start = current_start - timedelta(days=days)

    def total(start: date, stop: date) -> dict[str, Any]:
        picked = [row for d, row in dated if start <= d <= stop]
        sums = {f: round(sum(_float(row.get(f)) or 0.0 for row in picked), 2) for f in fields}
        return {"days_present": len(picked), **sums}

    current = total(current_start, end)
    previous = total(previous_start, current_start - timedelta(days=1))
    return {
        "end": end.isoformat(),
        "current": current,
        "previous": previous,
        "comparable": min(current["days_present"], previous["days_present"])
        >= MIN_DAYS_FOR_COMPARISON,
    }


def ga4_payload(
    meta: dict[str, Any], daily: list[dict[str, str]], weekly: list[dict[str, str]], today: date
) -> dict[str, Any]:
    weeks = sorted({w for row in weekly if (w := _date(row.get("week_start"))) is not None})
    recent = set(weeks[-4:])
    pages: dict[str, dict[str, float]] = {}
    for row in weekly:
        if _date(row.get("week_start")) not in recent:
            continue
        page = str(row.get("page") or "").strip()
        if not page:
            continue
        slot = pages.setdefault(page, {"sessions": 0.0, "amazon_clicks": 0.0})
        slot["sessions"] += _float(row.get("sessions")) or 0.0
        slot["amazon_clicks"] += _float(row.get("amazon_clicks")) or 0.0
    ranked = sorted(pages.items(), key=lambda kv: (-kv[1]["sessions"], kv[0]))
    age = _age_days(meta.get("pulled"), today)
    totals = {
        key: _float(meta.get(key))
        for key in (
            "sessions",
            "organic_sessions",
            "engaged_sessions",
            "amazon_clicks",
            "affiliate_click_events",
        )
    }
    return {
        "export_window": [meta.get("start"), meta.get("end")],
        "pulled": meta.get("pulled"),
        "export_age_days": age,
        "stale": age is None or age > STALE_DAYS,
        "totals": totals,
        "organic_daily": window_totals(daily, ("organic_sessions", "sessions")),
        "landing_pages_weeks": [weeks[-4].isoformat(), weeks[-1].isoformat()]
        if len(weeks) >= 4
        else [w.isoformat() for w in weeks],
        "landing_pages_tracked": len(pages),
        "amazon_clicks_on_tracked_pages": round(sum(p["amazon_clicks"] for p in pages.values())),
        "landing_pages": [
            {
                "page": page,
                "sessions": round(v["sessions"]),
                "amazon_clicks": round(v["amazon_clicks"]),
            }
            for page, v in ranked[:PAGE_ROWS]
        ],
        "notes": [str(n)[:200] for n in meta.get("notes") or []][:5],
    }


def bing_payloads(
    meta: dict[str, Any],
    daily: list[dict[str, str]],
    crawl: list[dict[str, str]],
    issues: list[dict[str, str]],
    today: date,
) -> tuple[dict[str, Any], dict[str, Any]]:
    age = _age_days(meta.get("pulled"), today)
    stale = age is None or age > STALE_DAYS
    performance = {
        "pulled": meta.get("pulled"),
        "export_age_days": age,
        "stale": stale,
        "daily": window_totals(daily, ("clicks", "impressions")),
    }
    dated = sorted(
        ((d, row) for row in crawl if (d := _date(row.get("date"))) is not None),
        key=lambda pair: pair[0],
    )
    latest = baseline = None
    recent_mean: dict[str, float | None] = {}
    if dated:
        # Bing's crawl counters describe what was crawled that day and swing by 50-200% from
        # one day to the next; decisions and materiality use the mean of the last 7 days.
        last_days = [row for day, row in dated if day > dated[-1][0] - timedelta(days=MEAN_DAYS)]
        for f in CRAWL_FIELDS:
            values = [v for row in last_days if (v := _float(row.get(f))) is not None]
            recent_mean[f] = round(sum(values) / len(values), 1) if values else None
        end = dated[-1][0]
        latest = {"date": end.isoformat(), **{f: _float(dated[-1][1].get(f)) for f in CRAWL_FIELDS}}
        older = [pair for pair in dated if pair[0] <= end - timedelta(days=WINDOW_DAYS)]
        if older:
            day, row = older[-1]
            baseline = {"date": day.isoformat(), **{f: _float(row.get(f)) for f in CRAWL_FIELDS}}
    errors: list[dict[str, Any]] = [
        {
            "url": str(row.get("url") or "")[:300],
            "http_code": int(code),
            "issues": str(row.get("issues") or "")[:120],
            "in_links": int(_float(row.get("in_links")) or 0),
        }
        for row in issues
        if (code := _float(row.get("http_code"))) is not None and code >= 400
    ]
    errors.sort(key=lambda e: (-e["in_links"], -e["http_code"], e["url"]))
    codes: dict[str, int] = {}
    for row in issues:
        key = str(row.get("http_code") or "?").strip()
        codes[key] = codes.get(key, 0) + 1
    crawl_payload = {
        "pulled": meta.get("pulled"),
        "export_age_days": age,
        "stale": stale,
        "latest": latest,
        "recent_7d_mean": recent_mean,
        "baseline": baseline,
        "issue_counts_by_status": dict(sorted(codes.items())),
        "error_urls": len(errors),
        "top_error_urls": errors[:ISSUE_ROWS],
    }
    return performance, crawl_payload


def _evidence(
    site: str,
    kind: str,
    summary: str,
    payload: dict[str, Any],
    source_property: str,
    observed_at: str,
) -> dict[str, Any]:
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    return Evidence(
        evidence_id="ace_" + hashlib.sha256(f"{site}|{kind}|{digest}".encode()).hexdigest()[:24],
        source="ace_exports",
        summary=summary,
        site_id=site,
        kind=kind,
        observed_at=observed_at,
        source_property=source_property,
        payload_hash=digest,
        payload=payload,
    ).model_dump(mode="json")


def _pct(current: float | None, previous: float | None) -> str:
    if not current and not previous:
        return "n/a"
    if not previous:
        return "new"
    return f"{(float(current or 0) - previous) / previous:+.0%}"


def site_evidence(
    site: str, files: dict[str, bytes | None], repo: str, today: date, observed_at: str
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    ga4_meta = _json(files.get("ga4/meta.json"))
    if ga4_meta:
        payload = ga4_payload(
            ga4_meta,
            _rows(files.get("ga4/daily.csv")),
            _rows(files.get("ga4/page_weekly.csv")),
            today,
        )
        daily = payload["organic_daily"]
        cur, prev = daily["current"] or {}, daily["previous"] or {}
        trend = (
            f"organic sessions last {WINDOW_DAYS} days {cur.get('organic_sessions', 0):.0f} vs "
            f"{prev.get('organic_sessions', 0):.0f} "
            f"({_pct(cur.get('organic_sessions'), prev.get('organic_sessions'))})"
            if daily["comparable"]
            else "too few days exported for a 28-day comparison"
        )
        records.append(
            _evidence(
                site,
                "ga4_traffic",
                f"GA4 export for {site} (pulled {payload['pulled']}"
                f"{', STALE' if payload['stale'] else ''}): {trend}; "
                f"{payload['amazon_clicks_on_tracked_pages']} Amazon clicks on "
                f"{payload['landing_pages_tracked']} organic landing pages over the last 4 weeks.",
                payload,
                f"{repo}:data/ga4/{site}",
                observed_at,
            )
        )
    bing_meta = _json(files.get("bing/meta.json"))
    if bing_meta:
        performance, crawl_payload = bing_payloads(
            bing_meta,
            _rows(files.get("bing/daily.csv")),
            _rows(files.get("bing/crawl.csv")),
            _rows(files.get("bing/crawl_issues.csv")),
            today,
        )
        daily = performance["daily"]
        cur, prev = daily["current"] or {}, daily["previous"] or {}
        records.append(
            _evidence(
                site,
                "bing_performance",
                f"Bing export for {site} (pulled {performance['pulled']}"
                f"{', STALE' if performance['stale'] else ''}): last {WINDOW_DAYS} days "
                f"{cur.get('clicks', 0):.0f} clicks "
                f"({_pct(cur.get('clicks'), prev.get('clicks'))}), "
                f"{cur.get('impressions', 0):.0f} impressions "
                f"({_pct(cur.get('impressions'), prev.get('impressions'))}).",
                performance,
                f"{repo}:data/bing/{site}",
                observed_at,
            )
        )
        latest = crawl_payload["latest"] or {}
        records.append(
            _evidence(
                site,
                "bing_crawl",
                f"Bing crawl for {site} ({latest.get('date', 'no data')}): "
                f"{latest.get('in_index')} in index, 4xx {latest.get('code_4xx')}, "
                f"5xx {latest.get('code_5xx')}, crawl errors {latest.get('crawl_errors')}, "
                f"blocked by robots {latest.get('blocked_by_robots')}; "
                f"{crawl_payload['error_urls']} URLs with 4xx/5xx issues.",
                crawl_payload,
                f"{repo}:data/bing/{site}",
                observed_at,
            )
        )
    return records


@activity.defn
async def collect_ace_export_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    settings = get_settings()
    repo = settings.coordination_ace_repo
    if not settings.ace_exports_enabled:
        return {
            "evidence": [],
            "note": "GA4/Bing exports disabled (ACE_EXPORTS_ENABLED).",
            "errors": [],
        }
    client = shared_client("ace-exports", timeout=30.0)
    gate = asyncio.Semaphore(CONCURRENCY)
    token = settings.coordination_token

    async def one(path: str) -> tuple[str, int, bytes | None, str | None]:
        async with gate:
            try:
                status, body = await _fetch(client, RAW.format(repo=repo, path=path), token)
            except (httpx.HTTPError, ExportTooLarge) as exc:
                return path, 0, None, f"{type(exc).__name__}: {str(exc)[:160]}"
            return path, status, body, None

    names = sorted({site_key(str(s.get("site") or "")) for s in sites} - {""})
    paths = [
        f"{src}/{name}/{f}"
        for name in names
        for src, files in (("ga4", GA4_FILES), ("bing", BING_FILES))
        for f in files
    ]
    results = await asyncio.gather(*(one(p) for p in paths))
    today = datetime.now(UTC).date()
    observed_at = datetime.now(UTC).isoformat()
    by_site: dict[str, dict[str, bytes | None]] = {name: {} for name in names}
    errors: list[str] = []
    missing: list[str] = []
    for path, status, body, error in results:
        src, name, filename = path.split("/", 2)
        if error:
            errors.append(f"ace_exports: {path}: {error}")
        elif status == 200:
            by_site[name][f"{src}/{filename}"] = body
        elif status == 404:
            if filename == "meta.json":
                missing.append(f"{name} ({src})")
        else:
            errors.append(f"ace_exports: {path}: HTTP {status}")
    evidence: list[dict[str, Any]] = []
    for name in names:
        evidence.extend(site_evidence(name, by_site[name], repo, today, observed_at))
    note = f"GA4/Bing exports ({repo}) for {len(names)} sites: {len(evidence)} evidence items."
    if missing:
        note += " Not exported: " + ", ".join(missing) + "."
    return {"evidence": evidence, "note": note, "errors": errors}
