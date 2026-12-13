import hashlib
import json
from typing import Any, NoReturn

from temporalio import activity
from temporalio.exceptions import ApplicationError

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models.registry import ModelRegistry
from alexios_hermes_control_plane.schemas.common import Intervention
from alexios_hermes_control_plane.schemas.execution import (
    ImplementationPlan,
    WordPressMutation,
    WordPressSnapshot,
)
from alexios_hermes_control_plane.services import inference
from alexios_hermes_control_plane.services.identity import same_resource

_IMPLEMENTER_SYSTEM = """You are the guarded WordPress implementer for an autonomous
organic-growth system. Create the smallest high-confidence change that implements the approved
intervention on the exact existing post snapshot. Preserve user intent, factual claims, author
voice, affiliate disclosures, shortcodes, embeds, media references, and valid HTML. Never invent
evidence, statistics, experience, products, prices, ratings, citations, medical claims, or
credentials. Prefer one mutation. Use only TITLE or CONTENT mutations. Do not change URLs, slugs,
status, plugins, themes, canonical tags, or site-wide settings. Every mutation must cite evidence
IDs from the approved intervention. If the intervention cannot be safely implemented from the
supplied snapshot, return zero mutations."""


def _deterministic_mutation_id(mutation: WordPressMutation) -> str:
    canonical = "\x1f".join(
        (
            mutation.site_id,
            str(mutation.post_id),
            mutation.target_url.rstrip("/"),
            mutation.mutation_type.value,
            mutation.value.strip(),
        )
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"mutation-{digest}"


def _is_noop(mutation: WordPressMutation, snapshot: WordPressSnapshot) -> bool:
    current = (
        snapshot.title_raw if mutation.mutation_type.value == "TITLE" else snapshot.content_raw
    )
    return mutation.value.strip() == current.strip()


_CONTROL_FIELDS = {"finding_ids", "production_eligible", "grounding"}
_SNAPSHOT_CONTROL_FIELDS = {"title_sha256", "content_sha256", "mode", "public_signals"}


def _reject(reason: str) -> NoReturn:
    """Deterministic plan violations are not retried: another model call would not be safer."""
    raise ApplicationError(reason, type="PLAN_REJECTED", non_retryable=True)


@activity.defn
async def run_implementer(
    intervention_payload: dict[str, Any], snapshot_payload: dict[str, Any]
) -> dict[str, Any]:
    intervention = Intervention.model_validate(intervention_payload)
    snapshot = WordPressSnapshot.model_validate(snapshot_payload)
    ModelRegistry.shared(get_settings()).get("implementer")
    allowed_evidence = set(intervention.evidence_ids)
    if not allowed_evidence:
        # Decided before any model call: nothing may be implemented from unevidenced work.
        _reject("Intervention has no evidence; nothing may be implemented from it")
    user = json.dumps(
        {
            # Grounding metadata and version hashes are for the control plane, not the model.
            "intervention": intervention.model_dump(mode="json", exclude=_CONTROL_FIELDS),
            "snapshot": snapshot.model_dump(mode="json", exclude=_SNAPSHOT_CONTROL_FIELDS),
            "constraints": {
                "site_id": snapshot.site_id,
                "post_id": snapshot.post_id,
                "target_url": intervention.target,
                "allowed_mutation_types": ["TITLE", "CONTENT"],
                "max_mutations": 2,
            },
        },
        separators=(",", ":"),
    )
    try:
        outcome = await inference.invoke(
            "implementer",
            system=_IMPLEMENTER_SYSTEM,
            user=user,
            response_model=ImplementationPlan,
            prompt_cache_key="ahcp:implementer:v1",
        )
    except inference.InferenceRefused as exc:
        raise ApplicationError(
            f"INFERENCE_REFUSED: {exc.reason}", type="InferenceRefused", non_retryable=True
        ) from exc
    plan = outcome.output
    normalized_mutations: list[WordPressMutation] = []
    for mutation in plan.mutations:
        if mutation.site_id != snapshot.site_id:
            _reject("Implementer changed the target site")
        if mutation.post_id != snapshot.post_id:
            _reject("Implementer changed the target post")
        if not same_resource(mutation.target_url, intervention.target):
            _reject("Implementer changed the approved target URL")
        if not set(mutation.evidence_ids).issubset(allowed_evidence):
            _reject("Implementer referenced evidence outside the approved intervention")
        if not mutation.evidence_ids:
            # The mutation executes the intervention, so it carries the intervention's evidence.
            mutation = mutation.model_copy(update={"evidence_ids": sorted(allowed_evidence)})
        if _is_noop(mutation, snapshot):
            continue
        normalized_mutations.append(
            mutation.model_copy(update={"mutation_id": _deterministic_mutation_id(mutation)})
        )
    plan = plan.model_copy(update={"mutations": normalized_mutations})
    return {
        "plan": plan.model_dump(mode="json"),
        "telemetry": {
            "agent": "implementer",
            **outcome.telemetry(),
        },
    }
