import json

import asyncpg

from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import learning, opportunities, pathways


def test_interval_needs_enough_data_and_a_one_sided_interval() -> None:
    assert learning.interval([1, 2, 3])["verdict"] == "INSUFFICIENT_DATA"
    assert learning.interval([5, 6, 7, 5, 6])["verdict"] == "IMPROVED"
    assert learning.interval([-5, -6, -7, -5, -6])["verdict"] == "WORSENED"
    noisy = learning.interval([10, -12, 8, -9, 1])
    assert noisy["verdict"] == "INCONCLUSIVE" and noisy["low"] < 0 < noisy["high"]


def test_a_position_that_moves_up_is_an_improvement() -> None:
    up, down = [-2, -1.5, -3, -2.5, -2], [2, 1.5, 3, 2.5, 2]
    assert learning.interval(up, lower_is_better=True)["verdict"] == "IMPROVED"
    assert learning.interval(down, lower_is_better=True)["verdict"] == "WORSENED"
    noisy = learning.interval([10, -12, 8, -9, 1], lower_is_better=True)
    assert noisy["verdict"] == "INCONCLUSIVE"
    assert learning.interval([-1, -2], lower_is_better=True)["verdict"] == "INSUFFICIENT_DATA"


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
    # The pre/post estimate controls for nothing, and the method says so; the matched-control
    # estimate is a separate section.
    assert "nothing is controlled for" in result["method"]
    assert "Difference-in-differences" in result["method"]
    assert result["did"]["status"] == "NOT_COMPUTED"
    assert result["by_model_prompt"] == [
        {
            "model": "not recorded",
            "prompt_version": "not recorded",
            "mutations": 6,
            "validated": 5,
            "rolled_back": 1,
            "click_change_28d": learning.interval([8, 10, 12, 9, 11]),
        }
    ]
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
    position = by_dim[("intervention", "TITLE", 28)]["position_change"]  # 6 to 5: moved up
    assert position["mean"] == -1.0 and position["verdict"] == "IMPROVED"
    assert by_dim[("opportunity_code", "UNLINKED", 28)]["click_change"]["n"] == 5
