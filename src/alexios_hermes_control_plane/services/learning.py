"""Learning from recorded outcomes: execution success kept apart from measured impact.

Execution = what happened to the write (validated, rolled back). Impact = Search Console change on
the changed URL over 7/14/28-day windows against the same-length baseline before the change, from
autonomous_measurements (only windows whose days were all reported, status OK, with an OK
baseline). Groups: intervention (mutation_type), site, and opportunity code.

Method and its limits, reported with every result:
  - per-mutation effect = window clicks - baseline clicks (and the CTR / position change);
  - mean with a 90% Student-t interval; fewer than MIN_N measurements -> INSUFFICIENT_DATA;
  - verdict IMPROVED / WORSENED only when the whole interval is on one side of zero;
  - no matched control or holdout yet: site-wide trends and seasonality are not removed, so a
    verdict is evidence about the changed URLs, not a causal estimate.
"""

import json
import math
import statistics
from typing import Any

from alexios_hermes_control_plane.db import pool

MIN_N = 5
WINDOWS = (7, 14, 28)
METHOD = (
    "pre/post on the changed URL vs the same-length baseline; 90% Student-t interval; "
    "no matched control or holdout (site-wide trends are not removed)"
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
    n = len(values)
    if n < MIN_N:
        return {"n": n, "verdict": "INSUFFICIENT_DATA", "mean": None, "low": None, "high": None}
    mean = statistics.fmean(values)
    half = _t90(n - 1) * statistics.stdev(values) / math.sqrt(n)
    low, high = mean - half, mean + half
    if lower_is_better:
        verdict = "IMPROVED" if high < 0 else "WORSENED" if low > 0 else "INCONCLUSIVE"
    else:
        verdict = "IMPROVED" if low > 0 else "WORSENED" if high < 0 else "INCONCLUSIVE"
    return {
        "n": n,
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
               o.code AS code
        FROM autonomous_measurements x
        JOIN autonomous_mutations m ON m.mutation_id = x.mutation_id
        LEFT JOIN opportunity_mutations link ON link.mutation_id = m.mutation_id
        LEFT JOIN opportunities o ON o.opportunity_id = link.opportunity_id
        WHERE x.status = 'OK' AND x.baseline_status = 'OK'
          AND m.status = 'VALIDATED' AND NOT m.rolled_back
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
            for metric, before, after, scale in (
                ("clicks", "baseline_clicks", "clicks", 1),
                ("ctr_pp", "baseline_ctr", "ctr", 100),
                ("position", "baseline_position", "position", 1),
            ):
                if row[before] is not None and row[after] is not None:
                    delta = scale * (float(row[after]) - float(row[before]))
                    if math.isfinite(delta):
                        bucket[metric].append(delta)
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
    }


async def advance_from_outcomes() -> dict[str, int]:
    """Move authorized opportunities along from recorded mutations and measurements.

    AUTHORIZED -> EXECUTING only for an explicitly linked mutation applied after the authorization;
    EXECUTING -> VALIDATED -> MEASURING when that mutation validated, or REJECTED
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
            JOIN opportunity_mutations link ON link.opportunity_id = o.opportunity_id
            JOIN autonomous_mutations m ON m.mutation_id = link.mutation_id
              AND m.applied_at >= a.at
            LEFT JOIN autonomous_measurements x
              ON x.mutation_id = m.mutation_id AND x.window_days = 28 AND x.status = 'OK'
              AND x.baseline_status = 'OK'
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
            if (
                state == "MEASURING"
                and not row["rolled_back"]
                and row["status"] == "VALIDATED"
                and row["clicks"] is not None
                and row["baseline_clicks"] is not None
            ):
                result = {
                    "clicks": [row["baseline_clicks"], row["clicks"]],
                    "ctr": [row["baseline_ctr"], row["ctr"]],
                    "position": [row["baseline_position"], row["position"]],
                }
                await step(oid, state, ["LEARNED"], "28-day window measured: " + json.dumps(result))
                moved["learned"] += 1
    return moved
