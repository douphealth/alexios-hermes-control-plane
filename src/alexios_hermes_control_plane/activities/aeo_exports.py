"""Read the AEO engine's existing first-party exports; never buy citations or recrawl here.

The main commit is pinned before reading the files. AEO owns the GA4 property selection,
AI source filtering and crawler fetches. Missing, stale or partial evidence is explicit.
"""

import asyncio
import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from temporalio import activity

from alexios_hermes_control_plane.activities.ace_exports import ExportTooLarge, _fetch
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key

SEARCH_TOKENS = (
    "OAI-SearchBot",
    "ChatGPT-User",
    "PerplexityBot",
    "Claude-SearchBot",
    "Bingbot",
    "Googlebot",
)
POLICY_TOKENS = ("GPTBot", "ClaudeBot", "Google-Extended", "Applebot-Extended")
ALL_TOKENS = SEARCH_TOKENS + POLICY_TOKENS
ROW_LIMIT = 25
STALE_DAYS = 2


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        count = int(str(value))
        return count if count >= 0 else None
    except (ValueError, TypeError):
        return None


def _fresh(day: date | None, today: date) -> bool:
    return day is not None and 0 <= (today - day).days <= STALE_DAYS


def _decode(body: bytes | None) -> dict[str, Any]:
    return _object(json.loads(body)) if body is not None else {}


def _source(source: str, channel: str) -> str | None:
    source = source.strip().lower().removeprefix("www.")
    groups = {
        "chatgpt": {"chatgpt.com", "chat.openai.com", "chatgpt"},
        "perplexity": {"perplexity.ai", "perplexity"},
        "claude": {"claude.ai", "claude"},
        "gemini": {"gemini.google.com", "gemini"},
        "copilot": {"copilot.microsoft.com", "copilot"},
        "other": {"grok.com", "deepseek", "deepseek.com", "meta.ai", "you.com", "phind.com"},
    }
    for engine, sources in groups.items():
        if source in sources:
            return engine
    return "other_ai_assistant" if channel == "AI Assistant" else None


def referral_payload(
    site: str, meta: dict[str, Any], body: bytes | None, today: date
) -> dict[str, Any] | None:
    """28-day reported landing sessions, not citation counts or proof of attribution."""
    ga4 = _object(meta.get("ga4"))
    stream = _object(meta.get("ga4_stream"))
    properties = ga4.get("properties")
    if (
        body is None
        or ga4.get("source") != "api"
        or not isinstance(properties, list)
        or not properties
        or properties != stream.get("properties")
        or len(set(map(str, properties))) != len(properties)
    ):
        return None
    status = _object(meta.get("ga4_properties"))
    start, end = _day(ga4.get("start")), _day(ga4.get("end"))
    if start is None or end is None or not start <= end <= today:
        return None
    selected = {str(prop) for prop in properties}
    for prop in selected:
        prop_meta = _object(status.get(prop))
        history = _object(prop_meta.get("history"))
        hstart, hend = _day(history.get("start")), _day(history.get("end"))
        if (
            prop_meta.get("status") != "ok"
            or hstart is None
            or hend is None
            or hstart > start
            or hend < end
        ):
            return None
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")))
    required = {"date", "property", "source", "landing", "sessions", "channel"}
    if not required.issubset(reader.fieldnames or []):
        return None
    # The source refreshes the last three days. Leave those out of the comparison window.
    cutoff = min(end, today - timedelta(days=3))
    first = cutoff - timedelta(days=27)
    if cutoff < start:
        return None
    totals: Counter[str] = Counter()
    landing: Counter[tuple[str, str]] = Counter()
    unknown_landing = 0
    excluded = 0
    seen: set[tuple[str, str, str, str, str]] = set()
    for row in reader:
        prop, day = row.get("property", ""), _day(row.get("date"))
        if prop not in selected:
            continue
        if day is None:
            return None
        if not max(start, first) <= day <= cutoff:
            continue
        source, channel = row.get("source", ""), row.get("channel", "")
        path = row.get("landing", "")
        count = _count(row.get("sessions"))
        key = (prop, day.isoformat(), source, channel, path)
        if count is None or key in seen:
            return None
        seen.add(key)
        engine = _source(source, channel)
        if engine is None:
            excluded += 1
            continue
        totals[engine] += count
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if not clean.startswith("/") or clean.startswith("//"):
            unknown_landing += count
            continue
        landing[(f"https://{site}{clean}", engine)] += count
    rows = [
        {"url": url, "engine": engine, "sessions": count}
        for (url, engine), count in sorted(landing.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        "period_start": max(start, first).isoformat(),
        "period_end": cutoff.isoformat(),
        "export_end": end.isoformat(),
        "coverage_complete": start <= first,
        "stale": not _fresh(end, today),
        "sessions_observed": sum(totals.values()),
        "sources": dict(sorted(totals.items())),
        "rows": rows[:ROW_LIMIT],
        "rows_truncated": max(0, len(rows) - ROW_LIMIT),
        "unknown_landing_sessions": unknown_landing,
        "excluded_unclassified_rows": excluded,
        "measure": "Reported AI referral sessions; not citations; GA4 may omit small counts.",
    }


def crawler_payload(
    site: str, snapshot: dict[str, Any], probes: dict[str, Any], today: date
) -> dict[str, Any] | None:
    if snapshot.get("site") != site:
        return None
    updated = _day(snapshot.get("updated"))
    blocked = snapshot.get("robots_blocked")
    urls = snapshot.get("sitemap_urls")
    if updated is None or updated > today or not isinstance(blocked, dict):
        return None
    complete = (
        snapshot.get("robots_status") == 200
        and snapshot.get("sitemap_complete") is True
        and isinstance(urls, list)
        and bool(urls)
        and _fresh(updated, today)
    )
    search_blocks: dict[str, Any] = {}
    policy_blocks: dict[str, Any] = {}
    for bot in ALL_TOKENS:
        if bot not in blocked:
            continue
        details = _object(blocked[bot])
        count = _count(details.get("urls"))
        if count is None or not isinstance(urls, list) or count > len(urls):
            complete = False
            continue
        if count:
            target = search_blocks if bot in SEARCH_TOKENS else policy_blocks
            target[bot] = {"urls": count, "example": str(details.get("example", ""))[:300]}
    # AEO's rows contain actual UA fetch responses, but not a per-agent observation time.
    # Preserve the snapshot as diagnostic context, never assert live crawler-IP access.
    home: dict[str, Any] = {}
    for key, raw in probes.items():
        url, separator, bot = key.rpartition("|")
        if (
            not separator
            or bot not in ALL_TOKENS
            or url.rstrip("/") != f"https://{site}"
            or not isinstance(raw, dict)
        ):
            continue
        home[bot] = {"status": raw.get("status"), "challenge": bool(raw.get("challenge"))}
    return {
        "snapshot_day": updated.isoformat(),
        "robots_status": snapshot.get("robots_status"),
        "coverage_complete": complete,
        "stale": not _fresh(updated, today),
        "sitemap_urls": len(urls) if isinstance(urls, list) else None,
        "search_blocks": search_blocks,
        "policy_blocks": policy_blocks,
        "checked_tokens": list(ALL_TOKENS) if complete else [],
        "stored_homepage_ua_probes": home,
        "ua_not_exported": sorted(set(ALL_TOKENS) - set(home)),
        "vantage_host_walled": _object(snapshot.get("vantage")).get("host_walled"),
        "measure": "AEO sitemap robots scan and stored UA responses; not verified bot-IP access.",
    }


def _record(
    site: str, kind: str, payload: dict[str, Any], repo: str, commit: str, now: str
) -> dict[str, Any]:
    # Hash the actual evidence, not the repository's unrelated commits.
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if kind == "ai_referrals":
        summary = f"{site}: {payload['sessions_observed']} reported AI referral sessions."
    else:
        summary = f"{site}: robots blocks for {len(payload['search_blocks'])} search tokens."
    return Evidence(
        evidence_id="aeo_" + hashlib.sha256(f"{site}|{kind}|{digest}".encode()).hexdigest()[:24],
        site_id=site,
        kind=kind,
        source="aeo_exports",
        summary=summary,
        observed_at=now,
        source_property=f"https://github.com/{repo}/tree/{commit}/data",
        payload_hash=digest,
        payload=payload,
    ).model_dump(mode="json")


@activity.defn
async def collect_aeo_export_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    settings = get_settings()
    repo = settings.coordination_aeo_repo
    empty: dict[str, Any] = {"evidence": [], "errors": []}
    if not settings.aeo_exports_enabled:
        return {**empty, "note": "AEO exports disabled."}
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return {**empty, "note": "AEO repository configuration invalid."}
    client = shared_client("aeo-exports", timeout=30.0)
    token = settings.coordination_token
    try:
        code, body = await _fetch(
            client, f"https://api.github.com/repos/{repo}/commits/main", token
        )
        commit = str(_decode(body).get("sha", "")) if code == 200 else ""
    except (httpx.HTTPError, ValueError):
        commit = ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return {**empty, "note": "AEO exports unavailable: no verified main commit."}
    gate = asyncio.Semaphore(6)

    async def read(path: str) -> bytes | None:
        async with gate:
            status, data = await _fetch(
                client, f"https://raw.githubusercontent.com/{repo}/{commit}/data/{path}", token
            )
            if status == 404:
                return None
            if status != 200:
                raise ValueError(f"{path}: HTTP {status}")
            return data

    today = datetime.now(UTC).date()
    now = datetime.now(UTC).isoformat()
    names = sorted({site_key(str(s.get("site") or "")) for s in sites} - {""})
    errors: list[str] = []
    records: list[dict[str, Any]] = []

    async def one(site: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9]+", site):
            return
        paths = (
            f"search/{site}/meta.json",
            f"search/{site}/ai_referrals.csv",
            f"crawl/{site}.json",
            f"crawl/{site}-rows.json",
        )
        results = await asyncio.gather(*(read(path) for path in paths), return_exceptions=True)
        bodies: list[bytes | None] = []
        for path, result in zip(paths, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, (httpx.HTTPError, ExportTooLarge, ValueError)):
                    raise result
                errors.append(f"{path}: {type(result).__name__}")
                bodies.append(None)
            else:
                bodies.append(result)
        try:
            referrals = referral_payload(site, _decode(bodies[0]), bodies[1], today)
            if referrals is not None:
                records.append(_record(site, "ai_referrals", referrals, repo, commit, now))
        except (ValueError, TypeError, csv.Error):
            errors.append(f"{site}: invalid AI referral export")
        try:
            crawl = crawler_payload(site, _decode(bodies[2]), _decode(bodies[3]), today)
            if crawl is not None:
                records.append(_record(site, "ai_crawler_access", crawl, repo, commit, now))
        except (ValueError, TypeError):
            errors.append(f"{site}: invalid crawler export")

    await asyncio.gather(*(one(site) for site in names))
    records.sort(key=lambda e: (e["site_id"], e["kind"]))
    return {
        "evidence": records,
        "note": f"AEO exports at {commit[:12]}: {len(records)} evidence items.",
        "errors": sorted(errors),
    }
