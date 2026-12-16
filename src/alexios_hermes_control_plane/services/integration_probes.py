"""Integration probes: a status is VERIFIED only after a real, read-only call succeeded.

Configured credentials alone never make an integration healthy. Each probe makes one bounded
authenticated read (or, for models, reads the gateway's own record of real calls) and reports:
  VERIFIED        the call succeeded and returned what the contract promises;
  DEGRADED        it answered but something the control plane relies on is missing or stale;
  FAILED          the call failed (auth, network, contract);
  NOT_CONFIGURED  nothing to probe (no credentials / no endpoint);
  UNVERIFIED      configured but there is nothing to verify yet (e.g. no model call in 24 h).
Probe detail never contains secrets or URLs with tokens: errors carry the exception type only.
Probes run in the worker image (`ahcp-probe-integrations`, and every PROBE_SECONDS from the
autonomous scheduler), never in the API process, which holds no integration credentials.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.schemas.common import RunMode
from alexios_hermes_control_plane.services import change_control, integration_health
from alexios_hermes_control_plane.services.http import shared_client
from alexios_hermes_control_plane.services.identity import site_key

logger = logging.getLogger(__name__)
PROBE_SECONDS = 1800
GSC_SITES = "https://searchconsole.googleapis.com/webmasters/v3/sites"
TELEGRAM_GET_ME = "https://api.telegram.org/bot{token}/getMe"
ACE_STALE_DAYS = 7

Result = dict[str, Any]


def _result(
    integration: str, scope: str, status: str, detail: str, latency_ms: int | None = None
) -> Result:
    return {
        "integration": integration,
        "scope": scope,
        "status": status,
        "detail": detail[:400],
        "latency_ms": latency_ms,
    }


async def _timed[T](call: Awaitable[T]) -> tuple[T, int]:
    started = time.monotonic()
    value = await call
    return value, int((time.monotonic() - started) * 1000)


async def probe_postgres(settings: Settings) -> list[Result]:
    try:
        connection_pool = await db.pool()
        _, ms = await _timed(connection_pool.fetchval("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        return [_result("postgres", "*", "FAILED", type(exc).__name__)]
    return [_result("postgres", "*", "VERIFIED", "SELECT 1 answered", ms)]


async def probe_wordpress(settings: Settings) -> list[Result]:
    from alexios_hermes_control_plane.activities import wordpress

    registry = wordpress._site_registry(RunMode.PRODUCTION_APPROVED)
    if not registry:
        return [_result("wordpress", "*", "NOT_CONFIGURED", "WORDPRESS_SITES_JSON is empty")]
    results: list[Result] = []
    for site_id, site in sorted(registry.items()):
        client = wordpress._client(site, RunMode.PRODUCTION_APPROVED)
        try:
            response, ms = await _timed(
                client.get(f"{site['base_url']}/wp-json/wp/v2/users/me", params={"context": "edit"})
            )
        except httpx.HTTPError as exc:
            results.append(_result("wordpress", site_id, "FAILED", type(exc).__name__))
            continue
        if response.status_code in (401, 403):
            results.append(
                _result(
                    "wordpress", site_id, "FAILED", f"auth rejected (HTTP {response.status_code})"
                )
            )
            continue
        if response.status_code != 200:
            results.append(_result("wordpress", site_id, "FAILED", f"HTTP {response.status_code}"))
            continue
        try:
            me = response.json()
        except ValueError:
            me = None
        capabilities = me.get("capabilities") if isinstance(me, dict) else None
        can_edit = isinstance(capabilities, dict) and bool(capabilities.get("edit_posts"))
        problem = await wordpress.conditional_support(site, RunMode.PRODUCTION_APPROVED)
        if not can_edit:
            status, detail = "DEGRADED", "authenticated, but the user cannot edit_posts"
        elif problem:
            status, detail = "DEGRADED", f"authenticated; writes refused: {problem}"
        else:
            status, detail = "VERIFIED", "authenticated (edit_posts); hermes-cw compare-and-set"
        results.append(_result("wordpress", site_id, status, detail, ms))
    return results


async def probe_gsc(settings: Settings) -> list[Result]:
    if not settings.gsc_service_account_file:
        return [_result("gsc", "*", "NOT_CONFIGURED", "GSC_SERVICE_ACCOUNT_FILE not set")]
    from alexios_hermes_control_plane.activities.evidence import _credentials_token
    from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites

    try:
        token = await asyncio.to_thread(_credentials_token, settings.gsc_service_account_file)
        response, ms = await _timed(
            shared_client("integration-probe", timeout=20.0).get(
                GSC_SITES, headers={"Authorization": f"Bearer {token}"}
            )
        )
    except Exception as exc:  # noqa: BLE001 - token refresh or network
        return [_result("gsc", "*", "FAILED", type(exc).__name__)]
    if response.status_code != 200:
        return [_result("gsc", "*", "FAILED", f"sites.list HTTP {response.status_code}")]
    entries = response.json().get("siteEntry") or []
    granted = {str(e.get("siteUrl")) for e in entries if isinstance(e, dict)}
    wanted = {
        str(s.get("gsc_property"))
        for s in load_portfolio_sites(settings.portfolio_sites_json)
        if s.get("gsc_property")
    }
    missing = sorted(wanted - granted)
    if missing:
        return [
            _result(
                "gsc",
                "*",
                "DEGRADED",
                f"{len(granted)} properties granted; missing: {', '.join(missing)[:300]}",
                ms,
            )
        ]
    return [_result("gsc", "*", "VERIFIED", f"{len(granted)} properties granted", ms)]


async def probe_axiom(settings: Settings) -> list[Result]:
    ledger = change_control.client(settings)
    if ledger is None:
        return [_result("axiom", "*", "NOT_CONFIGURED", "AXIOM_CC_TOKEN not set; writes refuse")]
    try:
        entries, ms = await _timed(asyncio.to_thread(ledger.ledger))
    except Exception as exc:  # noqa: BLE001 - LedgerUnavailable, HTTP errors
        return [_result("axiom", "*", "FAILED", type(exc).__name__)]
    return [_result("axiom", "*", "VERIFIED", f"ledger readable ({len(entries)} entries)", ms)]


async def probe_index_engine(settings: Settings) -> list[Result]:
    from alexios_hermes_control_plane.activities import index_engine

    base_url = (settings.index_engine_url or "").rstrip("/")
    if not base_url or not settings.index_engine_read_token:
        return [_result("index_engine", "*", "NOT_CONFIGURED", "INDEX_ENGINE_URL/TOKEN not set")]
    try:
        raw, ms = await _timed(
            index_engine.fetch_summary(
                shared_client("integration-probe", timeout=20.0),
                base_url,
                settings.index_engine_read_token,
            )
        )
        summary = index_engine.IndexEngineSummary.model_validate(raw)
    except Exception as exc:  # noqa: BLE001
        return [_result("index_engine", "*", "FAILED", type(exc).__name__)]
    if summary.evidence_schema != index_engine.SUPPORTED_SCHEMA:
        return [_result("index_engine", "*", "FAILED", f"schema {summary.evidence_schema}")]
    age = index_engine._age_hours(summary.generated_at, datetime.now(UTC))
    if age is None or age > index_engine.STALE_HOURS:
        return [_result("index_engine", "*", "DEGRADED", f"summary {age} h old", ms)]
    return [
        _result("index_engine", "*", "VERIFIED", f"{len(summary.sites)} sites, {age} h old", ms)
    ]


async def probe_ace_exports(settings: Settings) -> list[Result]:
    from alexios_hermes_control_plane.activities import ace_exports
    from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites

    if not settings.ace_exports_enabled:
        return [_result("ga4", "*", "NOT_CONFIGURED", "ACE_EXPORTS_ENABLED=false")] + [
            _result("bing", "*", "NOT_CONFIGURED", "ACE_EXPORTS_ENABLED=false")
        ]
    client = shared_client("integration-probe", timeout=20.0)
    names = sorted(
        {
            site_key(str(s.get("site") or ""))
            for s in load_portfolio_sites(settings.portfolio_sites_json)
        }
        - {""}
    )
    today = datetime.now(UTC).date()
    results: list[Result] = []
    for source in ("ga4", "bing"):
        fresh: list[str] = []
        stale: list[str] = []
        missing: list[str] = []
        failed: list[str] = []
        started = time.monotonic()
        for name in names:
            url = ace_exports.RAW.format(
                repo=settings.coordination_ace_repo, path=f"{source}/{name}/meta.json"
            )
            try:
                code, body = await ace_exports._fetch(client, url, settings.coordination_token)
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{name}:{type(exc).__name__}")
                continue
            if code == 404:
                missing.append(name)
                continue
            if code != 200:
                failed.append(f"{name}:HTTP {code}")
                continue
            pulled = ace_exports._json(body).get("pulled")
            try:
                age = (today - date.fromisoformat(str(pulled)[:10])).days
            except ValueError:
                failed.append(f"{name}:no pulled date")
                continue
            (stale if age > ACE_STALE_DAYS else fresh).append(name)
        ms = int((time.monotonic() - started) * 1000)
        detail = f"{len(fresh)} fresh, {len(stale)} stale (> {ACE_STALE_DAYS} d), "
        detail += f"{len(missing)} not exported"
        if stale:
            detail += f"; stale: {', '.join(stale)}"
        if missing:
            detail += f"; not exported: {', '.join(missing)}"
        if failed:
            detail += f"; failed: {', '.join(failed)}"
        status = "VERIFIED" if fresh and not stale and not failed else "DEGRADED"
        if not fresh:
            status = "FAILED"
        results.append(_result(source, "*", status, f"via ACE exports: {detail}", ms))
    return results


async def probe_aeo_engine(settings: Settings) -> list[Result]:
    """A real, uncached read of every portfolio site's AI-visibility file (written daily) and of the
    ownership matrix: VERIFIED when every file read is fresh and the matrix version is known,
    DEGRADED when one is stale, failed or refused, FAILED when no AI-visibility file was read."""
    from alexios_hermes_control_plane.activities import engine_evidence
    from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites
    from alexios_hermes_control_plane.services.ownership import (
        PATH,
        OwnershipError,
        parse_ownership,
    )

    if not settings.engine_evidence_enabled:
        return [_result("aeo_engine", "*", "NOT_CONFIGURED", "ENGINE_EVIDENCE_ENABLED=false")]
    names = sorted(
        {
            site_key(str(s.get("site") or ""))
            for s in load_portfolio_sites(settings.portfolio_sites_json)
        }
        - {""}
    )
    template = engine_evidence.SITE_FILES["ai_visibility"]
    paths = {template.format(site=name): name for name in names}
    started = time.monotonic()
    files, missing, errors = await engine_evidence.read_files(
        settings.aeo_engine_repo,
        [PATH, *paths],
        settings.coordination_token,
        purpose="integration-probe",
        cache={},
    )
    ms = int((time.monotonic() - started) * 1000)
    today = datetime.now(UTC).date()
    fresh: list[str] = []
    stale: list[str] = []
    failed = [e.removeprefix("engine_evidence: ")[:120] for e in errors]
    for path, name in paths.items():
        if path not in files:
            continue
        doc = engine_evidence._decode(files[path])
        updated = doc.get("updated") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or not isinstance(doc.get("ai_visibility"), dict):
            failed.append(f"{name}:no ai_visibility")
            continue
        state = engine_evidence.provenance(
            path, updated, "geo", "ai_visibility", today, settings.engine_evidence_stale_days
        )
        (stale if state["stale"] else fresh).append(name)
    matrix = "ownership matrix not read"
    if PATH in files:
        try:
            owners = parse_ownership((files[PATH] or b"").decode("utf-8", "replace"))
            matrix = f"ownership v{owners.version}"
        except OwnershipError as exc:
            failed.append(f"{PATH}:{str(exc)[:80]}")
    elif PATH in missing:
        failed.append(f"{PATH}:HTTP 404")
    not_published = [paths[p] for p in missing if p in paths]
    detail = f"{len(fresh)} fresh, {len(stale)} stale, {len(not_published)} not published; {matrix}"
    if stale:
        detail += f"; stale: {', '.join(stale)}"
    if not_published:
        detail += f"; not published: {', '.join(not_published)}"
    if failed:
        detail += f"; failed: {', '.join(failed)}"
    status = "VERIFIED" if fresh and not stale and not failed else "DEGRADED"
    if not fresh and not stale:
        status = "FAILED"  # nothing current or old could be read: the integration is down
    return [_result("aeo_engine", "*", status, f"{settings.aeo_engine_repo}: {detail}", ms)]


async def probe_models(settings: Settings) -> list[Result]:
    """Models are judged by real calls the gateway recorded, never by configured keys."""
    connection_pool = await db.pool()
    rows = await connection_pool.fetch(
        """
        SELECT provider,
               count(*) FILTER (WHERE state = 'SUCCEEDED') AS ok,
               count(*) FILTER (WHERE state = 'FAILED') AS failed,
               max(finished_at) FILTER (WHERE state = 'SUCCEEDED') AS last_ok,
               (array_agg(state ORDER BY created_at DESC)
                  FILTER (WHERE state IN ('SUCCEEDED', 'FAILED')))[1] AS last_state
          FROM inference_attempts
         WHERE created_at > now() - interval '24 hours' AND provider IS NOT NULL
         GROUP BY provider
        """
    )
    if not rows:
        return [_result("models", "*", "UNVERIFIED", "no model calls in the last 24 h")]
    results = []
    for row in rows:
        provider = str(row["provider"])
        ok, failed = int(row["ok"]), int(row["failed"])
        if ok == 0 and failed:
            status = "FAILED"
        elif row["last_state"] == "FAILED" or failed > ok:
            status = "DEGRADED"
        else:
            status = "VERIFIED"
        results.append(
            _result(
                "models",
                provider,
                status,
                f"24 h: {ok} succeeded, {failed} failed (last: {row['last_state']})",
            )
        )
    return results


async def probe_telegram(settings: Settings) -> list[Result]:
    token = settings.telegram_bot_token
    if not token:
        return [_result("telegram", "*", "NOT_CONFIGURED", "TELEGRAM_BOT_TOKEN not set")]
    try:
        response, ms = await _timed(
            shared_client("integration-probe", timeout=15.0).get(
                TELEGRAM_GET_ME.format(token=token)
            )
        )
    except httpx.HTTPError as exc:
        return [_result("telegram", "*", "FAILED", type(exc).__name__)]  # never the URL
    if response.status_code != 200 or not (response.json() or {}).get("ok"):
        return [_result("telegram", "*", "FAILED", f"getMe HTTP {response.status_code}")]
    return [_result("telegram", "*", "VERIFIED", "getMe ok", ms)]


async def probe_temporal(settings: Settings) -> list[Result]:
    from temporalio.client import Client

    try:
        client, ms = await _timed(
            Client.connect(settings.temporal_address, namespace=settings.temporal_namespace)
        )
        await client.service_client.check_health()
    except Exception as exc:  # noqa: BLE001
        return [_result("temporal", "*", "FAILED", type(exc).__name__)]
    return [_result("temporal", "*", "VERIFIED", "frontend health check passed", ms)]


PROBES: dict[str, Callable[[Settings], Awaitable[list[Result]]]] = {
    "postgres": probe_postgres,
    "temporal": probe_temporal,
    "wordpress": probe_wordpress,
    "gsc": probe_gsc,
    "ga4_bing": probe_ace_exports,
    "aeo_engine": probe_aeo_engine,
    "axiom": probe_axiom,
    "index_engine": probe_index_engine,
    "models": probe_models,
    "telegram": probe_telegram,
}


async def run_all(settings: Settings | None = None) -> list[Result]:
    settings = settings or get_settings()
    names = list(PROBES)
    outcomes = await asyncio.gather(
        *(asyncio.wait_for(PROBES[name](settings), timeout=90) for name in names),
        return_exceptions=True,
    )
    results: list[Result] = []
    for name, outcome in zip(names, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            results.append(_result(name, "*", "FAILED", f"probe error: {type(outcome).__name__}"))
        else:
            results.extend(outcome)
    await integration_health.record(results)
    return results


def run() -> None:
    logging.basicConfig(level=logging.INFO)

    async def main() -> None:
        for item in await run_all():
            print(f"{item['status']:15s} {item['integration']}/{item['scope']}: {item['detail']}")
        await db.close_pools()

    asyncio.run(main())


if __name__ == "__main__":
    run()
