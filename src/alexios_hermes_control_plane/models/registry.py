import asyncio
from dataclasses import dataclass

from pydantic import BaseModel

from alexios_hermes_control_plane.config import Settings

from .base import ModelAdapter
from .openai_compatible import OpenAICompatibleAdapter
from .openai_responses import OpenAIResponsesAdapter
from .responses_compatible import ResponsesCompatibleAdapter


@dataclass(frozen=True)
class ModelTarget:
    adapter: ModelAdapter[BaseModel]
    model: str


class ModelRegistry:
    _shared: dict[tuple[int, int], "ModelRegistry"] = {}

    @classmethod
    def shared(cls, settings: Settings) -> "ModelRegistry":
        """One registry (and one pooled HTTP client per provider) per settings object and loop."""
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (id(settings), loop_id)
        registry = cls._shared.get(key)
        if registry is None or registry.settings is not settings:
            registry = cls(settings)
            cls._shared[key] = registry
        return registry

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._targets: dict[str, ModelTarget] = {}
        self._configure()

    def _configure(self) -> None:
        s = self.settings
        if s.openai_api_key:
            for role, model, effort in (
                ("chief_of_staff", s.openai_luna_model, s.openai_luna_reasoning),
                ("strategist", s.openai_terra_model, s.openai_terra_reasoning),
                ("judge", s.openai_sol_model, s.openai_sol_reasoning),
            ):
                self._targets[role] = ModelTarget(
                    OpenAIResponsesAdapter(
                        api_key=s.openai_api_key,
                        base_url=s.openai_base_url,
                        reasoning_effort=effort,
                        max_tokens=s.model_output_token_reserve,
                    ),
                    model,
                )
            if s.premium_review_enabled and s.premium_review_model:
                self._targets["premium_reviewer"] = ModelTarget(
                    OpenAIResponsesAdapter(
                        api_key=s.openai_api_key,
                        base_url=s.openai_base_url,
                        reasoning_effort=s.premium_review_reasoning,
                        max_tokens=s.model_output_token_reserve,
                    ),
                    s.premium_review_model,
                )

        if s.glm_base_url and s.glm_api_key:
            self._targets["diagnostician"] = ModelTarget(
                OpenAICompatibleAdapter(
                    base_url=s.glm_base_url,
                    api_key=s.glm_api_key,
                    reasoning_effort="low",
                ),
                s.glm_model,
            )
        if s.glm_flash_base_url and s.glm_flash_api_key:
            self._targets["verifier"] = ModelTarget(
                OpenAICompatibleAdapter(
                    base_url=s.glm_flash_base_url,
                    api_key=s.glm_flash_api_key,
                    reasoning_effort="low",
                ),
                s.glm_flash_model,
            )
        if s.deepseek_api_key:
            self._targets["implementer"] = ModelTarget(
                ResponsesCompatibleAdapter(
                    base_url=s.deepseek_base_url,
                    api_key=s.deepseek_api_key,
                    reasoning_effort=s.deepseek_reasoning,
                    max_tokens=s.model_output_token_reserve,
                ),
                s.deepseek_model,
            )

    def get(self, role: str) -> ModelTarget:
        try:
            return self._targets[role]
        except KeyError as exc:
            raise RuntimeError(f"Model role '{role}' is not configured") from exc

    def configured_roles(self) -> set[str]:
        return set(self._targets)

    def routing(self) -> dict[str, str]:
        """Role -> adapter/model/effort, for fingerprints: a routing change invalidates reuse."""
        out: dict[str, str] = {}
        for role, target in self._targets.items():
            effort = getattr(target.adapter, "reasoning_effort", None)
            cap = getattr(target.adapter, "max_tokens", None)
            out[role] = f"{type(target.adapter).__name__}:{target.model}:{effort}:{cap}"
        return out
