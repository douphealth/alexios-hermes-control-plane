"""Bounded, standards-aware technical probes.

Per site: robots.txt (parsed with urllib.robotparser: is Googlebot allowed?, declared sitemaps),
sitemaps discovered from robots.txt (fallback /sitemap_index.xml, /sitemap.xml), and a sample of
sitemap URLs (most recently modified first) checked with services/page_signals: status, redirect
chain, canonical (parsed from <head>, not grepped), meta robots and X-Robots-Tag. Everything is
capped (bytes, sitemaps, URLs, concurrency) so a large site cannot stall a run.
"""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import same_resource, site_key
from alexios_hermes_control_plane.services.page_signals import fetch_signals
from alexios_hermes_control_plane.services.safe_http import OutboundRefused, fetch, registered_hosts

MAX_BYTES = 5 * 1024 * 1024
MAX_SITEMAPS = 5
MAX_SITEMAP_URLS = 5000
SAMPLE_URLS = 20
PER_SITE_CONCURRENCY = 4
_URL_BLOCK = re.compile(r"<(url|sitemap)>(.*?)</\1>", re.S | re.I)
_LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.S | re.I)
_LASTMOD = re.compile(r"<lastmod>\s*(.*?)\s*</lastmod>", re.S | re.I)


def _evidence_id(site_id: str, payload: str) -> str:
    return "tech_" + hashlib.sha256(f"{site_id}|{payload}".encode()).hexdigest()[:24]


async def _get_text(
    client: httpx.AsyncClient, url: str, allowed_hosts: frozenset[str] | None = None
) -> tuple[int | None, str, str | None]:
    """(status, body streamed and capped at MAX_BYTES, error). Follows no redirects (reported,
    not hidden); only registered hosts on public addresses are requested (services/safe_http)."""
    hosts = allowed_hosts if allowed_hosts is not None else registered_hosts(get_settings())
    try:
        result = await fetch(
            client,
            url,
            allowed_hosts=hosts,
            max_bytes=MAX_BYTES,
            max_redirects=0,
            redirect_limit_error=False,
        )
    except OutboundRefused as exc:
        return None, "", f"OUTBOUND_REFUSED:{exc.reason}"
    except httpx.HTTPError as exc:
        return None, "", f"{type(exc).__name__}: {str(exc)[:200]}"
    if result.truncated:
        return None, "", "BODY_TRUNCATED"
    return result.status, result.text(), None


def parse_sitemap(xml: str, base: str) -> tuple[list[str], list[tuple[str, str]]]:
    """(child sitemaps, [(url, lastmod)]) from a sitemap index or urlset, same site only."""
    site = site_key(base)
    children: list[str] = []
    urls: list[tuple[str, str]] = []
    for kind, block in _URL_BLOCK.findall(xml):
        loc = _LOC.search(block)
        if not loc:
            continue
        url = loc.group(1).replace("&amp;", "&").strip()
        if urlsplit(url).scheme not in {"http", "https"} or site_key(url) != site:
            continue
        lastmod_match = _LASTMOD.search(block)
        lastmod = lastmod_match.group(1).strip() if lastmod_match else ""
        if kind.lower() == "sitemap":
            children.append(url)
        else:
            urls.append((url, lastmod))
    return children, urls


def _issues(signals: dict[str, Any], url: str, *, in_sitemap: bool) -> list[str]:
    if signals.get("error"):
        return [f"FETCH_ERROR:{signals['error']}"]
    issues: list[str] = []
    status = signals.get("status")
    if status != 200:
        issues.append(f"STATUS_{status}")
    if signals.get("redirects"):
        issues.append(f"REDIRECTS_{len(signals['redirects'])}")
    if signals.get("noindex"):
        issues.append("NOINDEX_IN_SITEMAP" if in_sitemap else "NOINDEX")
    if signals.get("canonical_count", 0) > 1:
        issues.append("MULTIPLE_CANONICALS")
    canonical = signals.get("canonical")
    final = signals.get("final_url") or url
    if status == 200 and canonical and not same_resource(canonical, final):
        issues.append("CANONICAL_POINTS_ELSEWHERE")
    if status == 200 and not canonical and "html" in (signals.get("content_type") or ""):
        issues.append("CANONICAL_MISSING")
    if not signals.get("googlebot_allowed", True):
        issues.append("BLOCKED_BY_ROBOTS_TXT")
    return issues


async def _site_probe(client: httpx.AsyncClient, base: str) -> dict[str, Any]:
    # The registry's hosts plus the site being probed (it comes from the registry too).
    hosts = registered_hosts(get_settings(), extra=[urlsplit(base).hostname or ""])
    robots_url = base + "/robots.txt"
    robots_status, robots_body, robots_error = await _get_text(client, robots_url, hosts)
    parser = RobotFileParser()
    parser.parse(robots_body.splitlines() if robots_status == 200 else [])
    declared = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots_body) if robots_status == 200 else []
    queue = declared[:MAX_SITEMAPS] or [base + "/sitemap_index.xml", base + "/sitemap.xml"]
    sitemaps: list[dict[str, Any]] = []
    sitemap_urls: list[tuple[str, str]] = []
    seen: set[str] = set()
    while queue and len(sitemaps) < MAX_SITEMAPS and len(sitemap_urls) < MAX_SITEMAP_URLS:
        sitemap = queue.pop(0)
        if sitemap in seen:
            continue
        seen.add(sitemap)
        status, body, error = await _get_text(client, sitemap, hosts)
        children, urls = parse_sitemap(body, base) if status == 200 else ([], [])
        sitemaps.append(
            {
                "url": sitemap,
                "status": status,
                "error": error,
                "urls": len(urls),
                "children": len(children),
            }
        )
        queue.extend(child for child in children if child not in seen)
        sitemap_urls.extend(urls[: MAX_SITEMAP_URLS - len(sitemap_urls)])
        if not declared and status == 200 and (urls or children):
            queue = [c for c in queue if c not in {base + "/sitemap.xml"}]

    latest = sorted(dict(sitemap_urls).items(), key=lambda item: item[1], reverse=True)
    sample = list(dict.fromkeys([base + "/"] + [url for url, _ in latest[:SAMPLE_URLS]]))
    gate = asyncio.Semaphore(PER_SITE_CONCURRENCY)

    async def check(url: str) -> dict[str, Any]:
        async with gate:
            signals = (await fetch_signals(client, url, hosts)).as_dict()
        signals["googlebot_allowed"] = parser.can_fetch("Googlebot", url)
        signals["issues"] = _issues(signals, url, in_sitemap=url != base + "/")
        return signals

    probes = list(await asyncio.gather(*(check(url) for url in sample)))
    return {
        "robots": {
            "url": robots_url,
            "status": robots_status,
            "error": robots_error,
            "sitemaps_declared": declared[:MAX_SITEMAPS],
            "homepage_allowed_for_googlebot": parser.can_fetch("Googlebot", base + "/"),
        },
        "sitemaps": sitemaps,
        "sitemap_urls_seen": len(sitemap_urls),
        "probes": probes,
        "limits": {
            "sitemaps": MAX_SITEMAPS,
            "sitemap_urls": MAX_SITEMAP_URLS,
            "sampled": SAMPLE_URLS,
        },
    }


@activity.defn
async def collect_technical_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    observed_at = datetime.now(UTC).isoformat()
    client = shared_client("technical-probe", timeout=20.0)
    targets: list[tuple[str, str]] = []
    for site in sites:
        site_id = str(site.get("site_id") or site.get("site") or "unknown")
        hostname = str(site.get("site") or "").strip().strip("/")
        if hostname:
            base = hostname if hostname.startswith("http") else f"https://{hostname}"
            targets.append((site_id, base.rstrip("/")))
    gate = asyncio.Semaphore(3)

    async def one(site_id: str, base: str) -> dict[str, Any] | str:
        async with gate:
            try:
                return await _site_probe(client, base)
            except Exception as exc:  # noqa: BLE001 - one site's failure is isolated
                return f"{site_id}: {type(exc).__name__}: {str(exc)[:200]}"

    results = await asyncio.gather(*(one(site_id, base) for site_id, base in targets))
    evidence: list[dict[str, Any]] = []
    errors: list[str] = []
    for (site_id, base), payload in zip(targets, results, strict=True):
        if isinstance(payload, str):
            errors.append(payload)
            continue
        probes = payload["probes"]
        if not any(probe.get("status") for probe in probes) and not payload["robots"]["status"]:
            # Nothing answered: from one vantage point an egress/DNS failure on our side looks the
            # same as a site outage, so this is a collection error, never evidence of either.
            errors.append(f"{site_id}: UNREACHABLE: no HTTP response from {base}")
            continue
        issue_counts: dict[str, int] = {}
        for probe in probes:
            for issue in probe["issues"]:
                key = issue.split(":", 1)[0]
                issue_counts[key] = issue_counts.get(key, 0) + 1
        payload["issue_counts"] = issue_counts
        issues_text = ", ".join(f"{k}={v}" for k, v in sorted(issue_counts.items())) or "none"
        summary = (
            f"Technical probe for {site_id}: {len(probes)} URLs checked "
            f"(homepage {probes[0].get('status') or 'ERR'}), robots.txt "
            f"{payload['robots']['status'] or 'ERR'}, {payload['sitemap_urls_seen']} sitemap "
            f"URLs; issues: {issues_text}."
        )
        digest_seed = json.dumps(
            {"base": base, "payload": payload}, sort_keys=True, separators=(",", ":"), default=str
        )
        record = Evidence(
            evidence_id=_evidence_id(site_id, digest_seed),
            source="live_http_probe",
            summary=summary,
            site_id=site_id,
            kind="technical_health",
            observed_at=observed_at,
            source_property=base,
            payload_hash=hashlib.sha256(digest_seed.encode()).hexdigest(),
            payload=payload,
        )
        evidence.append(record.model_dump(mode="json"))
    return {
        "evidence": evidence,
        "note": f"Bounded technical probes for {len(evidence)} sites.",
        "errors": errors,
    }
