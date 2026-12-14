"""services/calibration.py and its use: the stored learning run, the calibration it leaves, the
posterior multiplier in pathways priorities, holdouts (feature-detected), Hermes' model and
prompt breakdown, and the scheduler's daily pass. All data is labelled fixture data (x.test)."""

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from learning_fixtures import EDIT_DAY, END, SITE, WEEKS, controls, edit, panel, series

from alexios_hermes_control_plane import autonomous_scheduler
from alexios_hermes_control_plane.activities import ledger
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import calibration, causal, learning, pathways
from alexios_hermes_control_plane.services.engine_logs import EditLog, EngineEdit, SourceRead

TREATED = 6
PAGES = {
    **{f"/t-{i}/": series((10, 100, 5.0), (15 + i, 150, 5.0)) for i in range(TREATED)},
    **{f"/hm-{i}/": series((10, 100, 5.0), (18, 150, 5.0)) for i in range(3)},
    **controls(8),
}
# Each /t-i/ gains i clicks a week beyond the controls' shared +5: mean 2.5 on a baseline of 10.
EXPECTED_MULTIPLIER = round(1 + (2.5 / 10) * TREATED / (TREATED + calibration.PRIOR_WEIGHT), 3)


def at(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> list[SourceRead]:
    """The engines' edit log and ACE's weekly export, as fixtures (no network)."""
    reads = [SourceRead("ace", "data/edits.csv", "read", TREATED)]

    async def edit_log(settings: Any, sites: list[str], since: date) -> EditLog:
        return EditLog([edit(f"/t-{i}/") for i in range(TREATED)], list(reads), 3)

    async def panels(settings: Any, sites: Any) -> tuple[dict[str, Any], list[Any]]:
        return {SITE: panel(PAGES)}, [causal.PanelRead(SITE, "read", pages=len(PAGES))]

    monkeypatch.setattr(calibration.engine_logs, "load_edit_log", edit_log)
    monkeypatch.setattr(calibration.causal, "load_panels", panels)
    return reads


async def _ledger(pool: asyncpg.Pool) -> None:
    """Three Hermes mutations on /hm-i/ (one rolled back) with their model and prompt version."""
    await pool.execute(
        "INSERT INTO runs(run_id, objective, mode, status) "
        "VALUES('wf-fx-analysis', '[fixture] cycle', 'READ_ONLY', 'COMPLETED')"
    )
    await pool.execute(
        "INSERT INTO agent_results(run_id, agent, model, prompt_version, result_json) "
        "VALUES('wf-fx-analysis', 'analyst', 'fixture-analyst', 'fixture-prompt-1', '{}')"
    )
    await pool.execute(
        "INSERT INTO inference_attempts(attempt_id, run_id, role, tier, provider, model, "
        "fingerprint, state) VALUES($1, 'wf-fx', 'implementer', 't', 'p', 'fixture-model', 'f', "
        "'SUCCEEDED')",
        uuid.uuid4(),
    )
    for i in range(3):
        await pool.execute(
            "INSERT INTO autonomous_mutations(mutation_id, workflow_id, site_id, target_url, "
            "post_id, mutation_type, status, before_sha256, applied_at, rolled_back) "
            "VALUES($1, 'wf-fx', $2, $3, 1, 'TITLE', 'VALIDATED', 'h', $4, $5)",
            f"mx-{i}",
            SITE,
            f"https://{SITE}/hm-{i}/",
            at(EDIT_DAY),
            i == 2,
        )


async def _opportunity(
    pool: asyncpg.Pool, target: str, code: str = "LOW_CTR", seen: date = WEEKS[4]
) -> None:
    await pool.execute(
        "INSERT INTO opportunities(opportunity_id, pathway, code, site_id, target, title, state, "
        "impact, uncertainty, risk, reversibility, time_to_signal_days, cost, priority, "
        "first_seen_at, last_seen_at) VALUES($1, 'GROWTH', $2, $3, $4, '[fixture]', "
        "'PRIORITIZED', 1, 0.5, 0.2, 1, 28, 0.2, 1, $5, $6)",
        f"opp-{code}-{target}",
        code,
        SITE,
        target,
        at(seen),
        at(EDIT_DAY),
    )


async def _computed(database: asyncpg.Pool) -> dict[str, Any]:
    await _ledger(database)
    for i in range(TREATED):
        await _opportunity(database, f"https://{SITE}/t-{i}/")
    await _opportunity(database, SITE, code="GSC_CLICKS_DROP")  # site-level: no page to link
    return await calibration.compute(get_settings(), [SITE], today=END)


def test_posterior_multiplier_shrinks_toward_the_prior_and_is_bounded() -> None:
    assert calibration.posterior_multiplier(4, 5.0, 10.0) == (None, "n=4 < 5: prior stands")
    multiplier, reason = calibration.posterior_multiplier(20, 0.5, 0.4)
    assert multiplier is None and "baseline below 1 click/week" in str(reason)
    assert calibration.posterior_multiplier(20, 5.0, 10.0) == (1.25, None)  # w = 1/2
    assert calibration.posterior_multiplier(5, 5.0, 10.0)[0] == pytest.approx(1.1)  # w = 1/5
    # The observed ratio is clamped to the bounds first, so even overwhelming n stays inside.
    assert calibration.posterior_multiplier(10_000, 50.0, 1.0)[0] == 1.998
    assert calibration.posterior_multiplier(10_000, -9.0, 1.0)[0] == 0.501
    assert calibration.posterior_multiplier(5, -9.0, 10.0)[0] == pytest.approx(0.2 * 0.5 + 0.8)


def test_pathways_without_calibration_is_unchanged() -> None:
    rows = [
        {"page": f"https://x.test/{p}/", "clicks": c, "impressions": 1000, "ctr": c / 1000}
        | {"position": 3.0}
        for p, c in (("a", 60), ("b", 50), ("c", 55), ("weak", 10))
    ]
    evidence = [
        {"evidence_id": "ev", "site_id": "x.test", "kind": "top_pages", "payload": {"rows": rows}}
    ]
    plain = pathways.detect(evidence)
    assert plain == pathways.detect(evidence, None) == pathways.detect(evidence, {})
    assert all("calibration" not in o["observed"] for o in plain[0])


def test_pathways_applies_a_calibrated_multiplier_only_where_it_may() -> None:
    rows = [
        {"page": f"https://x.test/{p}/", "clicks": c, "impressions": 1000, "ctr": c / 1000}
        | {"position": 3.0}
        for p, c in (("a", 60), ("b", 50), ("c", 55), ("weak", 10))
    ]
    ga4 = {
        "stale": False,
        "organic_daily": {"comparable": False},
        "amazon_clicks_on_tracked_pages": 9,
        "landing_pages": [{"page": "/guide/y/", "sessions": 60, "amazon_clicks": 0}],
    }
    evidence = [
        {"evidence_id": "ev1", "site_id": "x.test", "kind": "top_pages", "payload": {"rows": rows}},
        {"evidence_id": "ev2", "site_id": "x.test", "kind": "ga4_traffic", "payload": ga4},
    ]
    prior = {o["code"]: o["priority"] for o in pathways.detect(evidence)[0]}
    effect = {"mean": 2.5, "low": 1.0, "high": 4.0, "verdict": "IMPROVED"}
    found, _ = pathways.detect(
        evidence,
        {
            "LOW_CTR": {
                "n": 6,
                "window_weeks": 4,
                "multiplier": 3.0,
                "effect_clicks_per_week": effect,
            },
            "UNMONETIZED_TRAFFIC": {"n": 50, "window_weeks": 4, "multiplier": 1.5},
        },
    )
    low = next(o for o in found if o["code"] == "LOW_CTR")
    assert low["observed"]["calibration"]["applied"] is True
    assert low["observed"]["calibration"]["multiplier"] == 2.0  # bounded
    assert low["observed"]["calibration"]["prior_priority"] == prior["LOW_CTR"]
    assert low["priority"] == round(prior["LOW_CTR"] * 2.0, 3)
    money = next(o for o in found if o["code"] == "UNMONETIZED_TRAFFIC")
    assert money["priority"] == prior["UNMONETIZED_TRAFFIC"]
    assert money["observed"]["calibration"]["applied"] is False
    assert "Amazon" in money["observed"]["calibration"]["reason"]
    few, _ = pathways.detect(
        evidence, {"LOW_CTR": {"n": 3, "multiplier": None, "reason": "n=3 < 5: prior stands"}}
    )
    low = next(o for o in few if o["code"] == "LOW_CTR")
    assert low["priority"] == prior["LOW_CTR"]
    assert low["observed"]["calibration"]["reason"] == "n=3 < 5: prior stands"


async def test_compute_stores_the_run_and_the_calibration(
    database: asyncpg.Pool, sources: list[SourceRead], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _computed(database)
    assert report["status"] == "OK"
    # Fixture opportunities were never drawn (holdout_at NULL): no holdout comparison.
    assert report["holdouts"]["status"] == "NO_ASSIGNMENTS"
    assert report["sources"]["hermes_ledger"] == {"status": "read", "edits": 3, "rolled_back": 1}
    coverage = report["coverage"]
    assert coverage["edit_records"] == TREATED + 3 and coverage["edits"] == TREATED + 3
    assert [w["analysable"] for w in coverage["windows"]] == [TREATED + 2] * 3
    assert [w["excluded"] for w in coverage["windows"]] == [{"rolled_back": 1}] * 3
    groups = {
        (g["dimension"], g["engine"], g["group"], g["window_weeks"]): g for g in report["groups"]
    }
    kind = groups[("engine_kind", "ace", "box_added", 4)]
    assert kind["n"] == TREATED and kind["clicks_per_week"]["mean"] == 2.5
    variant = groups[("hermes_variant", "hermes", "fixture-model / prompt fixture-prompt-1", 1)]
    assert variant["n"] == 2 and variant["clicks_per_week"]["verdict"] == "INSUFFICIENT_DATA"
    assert groups[("opportunity_code", None, "LOW_CTR", 4)]["n"] == TREATED

    run_id = await calibration.persist(report)
    stored = {
        (r["dimension"], r["engine"], r["group_key"], r["window_weeks"]): dict(r)
        for r in await database.fetch("SELECT * FROM learning_calibration")
    }
    assert set(stored) == {
        (dim, engine, key, w)
        for dim, engine, key in (
            ("engine_kind", "ace", "box_added"),
            ("engine_kind", "hermes", "TITLE"),
            ("opportunity_code", "", "LOW_CTR"),
        )
        for w in (1, 2, 4)
    }
    ace = stored[("engine_kind", "ace", "box_added", 4)]
    assert ace["n"] == TREATED and ace["multiplier"] == EXPECTED_MULTIPLIER
    assert ace["run_id"] == run_id and ace["method"].startswith("did-matched-controls/v1")
    hermes = stored[("engine_kind", "hermes", "TITLE", 1)]
    assert hermes["n"] == 2 and hermes["effect_mean"] is None and hermes["multiplier"] is None

    loaded = await calibration.load_for_pathways()
    assert loaded is not None and set(loaded) == {"LOW_CTR"}
    assert loaded["LOW_CTR"]["multiplier"] == EXPECTED_MULTIPLIER
    assert loaded["LOW_CTR"]["window_weeks"] == 4 and loaded["LOW_CTR"]["n"] == TREATED
    # The rollback lever: stored, reported, but priorities fall back to the priors.
    monkeypatch.setenv("LEARNING_CALIBRATION_ENABLED", "false")
    get_settings.cache_clear()
    assert await calibration.load_for_pathways() is None
    monkeypatch.delenv("LEARNING_CALIBRATION_ENABLED")
    get_settings.cache_clear()

    result = await learning.report()
    assert result["did"]["status"] == "OK" and result["did"]["run_id"] == run_id
    assert result["did"]["coverage"] == coverage and "calibration" not in result["did"]
    assert result["did"]["method"] == causal.METHOD
    assert len(result["calibration"]) == 9
    assert result["by_model_prompt"] == [
        {
            "model": "fixture-model",
            "prompt_version": "fixture-prompt-1",
            "mutations": 3,
            "validated": 2,
            "rolled_back": 1,
            "click_change_28d": learning.interval([]),
        }
    ]


async def test_partial_and_failed_runs_keep_the_calibration(
    database: asyncpg.Pool, sources: list[SourceRead], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _computed(database)
    await calibration.persist(report)
    before = await database.fetch("SELECT * FROM learning_calibration ORDER BY 1, 2, 3, 4")
    sources.append(SourceRead("aeo", "data/fixes/x.test.json", "failed", detail="HTTP 500"))
    partial = await calibration.compute(get_settings(), [SITE], today=END)
    assert partial["status"] == "PARTIAL"
    assert partial["unreadable_edit_sources"] == ["data/fixes/x.test.json"]
    await calibration.persist(partial)
    assert await database.fetch("SELECT * FROM learning_calibration ORDER BY 1, 2, 3, 4") == before

    async def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(calibration, "compute", boom)
    assert await calibration.refresh() == {
        "status": "FAILED",
        "error": "RuntimeError: fixture failure",
    }
    assert await database.fetch("SELECT * FROM learning_calibration ORDER BY 1, 2, 3, 4") == before
    did = (await learning.report())["did"]
    assert did["status"] == "PARTIAL" and did["last_attempt"]["status"] == "FAILED"
    assert did["last_attempt"]["error"] == "RuntimeError: fixture failure"


async def test_refresh_runs_once_a_day_and_retries_failures(
    database: asyncpg.Pool, sources: list[SourceRead], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _computed(database)
    calls: list[str] = []

    async def fake(settings: Any, sites: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("compute")
        return report

    monkeypatch.setattr(calibration, "compute", fake)
    first = await calibration.refresh_if_due()
    assert first is not None and first["status"] == "OK" and first["calibration_rows"] == 9
    assert first["analysable"] == {"1": TREATED + 2, "2": TREATED + 2, "4": TREATED + 2}
    now = datetime.now(UTC)
    assert await calibration.refresh_if_due(now=now + timedelta(hours=1)) is None
    assert await calibration.refresh_if_due(now=now + timedelta(hours=21)) is not None
    assert calls == ["compute", "compute"]
    await calibration.record_failure("fixture failure")
    assert await calibration.refresh_if_due(now=datetime.now(UTC) + timedelta(minutes=30)) is None
    assert await calibration.refresh_if_due(now=datetime.now(UTC) + timedelta(minutes=61))
    monkeypatch.setattr(calibration, "KEEP_RUNS", 2)
    await calibration.record_failure("fixture failure")
    assert await database.fetchval("SELECT count(*) FROM learning_runs") == 2


async def test_report_before_any_run(database: asyncpg.Pool) -> None:
    result = await learning.report()
    assert result["did"] == {"status": "NOT_COMPUTED", "last_attempt": None}
    assert result["calibration"] == [] and result["by_model_prompt"] == []
    assert "nothing is controlled for" in result["method"]
    assert await calibration.load_for_pathways() is None


async def test_holdouts_compare_only_opportunities_that_were_drawn(
    database: asyncpg.Pool, sources: list[SourceRead]
) -> None:
    none = await _computed(database)
    assert none["holdouts"]["status"] == "NO_ASSIGNMENTS"  # holdout=false, never drawn
    held = "(target LIKE '%/t-0/' OR target LIKE '%/t-1/')"
    await database.execute(
        f"UPDATE opportunities SET holdout = {held}, holdout_at = first_seen_at, "
        f"dispatch_state = CASE WHEN {held} THEN 'HELD_OUT' ELSE 'NOT_DISPATCHED' END "
        "WHERE code = 'LOW_CTR'"
    )
    holdouts = (await calibration.compute(get_settings(), [SITE], today=END))["holdouts"]
    assert holdouts["status"] == "COMPUTED" and holdouts["assigned"] == TREATED
    assert holdouts["anchor"].startswith("holdout_at")
    one = holdouts["windows"][0]
    # Every fixture URL was edited by ACE after its anchor: both holdouts are contaminated.
    assert (one["holdout"], one["dispatched"], one["contaminated"]) == (0, 4, 2)
    assert one["dispatched_edited"] == 4
    assert one["clicks_per_week"]["verdict"] == "INSUFFICIENT_DATA"
    # A row that was never drawn is not in the worked-on arm, although its holdout is false.
    await database.execute("UPDATE opportunities SET holdout_at = NULL WHERE target LIKE '%/t-2/'")
    fewer = (await calibration.compute(get_settings(), [SITE], today=END))["holdouts"]
    assert fewer["assigned"] == TREATED - 1 and fewer["windows"][0]["dispatched"] == 3


async def test_holdouts_need_the_draw_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database with `holdout` but no `holdout_at` cannot tell drawn rows from the rest."""

    class OnlyHoldout:
        async def fetch(self, query: str, *args: Any) -> list[dict[str, str]]:
            return [{"column_name": "holdout"}]

    async def pool() -> OnlyHoldout:
        return OnlyHoldout()

    monkeypatch.setattr(calibration.db, "pool", pool)
    assert await calibration.holdout_units() == ("NOT_AVAILABLE", None, [])


async def test_detection_in_the_ledger_activity_reads_the_calibration(
    database: asyncpg.Pool, sources: list[SourceRead]
) -> None:
    await calibration.persist(await _computed(database))
    rows = [
        {"page": f"https://{SITE}/{p}/", "clicks": c, "impressions": 1000, "ctr": c / 1000}
        | {"position": 3.0}
        for p, c in (("a", 60), ("b", 50), ("c", 55), ("weak", 10))
    ]
    evidence = [
        {"evidence_id": "ev", "site_id": SITE, "kind": "top_pages", "payload": {"rows": rows}}
    ]
    prior = next(o for o in pathways.detect(evidence)[0] if o["code"] == "LOW_CTR")
    counts = await ledger._record_opportunities(evidence)
    assert counts["calibrated"] == 1
    stored = await database.fetchrow(
        "SELECT priority, observed FROM opportunities WHERE opportunity_id = $1",
        prior["opportunity_id"],
    )
    observed = json.loads(stored["observed"])
    assert observed["calibration"]["multiplier"] == EXPECTED_MULTIPLIER
    assert observed["calibration"]["applied"] is True
    assert float(stored["priority"]) == round(prior["priority"] * EXPECTED_MULTIPLIER, 3)


async def test_scheduler_runs_learning_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    calls: list[int] = []

    async def fake(settings: Any) -> dict[str, Any]:
        calls.append(1)
        await release.wait()
        return {"status": "OK"}

    monkeypatch.setattr(autonomous_scheduler.calibration, "refresh_if_due", fake)
    settings = get_settings()
    task, checked = await autonomous_scheduler.learning_pass(settings, None, 0.0)
    assert task is not None and checked > 0
    await asyncio.sleep(0)
    same, again = await autonomous_scheduler.learning_pass(settings, task, checked)
    assert same is task and again == checked and calls == [1]  # still running: no second one
    release.set()
    await task
    done, later = await autonomous_scheduler.learning_pass(settings, task, checked)
    assert done is None and later == checked  # collected; next check after CHECK_SECONDS
    monkeypatch.setattr(autonomous_scheduler.calibration, "CHECK_SECONDS", 0)
    task, _ = await autonomous_scheduler.learning_pass(settings, None, checked)
    assert task is not None
    release.set()
    await task
    assert calls == [1, 1]


def test_hermes_edit_is_an_engine_edit() -> None:
    # The DiD treats Hermes like any other engine; its refs never collide with the engines'.
    item = EngineEdit("hermes", SITE, f"https://{SITE}/a/", "TITLE", None, EDIT_DAY, "hermes:m1")
    built, unusable = causal.build_interventions([item], variants={"hermes:m1": "m / prompt p"})
    assert unusable == 0 and built[0].variant == "m / prompt p" and built[0].url == "x.test/a/"
