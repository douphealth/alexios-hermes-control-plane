"""Index Engine adapter: the verified GET /api/data/summary contract, and nothing else."""

from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from alexios_hermes_control_plane.activities import index_engine
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services.capabilities import capabilities, unavailable_summary

BASE = "https://index-engine.example"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def summary(schema: int = 2, generated_at: str = "2026-12-11T06:00:00+00:00") -> dict[str, Any]:
    return {
        "generated_at": generated_at,
        "evidence_schema": schema,
        "sites": [
            {
                "site": "gearuptofit.com",
                "urls": 812,
                "counts": {"INDEXED": 640, "NOT_INDEXED": 120, "BROKEN": 4},
                "flags": {"THIN": 30, "ORPHAN": 12},
                "data_health": {"gsc": "ok"},
                "setup": {"internal": "operational detail"},
                "disabled": False,
            },
            {"site": "plantastichaven.com", "urls": 10, "disabled": True},
        ],
        "requests": [],
    }


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    monkeypatch.setenv("INDEX_ENGINE_URL", BASE + "/")
    monkeypatch.setenv("INDEX_ENGINE_READ_TOKEN", "r" * 32)
    get_settings.cache_clear()
    fake = SimpleNamespace(requests=[], state={"status": 200, "body": summary()})

    def handler(request: httpx.Request) -> httpx.Response:
        fake.requests.append(request)
        return httpx.Response(fake.state["status"], json=fake.state["body"])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(index_engine, "shared_client", lambda *a, **k: client)
    yield fake
    get_settings.cache_clear()


SITES = [
    {"site": "www.GearUpToFit.com"},
    {"site": "plantastichaven.com"},
    {"site": "frenchyfab.com"},
]


async def test_reads_only_the_summary_with_the_read_token(configured: SimpleNamespace) -> None:
    result = await index_engine.collect_index_engine_evidence(SITES)
    [request] = configured.requests
    assert request.method == "GET" and str(request.url) == BASE + "/api/data/summary"
    assert request.headers["Authorization"] == "Bearer " + "r" * 32
    [item] = result["evidence"]
    assert item["source"] == "index_engine" and item["site_id"] == "gearuptofit.com"
    assert item["payload"]["counts"]["BROKEN"] == 4
    assert "setup" not in item["payload"]  # operational detail is not decision evidence
    assert "INDEXED=640" in item["summary"]
    assert any("plantastichaven.com: disabled" in e for e in result["errors"])
    assert any("frenchyfab.com: not in the Index Engine summary" in e for e in result["errors"])


async def test_evidence_ids_are_stable_and_content_addressed(configured: SimpleNamespace) -> None:
    first = (await index_engine.collect_index_engine_evidence(SITES))["evidence"][0]
    again = (await index_engine.collect_index_engine_evidence(SITES))["evidence"][0]
    assert first["evidence_id"] == again["evidence_id"]
    configured.state["body"] = summary(generated_at="2026-12-11T07:00:00+00:00")
    moved = (await index_engine.collect_index_engine_evidence(SITES))["evidence"][0]
    assert moved["evidence_id"] != first["evidence_id"]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, summary(schema=3), "evidence_schema 3 != 2"),
        (401, {"error": "unauthorized"}, "HTTP 401"),
        (200, {"sites": "nope"}, "ValidationError"),
    ],
)
async def test_contract_violations_are_errors_not_evidence(
    configured: SimpleNamespace, status: int, body: dict[str, Any], expected: str
) -> None:
    configured.state.update(status=status, body=body)
    result = await index_engine.collect_index_engine_evidence(SITES)
    assert result["evidence"] == []
    assert expected in result["errors"][0]


def test_stale_summary_is_marked() -> None:
    parsed = index_engine.IndexEngineSummary.model_validate(
        summary(generated_at="2026-12-01T00:00:00+00:00")
    )
    [item], _ = index_engine.summary_evidence(parsed, SITES[:1], BASE, NOW)
    assert item["payload"]["stale"] is True and "STALE" in item["summary"]


async def test_unconfigured_is_unavailable_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("INDEX_ENGINE_URL", raising=False)
    monkeypatch.delenv("INDEX_ENGINE_READ_TOKEN", raising=False)
    get_settings.cache_clear()
    monkeypatch.setattr(index_engine, "shared_client", lambda *a, **k: pytest.fail("no I/O"))
    result = await index_engine.collect_index_engine_evidence(SITES)
    assert result["evidence"] == [] and "unavailable" in result["note"]
    settings = get_settings()
    status = {c["id"]: c["status"] for c in capabilities(settings)}
    assert status["index_engine"] == "UNAVAILABLE"
    assert status["backlink_command_center"] == "UNAVAILABLE"
    assert status["growthpilot_ai"] == "UNAVAILABLE"
    assert any(s.startswith("index_engine (") for s in unavailable_summary(settings))
    get_settings.cache_clear()
