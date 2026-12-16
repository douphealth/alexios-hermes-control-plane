"""Mutation ledger activities against PostgreSQL through the shared pool."""

import asyncpg  # type: ignore[import-untyped]
from temporal_fakes import MUTATION, RECEIPT

from alexios_hermes_control_plane.activities.mutation_guard import (
    mutation_candidate_eligible,
    mutation_target_eligible,
)
from alexios_hermes_control_plane.activities.outcomes import (
    list_due_measurements,
    record_autonomous_mutation,
)


async def test_validated_mutation_blocks_target_and_duplicate(database: asyncpg.Pool) -> None:
    site, url = MUTATION["site_id"], MUTATION["target_url"]
    assert (await mutation_target_eligible(site, url, 7))["eligible"] is True

    validated = {**RECEIPT, "status": "VALIDATED"}
    await record_autonomous_mutation("wf-1", MUTATION, validated, {"28": {"status": "OK"}})
    await record_autonomous_mutation("wf-1", MUTATION, validated, {"28": {"status": "OK"}})
    assert await database.fetchval("SELECT count(*) FROM autonomous_mutations") == 1

    target = await mutation_target_eligible(site, url.rstrip("/"), 7)
    assert target["eligible"] is False and target["reason"] == "URL_COOLDOWN_ACTIVE"
    candidate = await mutation_candidate_eligible(MUTATION, 7)
    assert candidate["eligible"] is False
    assert candidate["reason"] == "EXACT_MUTATION_ALREADY_VALIDATED"
    # Applied just now: no 7/14/28-day window is due yet.
    assert await list_due_measurements(50) == []
