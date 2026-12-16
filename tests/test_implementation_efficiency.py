import pytest

from alexios_hermes_control_plane.activities.implementation import (
    _deterministic_mutation_id,
    _is_noop,
)
from alexios_hermes_control_plane.schemas.execution import (
    MutationType,
    WordPressMutation,
    WordPressSnapshot,
)


def _snapshot() -> WordPressSnapshot:
    return WordPressSnapshot(
        site_id="example.com",
        post_id=42,
        post_type="posts",
        url="https://example.com/post/",
        slug="post",
        status="publish",
        title_raw="Existing title",
        content_raw="<p>Existing content</p>",
    )


def _mutation(value: str, mutation_id: str = "provider-generated") -> WordPressMutation:
    return WordPressMutation(
        mutation_id=mutation_id,
        site_id="example.com",
        target_url="https://example.com/post/",
        post_id=42,
        mutation_type=MutationType.TITLE,
        value=value,
        reason="Evidence-backed title improvement",
        evidence_ids=["e1"],
    )


def test_deterministic_mutation_id_ignores_provider_generated_id() -> None:
    first = _mutation("Better title", "random-a")
    second = _mutation("Better title", "random-b")
    assert _deterministic_mutation_id(first) == _deterministic_mutation_id(second)


def test_deterministic_mutation_id_changes_with_value() -> None:
    assert _deterministic_mutation_id(_mutation("Title A")) != _deterministic_mutation_id(
        _mutation("Title B")
    )


def test_noop_title_is_filtered() -> None:
    assert _is_noop(_mutation(" Existing title "), _snapshot()) is True
    assert _is_noop(_mutation("Improved title"), _snapshot()) is False


async def _implement(
    monkeypatch: "pytest.MonkeyPatch", mutations: list[WordPressMutation], evidence: list[str]
) -> dict[str, object]:
    from alexios_hermes_control_plane.activities import implementation
    from alexios_hermes_control_plane.models.mock import MockModelAdapter
    from alexios_hermes_control_plane.models.registry import ModelTarget
    from alexios_hermes_control_plane.schemas.execution import ImplementationPlan

    plan = ImplementationPlan(summary="title change", mutations=mutations)
    target = ModelTarget(MockModelAdapter({ImplementationPlan: plan}), "mock")

    class Registry:
        def get(self, role: str) -> ModelTarget:
            return target

    monkeypatch.setattr(implementation.ModelRegistry, "shared", lambda settings: Registry())
    intervention = {
        "rank": 1,
        "title": "t",
        "target": "https://www.example.com/post",
        "action": "a",
        "impact": 5,
        "confidence": 0.6,
        "revenue_alignment": 5,
        "effort": 2,
        "risk": "low",
        "reversibility": 9,
        "time_to_signal": 5,
        "evidence_ids": evidence,
        "expected_signal": "CTR",
        "production_eligible": True,
    }
    return await implementation.run_implementer(intervention, _snapshot().model_dump())


async def test_implementer_inherits_intervention_evidence(
    monkeypatch: "pytest.MonkeyPatch",
    database: object,
) -> None:
    bare = _mutation("Better title").model_copy(update={"evidence_ids": []})
    result = await _implement(monkeypatch, [bare], ["e1", "e2"])
    [mutation] = result["plan"]["mutations"]  # type: ignore[index]
    assert mutation["evidence_ids"] == ["e1", "e2"]


async def test_implementer_rejections_are_not_retried(
    monkeypatch: "pytest.MonkeyPatch", database: object
) -> None:
    from temporalio.exceptions import ApplicationError

    # Each case answers the same request differently; the gateway would (correctly) reuse the
    # first validated answer for an identical request, so the request cache is off here.
    monkeypatch.setenv("INFERENCE_CACHE_TTL_HOURS", "0")
    from alexios_hermes_control_plane.config import get_settings

    get_settings.cache_clear()
    moved = _mutation("Better title").model_copy(update={"target_url": "https://example.com/x/"})
    with pytest.raises(ApplicationError) as error:
        await _implement(monkeypatch, [moved], ["e1"])
    assert error.value.non_retryable and "target URL" in str(error.value)
    with pytest.raises(ApplicationError, match="no evidence"):
        await _implement(monkeypatch, [_mutation("Better title")], [])
    invented = _mutation("Better title").model_copy(update={"evidence_ids": ["ghost"]})
    with pytest.raises(ApplicationError, match="outside"):
        await _implement(monkeypatch, [invented], ["e1"])
