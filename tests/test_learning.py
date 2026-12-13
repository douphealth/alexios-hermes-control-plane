import json

import asyncpg

from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import learning, opportunities, pathways


def test_interval_needs_enough_data_and_a_one_sided_interval() -> None:
    assert learning.interval([1, 2, 3])["verdict"] == "INSUFFICIENT_DATA"
    assert learning.interval([5, 6, 7, 5, 6])["verdict"] == "IMPROVED"
    assert learning.interval([-5, -6, -7, -5, -6])["verdict"] == "WORSENED"
    assert learning.interval([-5, -6, -7, -5, -6], lower_is_better=True)["verdict"] == "IMPROVED"
    noisy = learning.interval([10, -12, 8, -9, 1])
    assert noisy["verdict"] == "INCONCLUSIVE" and noisy["low"] < 0 < noisy["high"]


async def _mutation(
    connection: asyncpg.Connection, mutation_id: str, url: str, *, rolled_back: bool = False
) -> None:
    await connection.execute(
        "INSERT INTO autonomous_mutations(mutation_id, workflow_id, site_id, target_url, post_id, "
        "mutation_type, status, before_sha256, rolled_back) "
        "VALUES($1, 'wf', 'x.test', $2, 1, 'TITLE', 'VALIDATED', 'h', $3)",
        mutation_id,
        url,
        rolled_back,
    )


async def _measure(connection: asyncpg.Connection, mutation_id: str, window: int, gain: float):
    await connection.execute(
        "INSERT INTO autonomous_measurements(mutation_id, window_days, period_start, period_end, "
        "clicks, impressions, ctr, position, baseline_clicks, baseline_impressions, baseline_ctr, "
        "baseline_position, delta_json, status, baseline_status, days_reported) "
        "VALUES($1, $2, '2026-11-01', '2026-11-28', $3, 1000, 0.05, 5, 40, 1000, 0.04, 6, "
        "'{}'::jsonb, 'OK', 'OK', $2)",
        mutation_id,
        window,
        40 + gain,
    )


async def _authorized(url: str) -> str:
    item = pathways._make(
        "x.test",
        "LOW_CTR",
        url,
        evidence_ids=["ev1"],
        observed={},
        stake=50,
        stake_unit="clicks",
        criteria=[],
        reasons=[],
    )
    await (await pool()).execute(
        "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
        "VALUES('ev1', 'test', 'x.test', 'top_pages', 's', '{}') ON CONFLICT DO NOTHING"
    )
    await opportunities.record_detected([item], set())
    await opportunities.decide(item["opportunity_id"], "AUTHORIZED", "owner", "go")
    return str(item["opportunity_id"])


async def test_lifecycle_follows_real_mutations_and_measurements(database: None) -> None:
    connection_pool = await pool()
    good = await _authorized("https://x.test/a/")
    reverted = await _authorized("https://x.test/b/")
    idle = await _authorized("https://x.test/c/")
    assert await learning.advance_from_outcomes() == {
        "executing": 0,
        "measuring": 0,
        "rejected": 0,
        "learned": 0,
    }
    async with connection_pool.acquire() as connection:
        await _mutation(connection, "m-a", "https://x.test/a")
        await _mutation(connection, "m-b", "https://x.test/b/", rolled_back=True)
        # An unrelated same-URL mutation must not advance any mission.
        await _mutation(connection, "m-c", "https://x.test/c/")
        await connection.executemany(
            "INSERT INTO opportunity_mutations(opportunity_id, mutation_id) VALUES($1,$2)",
            [(good, "m-a"), (reverted, "m-b")],
        )
    moved = await learning.advance_from_outcomes()
    assert moved == {"executing": 2, "measuring": 1, "rejected": 1, "learned": 0}
    async with connection_pool.acquire() as connection:
        await _measure(connection, "m-a", 28, 12)
    assert (await learning.advance_from_outcomes())["learned"] == 1
    states = {o["opportunity_id"]: o["state"] for o in await opportunities.listing(None, 10)}
    assert states == {good: "LEARNED", reverted: "REJECTED", idle: "AUTHORIZED"}
    history = await opportunities.history(good)
    assert [h["to_state"] for h in history][-4:] == [
        "EXECUTING",
        "VALIDATED",
        "MEASURING",
        "LEARNED",
    ]
    assert json.loads(history[-1]["note"].split(": ", 1)[1])["clicks"] == [40, 52]


async def test_report_separates_execution_from_impact(database: None) -> None:
    connection_pool = await pool()
    async with connection_pool.acquire() as connection:
        for index, gain in enumerate([8, 10, 12, 9, 11]):
            await _mutation(connection, f"m{index}", f"https://x.test/p{index}/")
            await _measure(connection, f"m{index}", 28, gain)
        await _mutation(connection, "m-rb", "https://x.test/rb/", rolled_back=True)
        await _measure(connection, "m-rb", 28, -50)
    result = await learning.report()
    assert "no matched control" in result["method"]
    assert result["execution"] == [
        {
            "mutation_type": "TITLE",
            "site_id": "x.test",
            "mutations": 6,
            "validated": 5,
            "rolled_back": 1,
        }
    ]
    by_dim = {(i["dimension"], i["group"], i["window_days"]): i for i in result["impact"]}
    clicks = by_dim[("intervention", "TITLE", 28)]["click_change"]
    assert clicks["n"] == 5 and clicks["verdict"] == "IMPROVED" and clicks["mean"] == 10.0
    assert by_dim[("opportunity_code", "UNLINKED", 28)]["click_change"]["n"] == 5


async def test_report_handles_null_ctr_and_position(database: None) -> None:
    async with (await pool()).acquire() as connection:
        await _mutation(connection, "m-null", "https://x.test/null/")
        await _measure(connection, "m-null", 28, 12)
        await connection.execute(
            "UPDATE autonomous_measurements SET ctr=NULL, position=NULL WHERE mutation_id='m-null'"
        )
    result = await learning.report()
    assert result["impact"]
    assert all(row["ctr_change_pp"]["n"] == 0 for row in result["impact"])
    assert all(row["position_change"]["n"] == 0 for row in result["impact"])
    assert all(row["click_change"]["n"] == 1 for row in result["impact"])
