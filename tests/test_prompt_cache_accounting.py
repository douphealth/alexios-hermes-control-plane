"""Provider prompt caching: cached input tokens read from each API's usage fields (as the installed
openai SDK types define them), recorded per attempt, priced at the optional cached_input_per_mtok
(default: the full input price) and surfaced as a share in the spend summary."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from openai.types.completion_usage import CompletionUsage, PromptTokensDetails
from openai.types.responses.response_usage import (
    InputTokensDetails,
    OutputTokensDetails,
    ResponseUsage,
)
from pydantic import BaseModel
from test_inference_gateway import Answer, FakeAdapter

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.models import (
    openai_compatible,
    openai_responses,
    responses_compatible,
)
from alexios_hermes_control_plane.models.base import Invocation
from alexios_hermes_control_plane.models.registry import ModelTarget
from alexios_hermes_control_plane.services import inference
from alexios_hermes_control_plane.services.pricing import cost_usd, parse_pricing


def test_cached_input_price_is_optional_and_defaults_to_the_input_price() -> None:
    pricing = parse_pricing(
        json.dumps(
            {
                "full": {"input_per_mtok": 2, "output_per_mtok": 10},
                "cached": {
                    "input_per_mtok": 2,
                    "output_per_mtok": 10,
                    "cached_input_per_mtok": 0.5,
                },
            }
        )
    )
    assert pricing["full"].cached_input == Decimal(2)
    # 1000 input tokens of which 800 cached, 100 output.
    assert cost_usd("full", 1000, 100, pricing, 800) == Decimal("0.003000")
    assert cost_usd("cached", 1000, 100, pricing, 800) == Decimal("0.001800")
    assert cost_usd("cached", 1000, 100, pricing) == Decimal("0.003000")  # unknown: full price
    assert cost_usd("cached", 1000, 100, pricing, 5000) == Decimal("0.001500")  # clamped
    for bad in (
        '{"m": {"input_per_mtok": 1, "output_per_mtok": 1, "cached_input_per_mtok": -1}}',
        '{"m": {"input_per_mtok": 1, "output_per_mtok": 1, "cached_input_per_mtok": "x"}}',
    ):
        with pytest.raises(ValueError):
            parse_pricing(bad)


def test_responses_sdk_usage_fields() -> None:
    usage = ResponseUsage(
        input_tokens=1500,
        input_tokens_details=InputTokensDetails(cached_tokens=1280, cache_write_tokens=0),
        output_tokens=90,
        output_tokens_details=OutputTokensDetails(reasoning_tokens=10),
        total_tokens=1590,
    )
    assert openai_responses._input_detail(usage, "cached_tokens") == 1280
    assert openai_responses._input_detail(usage, "cache_write_tokens") == 0
    assert openai_responses._input_detail(None, "cached_tokens") is None


def _client(responses: list[dict[str, Any]]) -> Any:
    queue = list(responses)

    @asynccontextmanager
    async def borrowed(purpose: str, **_: Any) -> AsyncIterator[httpx.AsyncClient]:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=queue.pop(0))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    return borrowed


class Out(BaseModel):
    text: str


async def test_chat_completions_usage_fields_summed_over_the_repair_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def completion(content: str, cached: int | None) -> dict[str, Any]:
        usage = CompletionUsage(
            prompt_tokens=1200,
            completion_tokens=40,
            total_tokens=1240,
            prompt_tokens_details=PromptTokensDetails(cached_tokens=cached),
        )
        return {
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": usage.model_dump(),
        }

    monkeypatch.setattr(
        openai_compatible,
        "borrowed_client",
        _client([completion("not json", 1024), completion('{"text": "ok"}', 1152)]),
    )
    adapter: openai_compatible.OpenAICompatibleAdapter[Out] = (
        openai_compatible.OpenAICompatibleAdapter(base_url="https://x.test/v1", api_key="k")
    )
    invocation = await adapter.invoke_structured(
        model="m", system="s", user="u", response_model=Out
    )
    assert invocation.output.text == "ok"
    assert (invocation.input_tokens, invocation.cached_input_tokens) == (2400, 2176)
    assert invocation.cache_write_tokens is None  # not reported: missing, not zero


async def test_responses_compatible_usage_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "id": "resp-1",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"text":"a"}'}]}
        ],
        "usage": {
            "input_tokens": 2000,
            "input_tokens_details": {"cached_tokens": 1792, "cache_write_tokens": 0},
            "output_tokens": 30,
            "total_tokens": 2030,
        },
    }
    monkeypatch.setattr(responses_compatible, "borrowed_client", _client([body]))
    adapter: responses_compatible.ResponsesCompatibleAdapter[Out] = (
        responses_compatible.ResponsesCompatibleAdapter(base_url="https://x.test/v1", api_key="k")
    )
    invocation = await adapter.invoke_structured(
        model="m", system="s", user="u", response_model=Out
    )
    assert (invocation.cached_input_tokens, invocation.cache_write_tokens) == (1792, 0)


class CachingAdapter(FakeAdapter):
    def __init__(self, cached: int | None, request_id: str) -> None:
        super().__init__(usage=(1000, 100))
        self.cached = cached
        self.request_id = request_id

    async def invoke_structured(self, **kwargs: Any) -> Invocation[Any]:
        base = await super().invoke_structured(**kwargs)
        return Invocation(
            output=base.output,
            latency_ms=1,
            input_tokens=1000,
            output_tokens=100,
            total_tokens=1100,
            provider_request_id=self.request_id,
            cached_input_tokens=self.cached,
            cache_write_tokens=0 if self.cached is not None else None,
        )


async def test_cached_tokens_recorded_priced_and_summarised(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alexios_hermes_control_plane.activities.ledger import ledger_record_agent_result

    monkeypatch.setenv(
        "MODEL_PRICING_JSON",
        json.dumps({"m": {"input_per_mtok": 2, "output_per_mtok": 10, "cached_input_per_mtok": 1}}),
    )
    monkeypatch.setenv("INFERENCE_CACHE_TTL_HOURS", "0")
    get_settings.cache_clear()
    assert (await inference.spend_today())["cached_input_share"] is None  # nothing reported yet

    async def call(adapter: FakeAdapter, user: str) -> inference.Outcome[Answer]:
        return await inference.invoke(
            "strategist",
            system="sys",
            user=user,
            response_model=Answer,
            run_id="run-1",
            target=ModelTarget(adapter, "m"),
            settings=get_settings(),
        )

    cached = await call(CachingAdapter(800, "req-cached"), "q1")
    unreported = await call(CachingAdapter(None, "req-plain"), "q2")
    # (200 * 2 + 800 * 1 + 100 * 10) / 1e6 and, unreported, everything at the input price.
    assert cached.cost_usd == Decimal("0.002200")
    assert unreported.cost_usd == Decimal("0.003000")
    rows = await database.fetch(
        "SELECT provider_request_id, cached_input_tokens, cache_write_tokens, cost_usd"
        " FROM inference_attempts ORDER BY created_at"
    )
    assert [tuple(r) for r in rows] == [
        ("req-cached", 800, 0, Decimal("0.002200")),
        ("req-plain", None, None, Decimal("0.003000")),
    ]
    spend = await inference.spend_today()
    assert spend["cache_reported_calls"] == 1
    assert spend["cached_input_tokens"] == 800
    assert spend["cached_input_share"] == 0.8  # over calls that reported it only

    # The agent result carries the gateway's price for its provider request, not a re-pricing.
    await database.execute(
        "INSERT INTO runs(run_id, objective, mode, status) VALUES('r','grow','READ_ONLY','RUNNING')"
    )
    agent = {
        "status": "SUCCESS",
        "summary": "s",
        "agent": "strategist",
        "model": "m",
        "prompt_version": "p",
        "input_tokens": 1000,
        "output_tokens": 100,
    }
    await ledger_record_agent_result("r", {**agent, "provider_request_id": "req-cached"})
    await ledger_record_agent_result("r", {**agent, "provider_request_id": "req-unknown"})
    costs = await database.fetch("SELECT cost_usd FROM agent_results ORDER BY id")
    assert [r["cost_usd"] for r in costs] == [Decimal("0.002200"), Decimal("0.003000")]
