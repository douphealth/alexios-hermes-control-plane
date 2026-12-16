from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import system_status


async def test_status_is_derived_from_ledger_rows_only(database: None) -> None:
    empty = await system_status.snapshot(get_settings())
    assert empty["running_analyses"] == [] and empty["latest_run"] is None
    assert empty["kill_switch"] is False

    connection_pool = await pool()
    await connection_pool.execute(
        "INSERT INTO runs(run_id, objective, mode, status) VALUES "
        "('r-new', 'o', 'READ_ONLY', 'RUNNING'), ('r-busy', 'o', 'READ_ONLY', 'RUNNING')"
    )
    await connection_pool.execute(
        "INSERT INTO runs(run_id, objective, mode, status, completed_at) VALUES "
        "('r-done', 'o', 'READ_ONLY', 'DONE', now() - interval '1 hour'), "
        "('r-bad', 'o', 'READ_ONLY', 'FAILED', now() - interval '2 hours')"
    )
    await connection_pool.execute(
        "INSERT INTO agent_results(run_id, agent, model, prompt_version, result_json) "
        "VALUES('r-busy', 'diagnostician', 'm', 'p', '{}')"
    )
    await connection_pool.execute(
        "INSERT INTO inference_attempts(attempt_id, role, tier, provider, model, fingerprint, "
        "state, reserved_usd, reserved_tokens) "
        "VALUES(gen_random_uuid(), 'judge', 'specialist', 'openai', 'm', 'f', 'RESERVED', 0, 0)"
    )
    await connection_pool.execute(
        "INSERT INTO control_flags(scope, paused, reason, set_by) "
        "VALUES('global', true, 'test', 'test')"
    )
    status = await system_status.snapshot(get_settings())
    phases = {r["run_id"]: r["phase"] for r in status["running_analyses"]}
    assert phases == {"r-new": "COLLECTING_EVIDENCE", "r-busy": "ANALYZING (last: diagnostician)"}
    assert [c["role"] for c in status["model_calls_in_flight"]] == ["judge"]
    assert status["latest_run"]["run_id"] == "r-done"
    assert status["latest_failure"]["run_id"] == "r-bad"
    assert status["runs_24h"] == {"DONE": 1, "FAILED": 1, "RUNNING": 2}
    assert status["kill_switch"] is True
