"""First-party evidence collection activities.

All network and credential reads live in activities so Temporal workflow replay remains
deterministic. GSC evidence is read-only and normalized into stable Evidence records.
"""

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import Evidence
from alexios_hermes_control_plane.services.http import shared_client

_GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
_GSC_QUERY_BASE = "https://searchconsole.googleapis.com/webmasters/v3/sites"
_GSC_PAGE_SIZE = 25000  # Search Analytics API maximum rowLimit per request


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode()).hexdigest()


def _evidence_id(site_id: str, kind: str, start: date, end: date, payload_hash: str) -> str:
    seed = f"gsc|{site_id}|{kind}|{start.isoformat()}|{end.isoformat()}|{payload_hash}"
    return "gsc_" + hashlib.sha256(seed.encode()).hexdigest()[:24]


def _credentials_token(service_account_file: str) -> str:
    path = Path(service_account_file).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"GSC service-account file not found: {path}")
    credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(path), scopes=[_GSC_SCOPE]
    )
    credentials.refresh(Request())
    token = credentials.token
    if not token:
        raise RuntimeError("GSC service-account token refresh returned no token")
    return str(token)


async def _query_search_analytics(
    client: httpx.AsyncClient,
    token: str,
    property_id: str,
    start: date,
    end: date,
    dimensions: list[str],
    row_limit: int,
    start_row: int = 0,
) -> dict[str, Any]:
    url = f"{_GSC_QUERY_BASE}/{quote(property_id, safe='')}/searchAnalytics/query"
    body: dict[str, Any] = {
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "rowLimit": row_limit,
        "dataState": "final",
    }
    if dimensions:  # no dimensions = one property-level aggregate row (the report's totals)
        body["dimensions"] = dimensions
    if start_row:
        body["startRow"] = start_row
    response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise TypeError("GSC Search Analytics response was not an object")
    return data


async def _query_all(
    client: httpx.AsyncClient,
    token: str,
    property_id: str,
    start: date,
    end: date,
    dimensions: list[str],
    max_rows: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Page through results with startRow. Returns (rows, complete); complete=False means the
    max_rows cap was reached and more rows may exist."""
    page_size = min(_GSC_PAGE_SIZE, max_rows)
    rows: list[dict[str, Any]] = []
    while len(rows) < max_rows:
        data = await _query_search_analytics(
            client, token, property_id, start, end, dimensions, page_size, len(rows)
        )
        batch = data.get("rows") or []
        if not isinstance(batch, list):
            raise TypeError("GSC rows were not a list")
        rows.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < page_size:
            return rows[:max_rows], True
    return rows[:max_rows], False


async def _property_totals(
    client: httpx.AsyncClient, token: str, property_id: str, start: date, end: date
) -> dict[str, Any]:
    """Property-level totals (all pages and queries, including anonymized ones), not a sum of
    the top rows. No row means no recorded impressions: counts are 0, ratios are undefined."""
    data = await _query_search_analytics(client, token, property_id, start, end, [], 1)
    rows = [row for row in data.get("rows") or [] if isinstance(row, dict)]
    if not rows:
        return {"clicks": 0.0, "impressions": 0.0, "ctr": None, "position": None, "rows": 0}
    row = rows[0]
    impressions = float(row.get("impressions", 0.0))
    return {
        "clicks": round(float(row.get("clicks", 0.0)), 4),
        "impressions": round(impressions, 4),
        "ctr": round(float(row["ctr"]), 6) if impressions and "ctr" in row else None,
        "position": round(float(row["position"]), 4) if impressions and "position" in row else None,
        "rows": 1,
    }


def _select_rows(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Top rows by clicks plus top rows by impressions: keeps high-impression, low-CTR
    opportunities that a clicks-only cut would drop."""
    by_clicks = sorted(rows, key=lambda r: (-r["clicks"], -r["impressions"]))[:limit]
    by_impressions = sorted(rows, key=lambda r: (-r["impressions"], -r["clicks"]))[:limit]
    seen: set[str] = set()
    selected: list[dict[str, Any]] = []
    for row in by_clicks + by_impressions:
        key = json.dumps(row, sort_keys=True)
        if key not in seen:
            seen.add(key)
            selected.append(row)
    return selected


def _totals(rows: list[dict[str, Any]]) -> dict[str, float | None]:
    """Sum of the given rows (a lower bound of property totals when rows are a top-N cut)."""
    clicks = sum(float(row.get("clicks", 0.0)) for row in rows)
    impressions = sum(float(row.get("impressions", 0.0)) for row in rows)
    weighted_position = sum(
        float(row.get("position", 0.0)) * float(row.get("impressions", 0.0)) for row in rows
    )
    return {
        "clicks": round(clicks, 4),
        "impressions": round(impressions, 4),
        "ctr": round(clicks / impressions, 6) if impressions else None,
        "position": round(weighted_position / impressions, 4) if impressions else None,
    }


def _delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None or previous == 0:
        return None
    return round((current - previous) / previous, 6)


def _change(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return round(current - previous, 4)


def gsc_windows(today: date, lookback_days: int, lag_days: int) -> dict[str, date]:
    """Current and previous windows of equal length that end on finalized data."""
    current_end = today - timedelta(days=lag_days)
    current_start = current_end - timedelta(days=lookback_days - 1)
    previous_end = current_start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=lookback_days - 1)
    return {
        "current_start": current_start,
        "current_end": current_end,
        "previous_start": previous_start,
        "previous_end": previous_end,
    }


def _normalize_rows(rows: object, key_name: str) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    normalized: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        keys = row.get("keys", [])
        key = str(keys[0]) if isinstance(keys, list) and keys else ""
        normalized.append(
            {
                key_name: key,
                "clicks": float(row.get("clicks", 0.0)),
                "impressions": float(row.get("impressions", 0.0)),
                "ctr": float(row.get("ctr", 0.0)),
                "position": float(row.get("position", 0.0)),
            }
        )
    return normalized


def _make_evidence(
    *,
    site_id: str,
    kind: str,
    property_id: str,
    start: date,
    end: date,
    summary: str,
    payload: dict[str, Any],
    observed_at: str,
) -> dict[str, Any]:
    digest = _payload_hash(payload)
    evidence = Evidence(
        evidence_id=_evidence_id(site_id, kind, start, end, digest),
        source="google_search_console",
        summary=summary,
        site_id=site_id,
        kind=kind,
        observed_at=observed_at,
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        source_property=property_id,
        payload_hash=digest,
        payload=payload,
    )
    return evidence.model_dump(mode="json")


async def _site_evidence(
    client: httpx.AsyncClient,
    token: str,
    site: dict[str, str],
    windows: dict[str, date],
    observed_at: str,
) -> tuple[list[dict[str, Any]], str | None]:
    settings = get_settings()
    site_id = str(site.get("site_id") or site.get("site") or "unknown")
    property_id = str(site.get("gsc_property") or "")
    if not property_id:
        return [], f"{site_id}: missing gsc_property"
    current_start, current_end = windows["current_start"], windows["current_end"]
    try:
        (
            current_totals,
            previous_totals,
            (pages, pages_complete),
            (queries, queries_complete),
        ) = await asyncio.gather(
            _property_totals(client, token, property_id, current_start, current_end),
            _property_totals(
                client, token, property_id, windows["previous_start"], windows["previous_end"]
            ),
            _query_all(
                client,
                token,
                property_id,
                current_start,
                current_end,
                ["page"],
                settings.gsc_max_rows,
            ),
            _query_all(
                client,
                token,
                property_id,
                current_start,
                current_end,
                ["query"],
                settings.gsc_max_rows,
            ),
        )
    except (httpx.HTTPError, TypeError, ValueError) as exc:
        return [], f"{site_id}: {type(exc).__name__}: {str(exc)[:240]}"

    page_rows = _normalize_rows(pages, "page")
    query_rows = _normalize_rows(queries, "query")
    window = {
        "data_state": "final",
        "current": [current_start.isoformat(), current_end.isoformat()],
        "previous": [windows["previous_start"].isoformat(), windows["previous_end"].isoformat()],
    }
    summary_payload = {
        "window": window,
        "totals_source": "property_aggregate",
        "current": current_totals,
        "previous": previous_totals,
        "delta": {
            "clicks_pct": _delta(current_totals["clicks"], previous_totals["clicks"]),
            "impressions_pct": _delta(
                current_totals["impressions"], previous_totals["impressions"]
            ),
            "ctr_pct": _delta(current_totals["ctr"], previous_totals["ctr"]),
            "position_change": _change(current_totals["position"], previous_totals["position"]),
        },
    }
    ctr = current_totals["ctr"]
    position = current_totals["position"]
    summary_text = (
        f"GSC {settings.gsc_lookback_days}-day final data for {site_id} "
        f"({current_start.isoformat()}..{current_end.isoformat()}): "
        f"{current_totals['clicks']:.0f} clicks, {current_totals['impressions']:.0f} impressions, "
        f"CTR {'n/a' if ctr is None else f'{ctr:.2%}'}, "
        f"avg position {'n/a' if position is None else f'{position:.2f}'}."
    )
    records = [
        _make_evidence(
            site_id=site_id,
            kind="search_performance_summary",
            property_id=property_id,
            start=current_start,
            end=current_end,
            summary=summary_text,
            payload=summary_payload,
            observed_at=observed_at,
        )
    ]
    for kind, rows, complete, label in (
        ("top_pages", page_rows, pages_complete, "pages"),
        ("top_queries", query_rows, queries_complete, "queries"),
    ):
        selected = _select_rows(rows, settings.gsc_row_limit)
        payload = {
            "window": window,
            "rows": selected,
            "coverage": {
                "fetched_rows": len(rows),
                "complete": complete,
                "max_rows": settings.gsc_max_rows,
                "selected": len(selected),
                "selection": "top by clicks + top by impressions",
            },
        }
        records.append(
            _make_evidence(
                site_id=site_id,
                kind=kind,
                property_id=property_id,
                start=current_start,
                end=current_end,
                summary=(
                    f"GSC {label} for {site_id}: {len(selected)} of {len(rows)} fetched rows"
                    f"{'' if complete else ' (row cap reached; more exist)'}."
                ),
                payload=payload,
                observed_at=observed_at,
            )
        )
    return records, None


@activity.defn
async def collect_gsc_evidence(sites: list[dict[str, str]]) -> dict[str, Any]:
    settings = get_settings()
    if not settings.gsc_service_account_file:
        return {
            "evidence": [],
            "note": "GSC connector disabled: GSC_SERVICE_ACCOUNT_FILE is not configured.",
            "errors": [],
        }

    token = await asyncio.to_thread(_credentials_token, settings.gsc_service_account_file)
    windows = gsc_windows(
        datetime.now(UTC).date(), settings.gsc_lookback_days, settings.gsc_final_lag_days
    )
    observed_at = datetime.now(UTC).isoformat()
    selected_sites = sites[: settings.gsc_max_sites_per_run]
    client = shared_client("gsc", timeout=45.0)
    gate = asyncio.Semaphore(4)

    async def one(site: dict[str, str]) -> tuple[list[dict[str, Any]], str | None]:
        async with gate:
            return await _site_evidence(client, token, site, windows, observed_at)

    results = await asyncio.gather(*(one(site) for site in selected_sites))
    evidence = [record for records, _ in results for record in records]
    errors = [error for _, error in results if error]
    note = (
        f"GSC final-data evidence for {len(selected_sites)} configured sites "
        f"(window ends {windows['current_end'].isoformat()}); "
        f"{len(evidence)} evidence records produced."
    )
    if errors:
        note += f" {len(errors)} site-level connector errors were isolated."
    return {"evidence": evidence, "note": note, "errors": errors}
