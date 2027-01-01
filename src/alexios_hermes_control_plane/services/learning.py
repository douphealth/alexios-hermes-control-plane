"""Learning from recorded outcomes: execution success kept apart from measured impact.

Execution = what happened to the write (validated, rolled back). Two impact estimates, reported
side by side and never merged:

  * pre/post (`impact`, `by_model_prompt`): Search Console change on the URL Hermes changed over
    7/14/28-day windows against the same-length baseline before the change, from
    autonomous_measurements (only windows whose days were all reported, status OK, with an OK
    baseline). Groups: intervention (mutation_type), site, opportunity code, and Hermes' model
    and prompt version as the ledger records them. Nothing is controlled for: site-wide trends,
    seasonality and core updates are inside the number.
  * matched-control difference-in-differences (`did`, `calibration`): every engine's edits
    (ACE, the AEO Engine, the Index Engine, Hermes) on weekly Search Console page data against
    unedited same-site pages matched on baseline traffic (services/causal.py). Computed daily by
    the scheduler (services/calibration.py) and read here from learning_runs and
    learning_calibration, never recomputed per request.

Both: mean with a 90% Student-t interval; fewer than MIN_N values -> INSUFFICIENT_DATA; verdict
IMPROVED / WORSENED only when the whole interval is on one side of zero.
"""

import json
import math
import statistics
from typing import Any

from alexios_hermes_control_plane.db import pool

MIN_N = 5
WINDOWS = (7, 14, 28)
METHOD = (
    "Two estimates, kept apart. Pre/post (impact, by model and prompt): Search Console clicks on "
    "the URL Hermes changed over 7/14/28 days against the same-length window before it; nothing "
    "is controlled for, so site-wide trends, seasonality and core updates are inside the number. "
    "Difference-in-differences (did, calibration): each edit by any engine on weekly page data "
    "against up to 5 unedited pages of the same site matched on baseline clicks, impressions and "
    "position; shared shocks (seasonality, core updates) are removed only to the extent those "
    "controls share them, and the engines' choice of which pages to edit is not controlled for "
    "(observational). Both: 90% Student-t intervals, at least 5 per group, a verdict only when "
    "the interval excludes zero"
)
# Two-sided 90% Student-t critical values by degrees of freedom (1.645 beyond 30).
_T90 = {
    4: 2.132,
    5: 2.015,
    6: 1.943,
    7: 1.895,
    8: 1.860,
    9: 1.833,
    10: 1.812,
    12: 1.782,
    15: 1.753,
    20: 1.725,
    25: 1.708,
    30: 1.697,
}


def _t90(df: int) -> float:
    if df > 30:
        return 1.645
    eligible = [k for k in _T90 if k <= df]
    return _T90[max(eligible)] if eligible else 2.353


def interval(values: list[float], *, lower_is_better: bool = False) -> dict[str, Any]:
    """Mean with a 90% interval and its verdict. `lower_is_better`: for average position, where a
    negative change means closer to the top."""
    n = len(values)
    if n < MIN_N:
        return {"n": n, "verdict": "INSUFFICIENT_DATA", "mean": None, "low": None, "high": None}
    mean = statistics.fmean(values)
    half = _t90(n - 1) * statistics.stdev(values) / math.sqrt(n)
    low, high = mean - half, mean + half
    up, down = ("WORSENED", "IMPROVED") if lower_is_better else ("IMPROVED", "WORSENED")
    verdict = up if low > 0 else down if high < 0 else "INCONCLUSIVE"
    return {
        "n": n,
        "verdict": verdict,
        "mean": round(mean, 3),
        "low": round(low, 3),
        "high": round(high, 3),
    }


def difference(treated: list[float], control: list[float]) -> dict[str, Any]:
    """mean(treated) - mean(control) with a 90% Welch interval; MIN_N or more needed in each arm.

    Same shape and verdicts as interval(), plus the size of each arm."""
    nt, nc = len(treated), len(control)
    sizes = {"n_treated": nt, "n_control": nc}
    if nt < MIN_N or nc < MIN_N:
        return {
            "n": nt + nc,
            **sizes,
            "verdict": "INSUFFICIENT_DATA",
            "mean": None,
            "low": None,
            "high": None,
        }
    vt = statistics.variance(treated) / nt
    vc = statistics.variance(control) / nc
    se = math.sqrt(vt + vc)
    if se > 0:
        df = (vt + vc) ** 2 / (vt**2 / (nt - 1) + vc**2 / (nc - 1))
    else:
        df = float(nt + nc - 2)
    mean = statistics.fmean(treated) - statistics.fmean(control)
    half = _t90(int(df)) * se
    low, high = mean - half, mean + half
    verdict = "IMPROVED" if low > 0 else "WORSENED" if high < 0 else "INCONCLUSIVE"
    return {
        "n": nt + nc,
        **sizes,
        "verdict": verdict,
        "mean": round(mean, 3),
        "low": round(low, 3),
        "high": round(high, 3),
    }


async def report() -> dict[str, Any]:
    connection_pool = await pool()
    execution = await connection_pool.fetch(
        """
        SELECT mutation_type, site_id, count(*) AS mutations,
               count(*) FILTER (WHERE status = 'VALIDATED' AND NOT rolled_back) AS validated,
               count(*) FILTER (WHERE rolled_back) AS rolled_back
        FROM autonomous_mutations GROUP BY mutation_type, site_id
        ORDER BY mutation_type, site_id
        """
    )
    rows = await connection_pool.fetch(
        """
        SELECT m.mutation_type, m.site_id, x.window_days, x.clicks, x.baseline_clicks,
               x.ctr, x.baseline_ctr, x.position, x.baseline_position,
               (SELECT o.code FROM opportunities o
                 WHERE lower(o.site_id) = lower(m.site_id)
                   AND rtrim(lower(o.target), '/') = rtrim(lower(m.target_url), '/')
                 ORDER BY o.updated_at DESC LIMIT 1) AS code
        FROM autonomous_measurements x
        JOIN autonomous_mutations m ON m.mutation_id = x.mutation_id
        WHERE x.status = 'OK' AND x.baseline_status = 'OK' AND NOT m.rolled_back
        """
    )
    groups: dict[tuple[str, str, int], dict[str, list[float]]] = {}
    for row in rows:
        for dimension, key in (
            ("intervention", row["mutation_type"]),
            ("site", row["site_id"]),
            ("opportunity_code", row["code"] or "UNLINKED"),
        ):
            bucket = groups.setdefault(
                (dimension, str(key), int(row["window_days"])),
                {"clicks": [], "ctr_pp": [], "position": []},
            )
            bucket["clicks"].append(float(row["clicks"]) - float(row["baseline_clicks"]))
            bucket["ctr_pp"].append(100 * (float(row["ctr"]) - float(row["baseline_ctr"])))
            bucket["position"].append(float(row["position"]) - float(row["baseline_position"]))
    impact = [
        {
            "dimension": dimension,
            "group": key,
            "window_days": window,
            "click_change": interval(values["clicks"]),
            "ctr_change_pp": interval(values["ctr_pp"]),
            # Negative position change is better (closer to the top).
            "position_change": interval(values["position"], lower_is_better=True),
        }
        for (dimension, key, window), values in sorted(groups.items())
    ]
    return {
        "method": METHOD,
        "min_n": MIN_N,
        "execution": [dict(row) for row in execution],
        "impact": impact,
        "by_model_prompt": await _by_model_prompt(connection_pool),
        "did": await _did(connection_pool),
        "calibration": await _calibration(connection_pool),
    }


async def _by_model_prompt(connection_pool: Any) -> list[dict[str, Any]]:
    """Hermes' own mutations by the implementer's model and the analysis prompt version, where
    the ledger records them (inference_attempts, agent_results): execution counts and the
    28-day pre/post click change (uncontrolled, like `impact`)."""
    rows = await connection_pool.fetch(
        """
        SELECT m.mutation_id, m.status, m.rolled_back,
               (SELECT a.model FROM inference_attempts a
                 WHERE a.run_id = m.workflow_id AND a.role = 'implementer'
                   AND a.state IN ('SUCCEEDED', 'CACHE_HIT', 'SHARED_HIT')
                 ORDER BY a.created_at DESC LIMIT 1) AS model,
               (SELECT r.prompt_version FROM agent_results r
                 WHERE r.run_id IN (m.workflow_id, m.workflow_id || '-analysis')
                 ORDER BY r.created_at DESC, r.id DESC LIMIT 1) AS prompt_version,
               x.clicks - x.baseline_clicks AS click_change
        FROM autonomous_mutations m
        LEFT JOIN autonomous_measurements x
          ON x.mutation_id = m.mutation_id AND x.window_days = 28
         AND x.status = 'OK' AND x.baseline_status = 'OK'
        ORDER BY m.mutation_id
        """
    )
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["model"] or "not recorded", row["prompt_version"] or "not recorded")
        slot = groups.setdefault(
            key, {"mutations": 0, "validated": 0, "rolled_back": 0, "changes": []}
        )
        slot["mutations"] += 1
        slot["validated"] += int(row["status"] == "VALIDATED" and not row["rolled_back"])
        slot["rolled_back"] += int(bool(row["rolled_back"]))
        if row["click_change"] is not None and not row["rolled_back"]:
            slot["changes"].append(float(row["click_change"]))
    return [
        {
            "model": model,
            "prompt_version": prompt,
            "mutations": slot["mutations"],
            "validated": slot["validated"],
            "rolled_back": slot["rolled_back"],
            "click_change_28d": interval(slot["changes"]),
        }
        for (model, prompt), slot in sorted(groups.items())
    ]


async def _did(connection_pool: Any) -> dict[str, Any]:
    """The latest stored difference-in-differences run (status OK or PARTIAL) and the latest
    attempt, from learning_runs; NOT_COMPUTED until the scheduler has run it once."""
    attempt = await connection_pool.fetchrow(
        "SELECT run_id, computed_at, status, error FROM learning_runs "
        "ORDER BY computed_at DESC, run_id DESC LIMIT 1"
    )
    latest = await connection_pool.fetchrow(
        "SELECT run_id, computed_at, status, report FROM learning_runs WHERE status <> 'FAILED' "
        "ORDER BY computed_at DESC, run_id DESC LIMIT 1"
    )
    last_attempt = (
        {
            "run_id": attempt["run_id"],
            "computed_at": attempt["computed_at"].isoformat(),
            "status": attempt["status"],
            "error": attempt["error"],
        }
        if attempt
        else None
    )
    if latest is None:
        return {"status": "NOT_COMPUTED", "last_attempt": last_attempt}
    report = latest["report"]
    stored = json.loads(report) if isinstance(report, str) else dict(report)
    stored.pop("calibration", None)  # the current calibration is its own section
    return {
        **stored,
        "run_id": latest["run_id"],
        "status": latest["status"],
        "computed_at": latest["computed_at"].isoformat(),
        "last_attempt": last_attempt,
    }


async def _calibration(connection_pool: Any) -> list[dict[str, Any]]:
    rows = await connection_pool.fetch(
        "SELECT dimension, engine, group_key, window_weeks, n, effect_mean, effect_low, "
        "effect_high, verdict, baseline_mean, multiplier, run_id, computed_at, method "
        "FROM learning_calibration ORDER BY dimension, engine, group_key, window_weeks"
    )
    return [{**dict(row), "computed_at": row["computed_at"].isoformat()} for row in rows]


async def advance_from_outcomes() -> dict[str, int]:
    """Move authorized opportunities along from recorded mutations and measurements.

    AUTHORIZED -> EXECUTING when a mutation on the same site and URL was applied after the
    authorization; EXECUTING -> VALIDATED -> MEASURING when that mutation validated, or REJECTED
    when it was rolled back; MEASURING -> LEARNED once its 28-day window is measured (status OK),
    with the acceptance outcome in the event note. Opportunities without a matching mutation stay.
    """
    connection_pool = await pool()
    moved = {"executing": 0, "measuring": 0, "rejected": 0, "learned": 0}
    async with connection_pool.acquire() as connection, connection.transaction():
        rows = await connection.fetch(
            """
            SELECT o.opportunity_id, o.state, m.mutation_id, m.status, m.rolled_back,
                   x.clicks, x.baseline_clicks, x.ctr, x.baseline_ctr, x.position,
                   x.baseline_position
            FROM opportunities o
            JOIN LATERAL (
                SELECT min(e.at) AS at FROM opportunity_events e
                WHERE e.opportunity_id = o.opportunity_id AND e.to_state = 'AUTHORIZED'
            ) a ON a.at IS NOT NULL
            JOIN LATERAL (
                SELECT * FROM autonomous_mutations mm
                WHERE lower(mm.site_id) = lower(o.site_id)
                  AND rtrim(lower(mm.target_url), '/') = rtrim(lower(o.target), '/')
                  AND mm.applied_at >= a.at
                ORDER BY mm.applied_at DESC LIMIT 1
            ) m ON true
            LEFT JOIN autonomous_measurements x
              ON x.mutation_id = m.mutation_id AND x.window_days = 28 AND x.status = 'OK'
            WHERE o.state IN ('AUTHORIZED', 'EXECUTING', 'VALIDATED', 'MEASURING')
            FOR UPDATE OF o
            """
        )

        async def step(opportunity_id: str, start: str, path: list[str], note: str) -> None:
            previous = start
            for state in path:
                await connection.execute(
                    "UPDATE opportunities SET state=$2, updated_at=now() WHERE opportunity_id=$1",
                    opportunity_id,
                    state,
                )
                await connection.execute(
                    "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, "
                    "note) VALUES($1,$2,$3,'outcomes',$4)",
                    opportunity_id,
                    previous,
                    state,
                    note[:500],
                )
                previous = state

        for row in rows:
            state, oid, mutation = row["state"], row["opportunity_id"], row["mutation_id"]
            if state == "AUTHORIZED":
                await step(oid, state, ["EXECUTING"], f"mutation {mutation} applied")
                moved["executing"] += 1
                state = "EXECUTING"
            if state == "EXECUTING":
                if row["rolled_back"]:
                    await step(oid, state, ["REJECTED"], f"mutation {mutation} rolled back")
                    moved["rejected"] += 1
                    continue
                if row["status"] != "VALIDATED":
                    continue
                await step(oid, state, ["VALIDATED", "MEASURING"], f"mutation {mutation} validated")
                moved["measuring"] += 1
                state = "MEASURING"
            if state == "VALIDATED":
                await step(oid, state, ["MEASURING"], f"mutation {mutation} validated")
                moved["measuring"] += 1
                state = "MEASURING"
            if state == "MEASURING" and row["clicks"] is not None:
                result = {
                    "clicks": [row["baseline_clicks"], row["clicks"]],
                    "ctr": [row["baseline_ctr"], row["ctr"]],
                    "position": [row["baseline_position"], row["position"]],
                }
                await step(oid, state, ["LEARNED"], "28-day window measured: " + json.dumps(result))
                moved["learned"] += 1
    return moved
