"""Read-only Index Engine evidence (douphealth/index-engine dashboard API).

Contract, verified against index-engine main (dashboard/lib/auth.js READ_ROUTES, engine/publish.py
`build`): a GET-only bearer READ_TOKEN may read `GET /api/data/summary`, which returns
`{generated_at, evidence_schema: 2, sites: [{site, urls, counts, flags, data_health, ...}]}`.
This adapter calls nothing else, never writes, and turns each portfolio site's summary entry into
one Evidence item. A schema other than 2 is a collection error, never a guess.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key

SUMMARY_PATH = "/api/data/summary"
SUPPORTED_SCHEMA = 2
STALE_HOURS = 72
# Per-site summary fields that carry decision signal; the rest (setup, onboarding, sitemaps...)
# are operational detail for the Index Engine dashboard.
_SIGNAL_FIELDS = (
    "urls",
    "counts",
    "conflicts",
    "excluded",
    "flags",
    "data_health",
    "traffic",
    "crawl",
    "opportunities",
    "recovery",
    "link_gaps",
    "ai_access",
    "trust_risk",
    "heavy_pages",
    "schema_errors",
    "revival_headline",
    "diagnosis",
)


class IndexEngineSite(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    urls: int | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    flags: dict[str, int] = Field(default_factory=dict)
    disabled: bool = False


class IndexEngineSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    generated_at: str
    evidence_schema: int
    sites: list[IndexEngineSite]


def _age_hours(generated_at: str, now: datetime) -> float | None:
    try:
        stamp = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return round((now - stamp).total_seconds() / 3600, 1)


def summary_evidence(
    summary: IndexEngineSummary,
    portfolio_sites: list[dict[str, str]],
    base_url: str,
    now: datetime,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Evidence for the portfolio's sites present in the summary, plus coverage errors."""
    by_key = {site_key(entry.site): entry for entry in summary.sites}
    age = _age_hours(summary.generated_at, now)
    stale = age is None or age > STALE_HOURS
    evidence: list[dict[str, Any]] = []
    errors: list[str] = []
    for site in portfolio_sites:
        name = str(site.get("site") or "").strip()
        if not name:
            continue
        entry = by_key.get(site_key(name))
        if entry is None:
            errors.append(f"index_engine: {name}: not in the Index Engine summary")
            continue
        if entry.disabled:
            errors.append(f"index_engine: {name}: disabled in the Index Engine")
            continue
        raw = entry.model_dump(mode="json")
        payload = {field: raw[field] for field in _SIGNAL_FIELDS if field in raw}
        payload["generated_at"] = summary.generated_at
        payload["age_hours"] = age
        payload["stale"] = stale
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        counts = ", ".join(f"{k}={v}" for k, v in sorted(entry.counts.items())) or "none"
        top_flags = sorted(entry.flags.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        flags = ", ".join(f"{k}={v}" for k, v in top_flags) or "none"
        freshness = f"STALE ({age} h old)" if stale else f"{age} h old"
        record = Evidence(
            evidence_id="ie_"
            + hashlib.sha256(f"{site_key(name)}|{digest}".encode()).hexdigest()[:24],
            source="index_engine",
            summary=(
                f"Index Engine for {name} ({freshness}): {entry.urls} URLs; buckets: {counts}; "
                f"top flags: {flags}."
            ),
            site_id=site_key(name),
            kind="index_health",
            observed_at=now.isoformat(),
            source_property=base_url + SUMMARY_PATH,
            payload_hash=digest,
            payload=payload,
        )
        evidence.append(record.model_dump(mode="json"))
    return evidence, errors


async def fetch_summary(client: httpx.AsyncClient, base_url: str, token: str) -> Any:
    response = await client.get(
        base_url + SUMMARY_PATH,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    response.raise_for_status()
    return response.json()


@activity.defn
async def collect_index_engine_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    settings = get_settings()
    base_url = (settings.index_engine_url or "").rstrip("/")
    token = settings.index_engine_read_token or ""
    if not base_url or not token:
        return {
            "evidence": [],
            "note": "Index Engine unavailable: INDEX_ENGINE_URL/INDEX_ENGINE_READ_TOKEN not set.",
            "errors": [],
        }
    if not base_url.startswith("https://"):
        return {
            "evidence": [],
            "note": "Index Engine unavailable.",
            "errors": ["index_engine: INDEX_ENGINE_URL must use https"],
        }
    client = shared_client("index-engine", timeout=30.0)
    try:
        raw = await fetch_summary(client, base_url, token)
        summary = IndexEngineSummary.model_validate(raw)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return {
            "evidence": [],
            "note": "Index Engine read failed.",
            "errors": [f"index_engine: HTTP {code} from {SUMMARY_PATH}"],
        }
    except (httpx.HTTPError, ValueError, ValidationError) as exc:
        return {
            "evidence": [],
            "note": "Index Engine read failed.",
            "errors": [f"index_engine: {type(exc).__name__}: {str(exc)[:200]}"],
        }
    if summary.evidence_schema != SUPPORTED_SCHEMA:
        return {
            "evidence": [],
            "note": "Index Engine schema not supported.",
            "errors": [
                f"index_engine: evidence_schema {summary.evidence_schema} != {SUPPORTED_SCHEMA}"
            ],
        }
    evidence, errors = summary_evidence(summary, sites, base_url, datetime.now(UTC))
    return {
        "evidence": evidence,
        "note": f"Index Engine summary ({summary.generated_at}) for {len(evidence)} sites.",
        "errors": errors,
    }
