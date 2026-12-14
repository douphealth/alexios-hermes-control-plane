"""Hermes's write path against the ownership contract (services/write_ownership.py) and the
autonomous candidate guard's early skip (activities/mutation_guard.py). SYNTHETIC contracts."""

from typing import Any

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from engine_fixtures import OWNERSHIP_YAML

from alexios_hermes_control_plane.activities.mutation_guard import mutation_candidate_eligible
from alexios_hermes_control_plane.config import Settings, get_settings
from alexios_hermes_control_plane.schemas.execution import MutationType
from alexios_hermes_control_plane.services import repo_files, write_ownership
from alexios_hermes_control_plane.services.ownership import Ownership, parse_ownership
from alexios_hermes_control_plane.services.repo_files import ExportTooLarge

# Captured at import, before the autouse fixture (tests/conftest.py) replaces it per test.
REAL_LOAD = write_ownership.load_contract
AEO_OWNS_CONTENT = parse_ownership(OWNERSHIP_YAML)
MUTATION = {
    "mutation_id": "m-own",
    "site_id": "gearuptofit.com",
    "target_url": "https://gearuptofit.com/best-running-shoes/",
    "post_id": 7,
    "mutation_type": "TITLE",
    "value": "Best Running Shoes (2026)",
    "reason": "CTR below the position benchmark",
    "evidence_ids": ["e1"],
}


def _with(owns: dict[str, list[str]]) -> Ownership:
    engines = "".join(
        f"  {name}:\n    repo: example/{name}\n    owns: [{', '.join(scopes)}]\n"
        for name, scopes in owns.items()
    )
    return parse_ownership(
        f'version: 3\nupdated: "2026-12-13"\nengines:\n{engines}writes:\n  seo_title: x\n'
    )


@pytest.mark.parametrize("kind", [MutationType.TITLE, MutationType.CONTENT])
def test_title_and_content_are_the_content_scope(kind: MutationType) -> None:
    assert write_ownership.MUTATION_SCOPES[kind] == "content"
    assert write_ownership.refusal_for(AEO_OWNS_CONTENT, kind) == "OWNED_BY:aeo:content"


def test_refusal_reads_the_contract_as_written() -> None:
    title = MutationType.TITLE
    assert write_ownership.refusal_for(_with({"aeo": ["entity"]}), title) is None  # unowned
    assert write_ownership.refusal_for(_with({"hermes": ["content"]}), title) is None
    assert write_ownership.refusal_for(_with({"ace": ["content"]}), title) == (
        "OWNED_BY:ace:content"
    )
    two = _with({"aeo": ["content"], "ace": ["content"]})
    assert write_ownership.refusal_for(two, title) == (
        "OWNERSHIP_UNKNOWN:SCOPE_content_HAS_2_OWNERS"
    )


def _fetch(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[str]:
    urls: list[str] = []

    async def fetch(client: Any, url: str, token: Any, **kwargs: Any) -> tuple[int, bytes | None]:
        urls.append(url)
        if isinstance(result, BaseException):
            raise result
        return result  # type: ignore[no-any-return]

    monkeypatch.setattr(repo_files, "fetch_bounded", fetch)
    return urls


async def test_the_contract_is_read_fresh_from_the_aeo_engine_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls = _fetch(monkeypatch, (200, OWNERSHIP_YAML.encode()))
    owners = await REAL_LOAD(Settings(aeo_engine_repo="example/aeo-optimization"))
    assert owners == AEO_OWNS_CONTENT
    assert urls == [
        "https://raw.githubusercontent.com/example/aeo-optimization/main/contracts/ownership.yaml"
    ]


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ((404, None), "HTTP_404"),
        ((500, None), "HTTP_500"),
        ((200, OWNERSHIP_YAML.replace("version: 3", "version: 4").encode()), "UNREADABLE"),
        ((200, b"version: 3\nengines: [broken\n"), "UNREADABLE"),
        (httpx.ConnectError("no route"), "READ_FAILED_ConnectError"),
        (ExportTooLarge("too big"), "READ_FAILED_ExportTooLarge"),
    ],
)
async def test_an_unreadable_contract_refuses_every_production_write(
    monkeypatch: pytest.MonkeyPatch, result: Any, reason: str
) -> None:
    _fetch(monkeypatch, result)
    monkeypatch.setattr(write_ownership, "load_contract", REAL_LOAD)
    refusal = await write_ownership.write_refusal(Settings(), MutationType.TITLE)
    assert refusal is not None and refusal.startswith(f"OWNERSHIP_UNKNOWN:{reason}")


async def test_enforcement_off_skips_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = _fetch(monkeypatch, (404, None))
    monkeypatch.setattr(write_ownership, "load_contract", REAL_LOAD)
    assert (
        await write_ownership.write_refusal(Settings(ownership_enforced=False), MutationType.TITLE)
        is None
    )
    assert urls == []


async def test_candidate_guard_skips_owned_production_writes_early(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def load(settings: object) -> Ownership:
        return AEO_OWNS_CONTENT

    monkeypatch.setattr(write_ownership, "load_contract", load)
    production = await mutation_candidate_eligible(MUTATION, 7, "PRODUCTION_APPROVED")
    assert production == {"eligible": False, "reason": "OWNED_BY:aeo:content"}
    # Staging and histories recorded before the mode was passed keep the earlier checks only.
    assert (await mutation_candidate_eligible(MUTATION, 7, "STAGING"))["eligible"] is True
    assert (await mutation_candidate_eligible(MUTATION, 7))["eligible"] is True
    monkeypatch.setenv("OWNERSHIP_ENFORCED", "false")
    get_settings.cache_clear()
    assert (await mutation_candidate_eligible(MUTATION, 7, "PRODUCTION_APPROVED"))["eligible"]


async def test_candidate_guard_fails_closed_without_the_contract(
    database: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def load(settings: object) -> Ownership:
        raise write_ownership.OwnershipUnknown("HTTP_503")

    monkeypatch.setattr(write_ownership, "load_contract", load)
    guard = await mutation_candidate_eligible(MUTATION, 7, "PRODUCTION_APPROVED")
    assert guard == {"eligible": False, "reason": "OWNERSHIP_UNKNOWN:HTTP_503"}
