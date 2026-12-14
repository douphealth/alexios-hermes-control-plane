from typing import Any

from temporalio import activity

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.schemas.common import RunMode
from alexios_hermes_control_plane.schemas.execution import WordPressMutation
from alexios_hermes_control_plane.services import write_ownership

_DEFAULT_COOLDOWN_DAYS = 7


@activity.defn
async def mutation_target_eligible(
    site_id: str,
    target_url: str,
    cooldown_days: int = _DEFAULT_COOLDOWN_DAYS,
) -> dict[str, Any]:
    """Reject recently changed URLs before an expensive implementer call."""
    if cooldown_days < 1:
        raise ValueError("cooldown_days must be >= 1")
    async with (await db.pool()).acquire() as connection:
        row = await connection.fetchrow(
            """
            SELECT mutation_id, mutation_type, applied_at,
                   applied_at <= now() - ($3 * interval '1 day') AS cooldown_matured
            FROM autonomous_mutations
            WHERE site_id=$1
              AND rtrim(target_url, '/')=rtrim($2, '/')
              AND status='VALIDATED'
              AND rolled_back=false
            ORDER BY applied_at DESC
            LIMIT 1
            """,
            site_id,
            target_url,
            cooldown_days,
        )
    if row is None:
        return {"eligible": True, "reason": "NO_PRIOR_VALIDATED_MUTATION"}
    if not bool(row["cooldown_matured"]):
        return {
            "eligible": False,
            "reason": "URL_COOLDOWN_ACTIVE",
            "cooldown_days": cooldown_days,
            "prior_mutation_id": str(row["mutation_id"]),
            "prior_mutation_type": str(row["mutation_type"]),
            "applied_at": row["applied_at"].isoformat(),
        }
    return {
        "eligible": True,
        "reason": "COOLDOWN_MATURED",
        "cooldown_days": cooldown_days,
        "prior_mutation_id": str(row["mutation_id"]),
    }


@activity.defn
async def mutation_candidate_eligible(
    mutation_payload: dict[str, Any],
    cooldown_days: int = _DEFAULT_COOLDOWN_DAYS,
    mode: str | None = None,
) -> dict[str, Any]:
    """Reject an exact previously validated mutation and re-check URL cooldown before apply.

    With mode PRODUCTION_APPROVED, first skip a write the ownership contract refuses (another
    engine owns its scope, or the contract cannot be read): the reserved write path would refuse
    it anyway (activities/wordpress.py), so no baseline read, reservation or lock is spent on it.
    Workflows recorded before the mode was passed send none and keep the old checks only.
    """
    mutation = WordPressMutation.model_validate(mutation_payload)
    if mode is not None and RunMode(mode) == RunMode.PRODUCTION_APPROVED:
        refusal = await write_ownership.write_refusal(get_settings(), mutation.mutation_type)
        if refusal is not None:
            return {"eligible": False, "reason": refusal}
    async with (await db.pool()).acquire() as connection:
        duplicate = await connection.fetchrow(
            """
            SELECT mutation_id, applied_at
            FROM autonomous_mutations
            WHERE mutation_id=$1 AND status='VALIDATED' AND rolled_back=false
            LIMIT 1
            """,
            mutation.mutation_id,
        )
    if duplicate is not None:
        return {
            "eligible": False,
            "reason": "EXACT_MUTATION_ALREADY_VALIDATED",
            "prior_mutation_id": str(duplicate["mutation_id"]),
            "applied_at": duplicate["applied_at"].isoformat(),
        }
    return await mutation_target_eligible(
        mutation.site_id,
        mutation.target_url,
        cooldown_days,
    )
