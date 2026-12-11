import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import asyncpg  # type: ignore[import-untyped]
import httpx
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from temporalio import activity

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites
from alexios_hermes_control_plane.schemas.execution import MutationReceipt, WordPressMutation

_GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
_GSC_QUERY_BASE = "https://searchconsole.googleapis.com/webmasters/v3/sites"
_WINDOWS = (7, 14, 28)
_GSC_FINALITY_LAG_DAYS = 3
# An incomplete window (Search Console has not reported every day yet) stays due this many days
# before it is recorded as INCOMPLETE_WINDOW with no metrics.
_INCOMPLETE_GRACE_DAYS = 14

# Window statuses. Missing data is never written as 0: metrics are None unless Search Console
# reported them.
# OK: the page has a row in a fully reported window.
# NO_PAGE_DATA: complete window, no row for this exact URL (no impressions, or a URL variant).
# INCOMPLETE_WINDOW: Search Console has not reported every day of the window.
# LEGACY_BASELINE: captured before this fix, zero-filled and possibly from non-final days.
STATUS_OK = "OK"
STATUS_NO_PAGE_DATA = "NO_PAGE_DATA"
STATUS_INCOMPLETE = "INCOMPLETE_WINDOW"
STATUS_LEGACY = "LEGACY_BASELINE"


def _credentials_token(service_account_file: str) -> str:
    path = Path(service_account_file).expanduser()
    credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(path), scopes=[_GSC_SCOPE]
    )
    credentials.refresh(Request())
    if not credentials.token:
        raise RuntimeError("GSC token refresh returned no token")
    return str(credentials.token)


def _property_for_site(site_id: str) -> str:
    sites = load_portfolio_sites(get_settings().portfolio_sites_json)
    matches = [item for item in sites if str(item.get("site_id")) == site_id]
    if len(matches) != 1:
        raise ValueError(f"Expected one portfolio site for site_id={site_id}")
    property_id = str(matches[0].get("gsc_property") or "")
    if not property_id:
        raise ValueError(f"Missing GSC property for site_id={site_id}")
    return property_id


def _finalized_window(today: date, window_days: int) -> tuple[date, date]:
    """The latest `window_days` window ending on a day Search Console has finalized (today - 3)."""
    end = today - timedelta(days=_GSC_FINALITY_LAG_DAYS)
    return end - timedelta(days=window_days - 1), end


def _rows_to_metrics(rows: Any) -> dict[str, float | None] | None:
    """Metrics of the first Search Console row, or None when there is no row: no data is not zero.
    CTR and position exist only with impressions; without them they are None, never 0."""
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    clicks = float(row.get("clicks") or 0.0)
    impressions = float(row.get("impressions") or 0.0)
    ctr = row.get("ctr")
    position = row.get("position")
    return {
        "clicks": clicks,
        "impressions": impressions,
        "ctr": float(ctr) if impressions > 0 and ctr is not None else None,
        "position": float(position) if impressions > 0 and position is not None else None,
    }


def _window_status(days_reported: int, span: int, metrics: dict[str, float | None] | None) -> str:
    if days_reported < span:
        return STATUS_INCOMPLETE
    return STATUS_OK if metrics is not None else STATUS_NO_PAGE_DATA


def _window_record(
    start: date, end: date, days_reported: int, metrics: dict[str, float | None] | None
) -> dict[str, Any]:
    span = (end - start).days + 1
    status = _window_status(days_reported, span, metrics)
    usable = metrics if status == STATUS_OK else None
    return {
        "status": status,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "days_reported": days_reported,
        "clicks": usable["clicks"] if usable else None,
        "impressions": usable["impressions"] if usable else None,
        "ctr": usable["ctr"] if usable else None,
        "position": usable["position"] if usable else None,
    }


def _baseline_window(raw_baseline: Any, window_days: int) -> dict[str, Any]:
    """One window of a stored baseline. Baselines from before this fix carry no status: their
    zeros may be missing data and their window ended on non-final days, so only positive values
    are kept from them."""
    if isinstance(raw_baseline, str):
        raw_baseline = json.loads(raw_baseline or "{}")
    window = raw_baseline.get(str(window_days)) if isinstance(raw_baseline, dict) else None
    if not isinstance(window, dict):
        return {
            "status": STATUS_INCOMPLETE,
            "clicks": None,
            "impressions": None,
            "ctr": None,
            "position": None,
        }
    if "status" in window:
        return window

    def positive(key: str) -> float | None:
        value = window.get(key)
        return float(value) if isinstance(value, int | float) and value > 0 else None

    return {
        "status": STATUS_LEGACY,
        "clicks": positive("clicks"),
        "impressions": positive("impressions"),
        "ctr": positive("ctr"),
        "position": positive("position"),
    }


def baseline_measurable(baseline: Any) -> bool:
    """True when at least one baseline window has the page's own data: a change without one
    cannot be measured."""
    if not isinstance(baseline, dict):
        return False
    return any(
        isinstance(window, dict) and window.get("status") == STATUS_OK
        for window in baseline.values()
    )


def _ratio_delta(current: float | None, baseline: float | None) -> float | None:
    if current is None or baseline is None or baseline <= 0:
        return None
    return round((current - baseline) / baseline, 6)


def _outcome_delta(metrics: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float | None]:
    position_change = None
    if metrics.get("position") is not None and baseline.get("position") is not None:
        position_change = round(float(metrics["position"]) - float(baseline["position"]), 4)
    return {
        "clicks_pct": _ratio_delta(metrics.get("clicks"), baseline.get("clicks")),
        "impressions_pct": _ratio_delta(metrics.get("impressions"), baseline.get("impressions")),
        "ctr_pct": _ratio_delta(metrics.get("ctr"), baseline.get("ctr")),
        "position_change": position_change,
    }


async def _days_reported(
    client: httpx.AsyncClient, token: str, property_id: str, start: date, end: date
) -> int:
    """Days in [start, end] for which the whole property has final Search Console data."""
    endpoint = f"{_GSC_QUERY_BASE}/{quote(property_id, safe='')}/searchAnalytics/query"
    response = await client.post(
        endpoint,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "dimensions": ["date"],
            "rowLimit": 1000,
            "dataState": "final",
        },
    )
    response.raise_for_status()
    data = response.json()
    rows = data.get("rows", []) if isinstance(data, dict) else []
    return len(rows) if isinstance(rows, list) else 0


async def _url_metrics(
    client: httpx.AsyncClient,
    token: str,
    property_id: str,
    target_url: str,
    start: date,
    end: date,
) -> dict[str, float | None] | None:
    endpoint = f"{_GSC_QUERY_BASE}/{quote(property_id, safe='')}/searchAnalytics/query"
    response = await client.post(
        endpoint,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "dimensions": ["page"],
            "dimensionFilterGroups": [
                {"filters": [{"dimension": "page", "operator": "equals", "expression": target_url}]}
            ],
            "rowLimit": 10,
            "dataState": "final",
        },
    )
    response.raise_for_status()
    data = response.json()
    rows = data.get("rows", []) if isinstance(data, dict) else []
    return _rows_to_metrics(rows)


@activity.defn
async def capture_gsc_baselines(site_id: str, target_url: str) -> dict[str, Any]:
    settings = get_settings()
    if not settings.gsc_service_account_file:
        return {}
    token = await asyncio.to_thread(_credentials_token, settings.gsc_service_account_file)
    property_id = _property_for_site(site_id)
    today = datetime.now(UTC).date()
    baselines: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=45.0) as client:
        for window in _WINDOWS:
            start, end = _finalized_window(today, window)
            days = await _days_reported(client, token, property_id, start, end)
            metrics = await _url_metrics(client, token, property_id, target_url, start, end)
            baselines[str(window)] = _window_record(start, end, days, metrics)
    return baselines


@activity.defn
async def record_autonomous_mutation(
    workflow_id: str,
    mutation_payload: dict[str, Any],
    receipt_payload: dict[str, Any],
    baseline: dict[str, Any],
) -> None:
    settings = get_settings()
    mutation = WordPressMutation.model_validate(mutation_payload)
    receipt = MutationReceipt.model_validate(receipt_payload)
    connection = await asyncpg.connect(settings.database_url)
    try:
        await connection.execute(
            """
            INSERT INTO autonomous_mutations(
                mutation_id, workflow_id, site_id, target_url, post_id, mutation_type,
                status, evidence_ids, before_sha256, after_sha256, backup_path,
                baseline_json, rolled_back
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10,$11,$12::jsonb,$13)
            ON CONFLICT (mutation_id) DO UPDATE SET
                status=EXCLUDED.status,
                after_sha256=EXCLUDED.after_sha256,
                backup_path=EXCLUDED.backup_path,
                baseline_json=EXCLUDED.baseline_json,
                rolled_back=EXCLUDED.rolled_back
            """,
            mutation.mutation_id,
            workflow_id,
            mutation.site_id,
            mutation.target_url,
            mutation.post_id,
            mutation.mutation_type.value,
            receipt.status,
            json.dumps(mutation.evidence_ids),
            receipt.before_sha256,
            receipt.after_sha256,
            receipt.backup_path,
            json.dumps(baseline),
            receipt.rolled_back,
        )
    finally:
        await connection.close()


@activity.defn
async def list_due_measurements(limit: int = 50) -> list[dict[str, Any]]:
    settings = get_settings()
    connection = await asyncpg.connect(settings.database_url)
    try:
        rows = await connection.fetch(
            """
            WITH windows(window_days) AS (VALUES (7), (14), (28))
            SELECT m.mutation_id, m.site_id, m.target_url, m.applied_at,
                   m.baseline_json, w.window_days
            FROM autonomous_mutations m
            CROSS JOIN windows w
            LEFT JOIN autonomous_measurements x
              ON x.mutation_id=m.mutation_id AND x.window_days=w.window_days
            WHERE m.status='VALIDATED'
              AND m.rolled_back=false
              AND x.id IS NULL
              AND m.applied_at <= now() - ((w.window_days + $1) * interval '1 day')
            ORDER BY m.applied_at ASC, w.window_days ASC
            LIMIT $2
            """,
            _GSC_FINALITY_LAG_DAYS,
            limit,
        )
        return [dict(row) for row in rows]
    finally:
        await connection.close()


@activity.defn
async def measure_and_record_outcome(item: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    service_file = settings.gsc_service_account_file
    if not service_file:
        raise RuntimeError("GSC_SERVICE_ACCOUNT_FILE is required for outcome measurement")
    site_id = str(item["site_id"])
    target_url = str(item["target_url"])
    window_days = int(item["window_days"])
    applied_at = item["applied_at"]
    if not isinstance(applied_at, datetime):
        raise TypeError("applied_at must be a datetime")
    start = applied_at.astimezone(UTC).date() + timedelta(days=1)
    end = start + timedelta(days=window_days - 1)
    today = datetime.now(UTC).date()
    if end > _finalized_window(today, 1)[1]:
        return {
            "mutation_id": str(item["mutation_id"]),
            "window_days": window_days,
            "status": "NOT_DUE",
            "recorded": False,
        }
    token = await asyncio.to_thread(_credentials_token, service_file)
    property_id = _property_for_site(site_id)
    async with httpx.AsyncClient(timeout=45.0) as client:
        days = await _days_reported(client, token, property_id, start, end)
        page_metrics = await _url_metrics(client, token, property_id, target_url, start, end)
    window = _window_record(start, end, days, page_metrics)
    if window["status"] == STATUS_INCOMPLETE and (today - end).days <= _INCOMPLETE_GRACE_DAYS:
        # Search Console has not reported every day yet: stays due, nothing is written.
        return {
            "mutation_id": str(item["mutation_id"]),
            "window_days": window_days,
            "status": STATUS_INCOMPLETE,
            "days_reported": days,
            "recorded": False,
        }
    metrics = {key: window[key] for key in ("clicks", "impressions", "ctr", "position")}
    baseline = _baseline_window(item.get("baseline_json") or {}, window_days)
    baseline_metrics = {
        key: baseline.get(key) for key in ("clicks", "impressions", "ctr", "position")
    }
    delta = _outcome_delta(metrics, baseline_metrics)
    status = window["status"]

    connection = await asyncpg.connect(settings.database_url)
    try:
        await connection.execute(
            """
            INSERT INTO autonomous_measurements(
                mutation_id, window_days, period_start, period_end,
                clicks, impressions, ctr, position,
                baseline_clicks, baseline_impressions, baseline_ctr, baseline_position,
                delta_json, status, baseline_status, days_reported
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14,$15,$16)
            ON CONFLICT (mutation_id, window_days) DO NOTHING
            """,
            str(item["mutation_id"]),
            window_days,
            start,
            end,
            metrics["clicks"],
            metrics["impressions"],
            metrics["ctr"],
            metrics["position"],
            baseline_metrics["clicks"],
            baseline_metrics["impressions"],
            baseline_metrics["ctr"],
            baseline_metrics["position"],
            json.dumps(delta),
            status,
            str(baseline.get("status") or STATUS_INCOMPLETE),
            days,
        )
    finally:
        await connection.close()
    return {
        "mutation_id": str(item["mutation_id"]),
        "site_id": site_id,
        "target_url": target_url,
        "window_days": window_days,
        "status": status,
        "baseline_status": baseline.get("status"),
        "metrics": metrics,
        "baseline": baseline_metrics,
        "delta": delta,
        "recorded": True,
    }


@activity.defn
async def recent_outcome_memory(limit: int = 30) -> list[dict[str, Any]]:
    settings = get_settings()
    connection = await asyncpg.connect(settings.database_url)
    try:
        rows = await connection.fetch(
            """
            SELECT m.site_id, m.target_url, m.mutation_type, x.window_days, x.delta_json,
                   x.status, x.baseline_status
            FROM autonomous_measurements x
            JOIN autonomous_mutations m ON m.mutation_id=x.mutation_id
            ORDER BY x.measured_at DESC
            LIMIT $1
            """,
            limit,
        )
        return [dict(row) for row in rows]
    finally:
        await connection.close()
