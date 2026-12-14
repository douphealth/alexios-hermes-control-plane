"""The daily learning computation, and the calibration it leaves for pathways priorities.

refresh() reads every engine's published edit log (services/engine_logs.py), Hermes' own
mutations from the ledger (an engine like the others: its edits make pages ineligible as controls
and its rolled-back changes only contaminate), opportunity links and holdout assignments from
`opportunities`, and ACE's weekly Search Console export (causal.load_panels); runs the
matched-control difference-in-differences (services/causal.py) and stores the whole result in
`learning_runs`, where the API and console read it. A run is bounded (TIMEOUT_SECONDS, the edit
log's MAX_EDITS, repo_files.MAX_BYTES per file) and runs at most once a day from the scheduler
process (refresh_if_due); a failed or PARTIAL run is retried after RETRY_MINUTES.

Calibration. Per (engine, kind) and per opportunity code and window, the clicks/week DiD effect
(n, mean, 90% interval) is stored in `learning_calibration`. An OK run replaces every row; a
PARTIAL run (an edit-log source could not be read, so a control might have been edited unseen)
leaves the previous calibration in place. The posterior multiplier for an opportunity code is
  observed = 1 + effect / baseline   (relative change of weekly clicks; clamped to the bounds)
  multiplier = w * observed + (1 - w) * 1,  w = n / (n + PRIOR_WEIGHT)
bounded by pathways.CALIBRATION_BOUNDS and only when n >= learning.MIN_N and the group's mean
baseline is at least MIN_BASELINE_CLICKS a week (a relative change of almost nothing is noise);
otherwise it is None and the prior priority stands (services/pathways.py applies it).
"""

import argparse
import asyncio
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg  # type: ignore[import-untyped]

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.prompts.portfolio_context import load_portfolio_sites
from alexios_hermes_control_plane.services import causal, engine_logs, learning, pathways
from alexios_hermes_control_plane.services.engine_logs import EngineEdit
from alexios_hermes_control_plane.services.identity import canonical_url, site_key
from alexios_hermes_control_plane.services.ownership import PATH as OWNERSHIP_PATH

logger = logging.getLogger(__name__)
PRIOR_WEIGHT = 20.0
MIN_BASELINE_CLICKS = 1.0
HISTORY_WEEKS = 26
DUE_HOURS = 20
RETRY_MINUTES = 60
CHECK_SECONDS = 3600
TIMEOUT_SECONDS = 600
KEEP_RUNS = 60
DIMENSIONS = ("engine_kind", "opportunity_code")
METHOD_ID = (
    f"did-matched-controls/v1 (pre {causal.PRE_WEEKS} wk, K {causal.K_CONTROLS}, "
    f"caliper {causal.CALIPER}); multiplier 1 + effect/baseline shrunk by n/(n+{PRIOR_WEIGHT:g}) "
    f"toward 1, bounded {pathways.CALIBRATION_BOUNDS[0]}-{pathways.CALIBRATION_BOUNDS[1]}, "
    f"n >= {learning.MIN_N}, baseline >= {MIN_BASELINE_CLICKS:g} click/week"
)
HOLDOUTS_NOT_AVAILABLE = (
    "holdouts not available: this database has no opportunities.holdout/holdout_at columns "
    "(migration 014)"
)


def posterior_multiplier(
    n: int,
    effect_mean: float | None,
    baseline_mean: float | None,
    *,
    prior_weight: float = PRIOR_WEIGHT,
) -> tuple[float | None, str | None]:
    """(multiplier, None) or (None, why the prior stands)."""
    if n < learning.MIN_N or effect_mean is None:
        return None, f"n={n} < {learning.MIN_N}: prior stands"
    if baseline_mean is None or baseline_mean < MIN_BASELINE_CLICKS:
        return None, (
            f"baseline below {MIN_BASELINE_CLICKS:g} click/week: relative effect not defined; "
            "prior stands"
        )
    low, high = pathways.CALIBRATION_BOUNDS
    observed = min(high, max(low, 1 + effect_mean / baseline_mean))
    weight = n / (n + prior_weight)
    return round(min(high, max(low, weight * observed + (1 - weight))), 3), None


def calibration_rows(groups: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """learning_calibration rows from causal.summarize groups (clicks per week)."""
    rows: list[dict[str, Any]] = []
    for group in groups:
        if group["dimension"] not in DIMENSIONS:
            continue
        clicks = group["clicks_per_week"]
        multiplier, reason = posterior_multiplier(
            int(group["n"]), clicks["mean"], group["baseline_clicks_per_week"]
        )
        rows.append(
            {
                "dimension": group["dimension"],
                "engine": group["engine"] or "",
                "group_key": group["group"],
                "window_weeks": int(group["window_weeks"]),
                "n": int(group["n"]),
                "effect_mean": clicks["mean"],
                "effect_low": clicks["low"],
                "effect_high": clicks["high"],
                "verdict": clicks["verdict"],
                "baseline_mean": group["baseline_clicks_per_week"],
                "multiplier": multiplier,
                "reason": reason,
            }
        )
    return rows


def for_pathways(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per opportunity code, the calibration pathways applies: the longest window that has a
    multiplier, else the row with the most edits (shown, prior stands)."""
    best: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if row["dimension"] != "opportunity_code":
            continue
        rank = (row["multiplier"] is not None, row["window_weeks"], row["n"])
        current = best.get(row["group_key"])
        if current is None or rank > (
            current["multiplier"] is not None,
            current["window_weeks"],
            current["n"],
        ):
            best[row["group_key"]] = row
    out: dict[str, dict[str, Any]] = {}
    for code, row in sorted(best.items()):
        computed = row.get("computed_at")
        _, reason = posterior_multiplier(int(row["n"]), row["effect_mean"], row["baseline_mean"])
        out[code] = {
            "n": int(row["n"]),
            "window_weeks": int(row["window_weeks"]),
            "effect_clicks_per_week": {
                "mean": row["effect_mean"],
                "low": row["effect_low"],
                "high": row["effect_high"],
                "verdict": row["verdict"],
            },
            "baseline_clicks_per_week": row["baseline_mean"],
            "multiplier": row["multiplier"],
            "reason": None if row["multiplier"] is not None else reason,
            "computed_at": computed.isoformat() if isinstance(computed, datetime) else computed,
            "method": row.get("method") or METHOD_ID,
        }
    return out


async def load_for_pathways() -> dict[str, dict[str, Any]] | None:
    """The stored calibration by opportunity code, or None when there is none, it cannot be read
    or LEARNING_CALIBRATION_ENABLED is false (detection then runs on the priors alone)."""
    if not get_settings().learning_calibration_enabled:
        return None
    try:
        rows = await (await db.pool()).fetch(
            "SELECT dimension, engine, group_key, window_weeks, n, effect_mean, effect_low, "
            "effect_high, verdict, baseline_mean, multiplier, computed_at, method "
            "FROM learning_calibration WHERE dimension = 'opportunity_code'"
        )
    except (asyncpg.PostgresError, OSError) as exc:
        logger.warning("calibration not read: %s", type(exc).__name__)
        return None
    return for_pathways(dict(row) for row in rows) or None


def _variant(model: str | None, prompt_version: str | None) -> str:
    return f"{model or 'model not recorded'} / prompt {prompt_version or 'not recorded'}"


async def hermes_edits(
    since: date,
) -> tuple[list[EngineEdit], dict[str, str], dict[str, str]]:
    """Hermes' own mutations as edits (engine "hermes", kind = mutation type), the refs that only
    contaminate (rolled back) and each ref's model / prompt version as the ledger records them:
    the implementer's model from inference_attempts and the analysis prompt version from
    agent_results of the cycle's analysis run."""
    rows = await (await db.pool()).fetch(
        """
        SELECT m.mutation_id, m.site_id, m.target_url, m.mutation_type, m.applied_at,
               m.rolled_back,
               (SELECT a.model FROM inference_attempts a
                 WHERE a.run_id = m.workflow_id AND a.role = 'implementer'
                   AND a.state IN ('SUCCEEDED', 'CACHE_HIT', 'SHARED_HIT')
                 ORDER BY a.created_at DESC LIMIT 1) AS model,
               (SELECT r.prompt_version FROM agent_results r
                 WHERE r.run_id IN (m.workflow_id, m.workflow_id || '-analysis')
                 ORDER BY r.created_at DESC, r.id DESC LIMIT 1) AS prompt_version
        FROM autonomous_mutations m
        WHERE m.applied_at >= $1
        ORDER BY m.applied_at, m.mutation_id
        """,
        datetime.combine(since, datetime.min.time(), UTC),
    )
    edits: list[EngineEdit] = []
    flags: dict[str, str] = {}
    variants: dict[str, str] = {}
    for row in rows:
        ref = f"hermes:{row['mutation_id']}"
        edits.append(
            EngineEdit(
                "hermes",
                site_key(str(row["site_id"])),
                str(row["target_url"]),
                str(row["mutation_type"]),
                None,
                row["applied_at"].astimezone(UTC).date(),
                ref,
            )
        )
        if row["rolled_back"]:
            flags[ref] = "rolled_back"
        variants[ref] = _variant(row["model"], row["prompt_version"])
    return edits, flags, variants


async def opportunity_links() -> dict[tuple[str, str], list[causal.OpportunityLink]]:
    rows = await (await db.pool()).fetch(
        "SELECT site_id, target, code, first_seen_at, last_seen_at FROM opportunities "
        "ORDER BY site_id, target, code"
    )
    links: dict[tuple[str, str], list[causal.OpportunityLink]] = {}
    for row in rows:
        try:
            url = canonical_url(str(row["target"]))
        except ValueError:
            continue  # a site-level opportunity has no page to link
        links.setdefault((site_key(str(row["site_id"])), url), []).append(
            causal.OpportunityLink(
                str(row["code"]),
                row["first_seen_at"].astimezone(UTC).date(),
                row["last_seen_at"].astimezone(UTC).date(),
            )
        )
    return links


async def holdout_units() -> tuple[str, str | None, list[causal.HoldoutUnit]]:
    """(status, anchor description, units). Only opportunities that took part in the holdout draw
    (`holdout_at` set, migration 014) are units: one detected before holdouts existed, or with
    HOLDOUT_FRACTION 0, has holdout=false without having been randomized, and would bias the
    worked-on arm. The columns are feature-detected, never assumed."""
    connection_pool = await db.pool()
    columns = {
        row["column_name"]
        for row in await connection_pool.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'opportunities' "
            "AND column_name IN ('holdout', 'holdout_at')"
        )
    }
    if columns != {"holdout", "holdout_at"}:
        return "NOT_AVAILABLE", None, []
    anchor = "holdout_at (the draw); opportunities never drawn are left out"
    rows = await connection_pool.fetch(
        "SELECT opportunity_id, site_id, target, code, holdout, holdout_at AS anchor "
        "FROM opportunities WHERE holdout_at IS NOT NULL ORDER BY opportunity_id"
    )
    units = [
        causal.HoldoutUnit(
            str(row["opportunity_id"]),
            str(row["site_id"]),
            str(row["target"]),
            str(row["code"]),
            bool(row["holdout"]),
            row["anchor"].astimezone(UTC).date(),
        )
        for row in rows
    ]
    return ("COMPUTED" if units else "NO_ASSIGNMENTS"), anchor, units


def portfolio_sites(settings: Settings) -> list[str]:
    return sorted(
        {
            site_key(str(s.get("site") or ""))
            for s in load_portfolio_sites(settings.portfolio_sites_json)
        }
        - {""}
    )


async def compute(
    settings: Settings,
    sites: Sequence[str],
    *,
    use_db: bool = True,
    today: date | None = None,
) -> dict[str, Any]:
    """The full learning result (not stored). Without the database (use_db=False) Hermes' own
    mutations, opportunity links and holdouts are left out and said to be."""
    today = today or datetime.now(UTC).date()
    since = today - timedelta(weeks=HISTORY_WEEKS)
    log, (panels, reads) = await asyncio.gather(
        engine_logs.load_edit_log(settings, list(sites), since),
        causal.load_panels(settings, sites),
    )
    edits: list[EngineEdit] = list(log.edits)
    flags: dict[str, str] = {}
    variants: dict[str, str] = {}
    links: dict[tuple[str, str], list[causal.OpportunityLink]] = {}
    hermes_source: dict[str, Any] = {"status": "not_read", "detail": "no database (dry run)"}
    holdouts: dict[str, Any] = {"status": "NOT_READ", "note": "no database (dry run)"}
    if use_db:
        hermes, flags, variants = await hermes_edits(since)
        edits.extend(hermes)
        links = await opportunity_links()
        hermes_source = {"status": "read", "edits": len(hermes), "rolled_back": len(flags)}
        status, anchor, units = await holdout_units()
        if status == "NOT_AVAILABLE":
            holdouts = {"status": status, "note": HOLDOUTS_NOT_AVAILABLE}
        elif status == "NO_ASSIGNMENTS":
            holdouts = {"status": status, "note": "no opportunity has a holdout assignment yet"}
        else:
            holdouts = {
                "status": status,
                "anchor": anchor,
                "assigned": len(units),
                **causal.compare_holdouts(units, panels, edits),
            }
    return build_report(
        edits=edits,
        panels=panels,
        links=links,
        not_treatment=flags,
        variants=variants,
        holdouts=holdouts,
        sites=sites,
        since=since,
        sources={
            "edit_log": log.describe(),
            "ownership_version": log.ownership_version,
            "hermes_ledger": hermes_source,
            "gsc_weekly": [asdict(read) for read in reads],
        },
        unreadable=[
            s.path for s in log.sources if s.status == "failed" and s.path != OWNERSHIP_PATH
        ],
    )


def build_report(
    *,
    edits: Sequence[EngineEdit],
    panels: Mapping[str, causal.SitePanel],
    links: Mapping[tuple[str, str], Sequence[causal.OpportunityLink]],
    not_treatment: Mapping[str, str],
    variants: Mapping[str, str],
    holdouts: Mapping[str, Any],
    sites: Sequence[str],
    since: date,
    sources: Mapping[str, Any],
    unreadable: Sequence[str],
) -> dict[str, Any]:
    """The stored report from already-read inputs (pure apart from the timestamp)."""
    analysis = causal.analyse(
        edits, panels, links=links, not_treatment=not_treatment, variants=variants
    )
    groups = causal.summarize(analysis.effects)
    return {
        "status": "PARTIAL" if unreadable else "OK",
        "computed_at": datetime.now(UTC).isoformat(),
        "method": causal.METHOD,
        "method_id": METHOD_ID,
        "parameters": {
            "pre_weeks": causal.PRE_WEEKS,
            "post_weeks": list(causal.POST_WEEKS),
            "controls_k": causal.K_CONTROLS,
            "caliper_log1p": causal.CALIPER,
            "min_n": learning.MIN_N,
            "prior_weight": PRIOR_WEIGHT,
            "min_baseline_clicks_per_week": MIN_BASELINE_CLICKS,
            "multiplier_bounds": list(pathways.CALIBRATION_BOUNDS),
            "edit_log_since": since.isoformat(),
        },
        "sites": list(sites),
        "unreadable_edit_sources": list(unreadable),
        "sources": dict(sources),
        "coverage": analysis.coverage,
        "groups": groups,
        "holdouts": dict(holdouts),
        "calibration": calibration_rows(groups),
    }


async def persist(report: Mapping[str, Any], connection: asyncpg.Connection | None = None) -> int:
    """Store a computed report; an OK report also replaces the calibration. Returns the run id.
    Uses `connection` (in a savepoint) when given, else the process pool."""
    if connection is not None:
        async with connection.transaction():
            return await _store(connection, report)
    connection_pool = await db.pool()
    async with connection_pool.acquire() as pooled, pooled.transaction():
        return await _store(pooled, report)


async def _store(connection: asyncpg.Connection, report: Mapping[str, Any]) -> int:
    run_id = int(
        await connection.fetchval(
            "INSERT INTO learning_runs(method, status, report) VALUES($1, $2, $3::jsonb) "
            "RETURNING run_id",
            report["method"],
            report["status"],
            json.dumps(report, default=str),
        )
    )
    if report["status"] == "OK":
        computed_at = await connection.fetchval(
            "SELECT computed_at FROM learning_runs WHERE run_id = $1", run_id
        )
        await connection.execute("DELETE FROM learning_calibration")
        await connection.executemany(
            "INSERT INTO learning_calibration(dimension, engine, group_key, window_weeks, n, "
            "effect_mean, effect_low, effect_high, verdict, baseline_mean, multiplier, run_id, "
            "computed_at, method) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)",
            [
                (
                    row["dimension"],
                    row["engine"],
                    row["group_key"],
                    row["window_weeks"],
                    row["n"],
                    row["effect_mean"],
                    row["effect_low"],
                    row["effect_high"],
                    row["verdict"],
                    row["baseline_mean"],
                    row["multiplier"],
                    run_id,
                    computed_at,
                    report.get("method_id") or METHOD_ID,
                )
                for row in report.get("calibration") or []
            ],
        )
    await _prune(connection)
    return run_id


async def _prune(connection: asyncpg.Connection) -> None:
    await connection.execute(
        "DELETE FROM learning_runs WHERE run_id NOT IN "
        "(SELECT run_id FROM learning_runs ORDER BY computed_at DESC, run_id DESC LIMIT $1)",
        KEEP_RUNS,
    )


async def record_failure(error: str) -> None:
    connection_pool = await db.pool()
    async with connection_pool.acquire() as connection, connection.transaction():
        await connection.execute(
            "INSERT INTO learning_runs(method, status, error) VALUES($1, 'FAILED', $2)",
            causal.METHOD,
            error[:500],
        )
        await _prune(connection)


def _summary(report: Mapping[str, Any], run_id: int) -> dict[str, Any]:
    coverage = report["coverage"]
    return {
        "run_id": run_id,
        "status": report["status"],
        "edit_records": coverage["edit_records"],
        "edits": coverage["edits"],
        "analysable": {str(w["window_weeks"]): w["analysable"] for w in coverage["windows"]},
        "calibration_rows": len(report["calibration"]) if report["status"] == "OK" else 0,
    }


async def refresh(settings: Settings | None = None) -> dict[str, Any]:
    """Compute and store one learning run (bounded by TIMEOUT_SECONDS). A failure is recorded as
    a FAILED run, keeps the previous calibration, and is returned, not raised."""
    settings = settings or get_settings()
    try:
        report = await asyncio.wait_for(
            compute(settings, portfolio_sites(settings)), timeout=TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 - recorded, retried after RETRY_MINUTES
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        await record_failure(error)
        return {"status": "FAILED", "error": error}
    return _summary(report, await persist(report))


async def refresh_if_due(
    settings: Settings | None = None, now: datetime | None = None
) -> dict[str, Any] | None:
    """refresh() when the last OK run is DUE_HOURS old (or a failed/partial one RETRY_MINUTES
    old, or there is none); None when not due."""
    now = now or datetime.now(UTC)
    last = await (await db.pool()).fetchrow(
        "SELECT computed_at, status FROM learning_runs ORDER BY computed_at DESC, run_id DESC "
        "LIMIT 1"
    )
    if last is not None:
        wait = (
            timedelta(hours=DUE_HOURS)
            if last["status"] == "OK"
            else timedelta(minutes=RETRY_MINUTES)
        )
        if now - last["computed_at"] < wait:
            return None
    return await refresh(settings)


def _print_dry_run(report: Mapping[str, Any]) -> None:
    coverage = report["coverage"]
    print(f"status {report['status']}  computed {report['computed_at']}")  # noqa: T201
    for source in report["sources"]["edit_log"]:
        print(
            f"  edit log {source['engine']}:{source['path']} {source['status']} {source['edits']}"
        )  # noqa: T201
    for read in report["sources"]["gsc_weekly"]:
        print(f"  gsc {read['site']} {read['status']} pages={read['pages']} weeks={read['weeks']}")  # noqa: T201
    print(  # noqa: T201
        f"edit records {coverage['edit_records']}, edits {coverage['edits']}, "
        f"unusable URL {coverage['unusable_url']}"
    )
    for window in coverage["windows"]:
        print(  # noqa: T201
            f"  {window['window_weeks']} wk: analysable {window['analysable']}, "
            f"excluded {window['excluded']}"
        )
    for group in report["groups"]:
        if group["dimension"] not in ("engine", "engine_kind", "engine_scope", "site"):
            continue
        clicks, impressions = group["clicks_per_week"], group["impressions_per_week"]
        print(  # noqa: T201
            f"  {group['dimension']:12s} {group['engine'] or '-':6s} {group['group']:28s} "
            f"{group['window_weeks']} wk n={group['n']:4d} base={group['baseline_clicks_per_week']}"
            f" clicks {clicks['mean']} [{clicks['low']}, {clicks['high']}] {clicks['verdict']};"
            f" impressions {impressions['mean']} [{impressions['low']}, {impressions['high']}]"
        )


def run() -> None:
    """`ahcp-learning-refresh`: compute and store a learning run now; `--dry-run` reads the live
    sources, prints the result and stores nothing (no database needed)."""
    parser = argparse.ArgumentParser(prog="ahcp-learning-refresh")
    parser.add_argument("--dry-run", action="store_true", help="print, store nothing")
    parser.add_argument("--sites", help="comma-separated sites (default: the portfolio)")
    parser.add_argument("--json", action="store_true", help="print the dry-run report as JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()

    async def main() -> None:
        if args.dry_run:
            sites = (
                sorted({site_key(s) for s in args.sites.split(",")} - {""})
                if args.sites
                else portfolio_sites(settings)
            )
            report = await compute(settings, sites, use_db=False)
            if args.json:
                print(json.dumps(report, indent=1, default=str))  # noqa: T201
            else:
                _print_dry_run(report)
            return
        print(await refresh(settings))  # noqa: T201
        await db.close_pools()

    asyncio.run(main())


if __name__ == "__main__":
    run()
