"""Cross-engine claims, checked against the engines' published contracts (shapes copied from the
real files: aeo-optimization data/coord/<domain>.json, ACE data/evidence/leases/ace.json and an
ACE lock record from the ace-locks branch)."""

from datetime import UTC, date, datetime
from typing import Any

import pytest

from alexios_hermes_control_plane.config import Settings
from alexios_hermes_control_plane.services import coordination

TODAY = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
URL = "https://gearuptofit.com/best-running-shoes/"


def aeo_doc(**extra: Any) -> dict[str, Any]:
    return {
        "schema": "portfolio-coord/1",
        "repo": "douphealth/aeo-optimization",
        "domain": "gearuptofit.com",
        "updated": "2026-12-13",
        "keep_days": 30,
        "claims": [
            {
                "kind": "bing",
                "url": "https://gearuptofit.com/",
                "day": "2026-12-10",
                "detail": "Bing URL Submission API",
            },
        ],
        **extra,
    }


def test_ace_lock_key_matches_a_live_record_name() -> None:
    # locks/efficientgptprompts.com/11df93a0a760cf079a50.json on the ace-locks branch
    assert (
        coordination.ace_lock_key(
            "https://efficientgptprompts.com/persuasive-writing-topics-for-teenagers/"
        )
        == "efficientgptprompts.com/11df93a0a760cf079a50.json"
    )
    assert coordination.ace_norm_url("https://www.Example.com/a/") == "example.com/a"


def test_ace_lease_without_scope_covers_every_scope() -> None:
    state = coordination.parse_ace(
        {
            "engine": "ace",
            "updated": "2026-12-10",
            "leases": [{"url": URL, "until": "2026-12-20", "reason": "box refresh"}],
        },
        TODAY,
    )
    assert state.claims[0].scopes == coordination.ALL_SCOPES
    assert coordination.decide(URL, "TITLE", [state]).blocked


def test_aeo_edit_lease_blocks_until_it_expires() -> None:
    live = {
        "kind": "edit",
        "url": URL,
        "engine": "douphealth/aeo-optimization",
        "expires": "2026-12-13T15:00:00+00:00",
    }
    expired = {**live, "expires": "2026-12-13T09:00:00+00:00"}
    submit = {**live, "kind": "bing"}
    claims = coordination.parse_aeo_leases([live, expired, submit], NOW)
    assert len(claims) == 1 and claims[0].reason.endswith("edit lease")
    state = coordination.parse_aeo(aeo_doc(leases=[live]), "gearuptofit.com", TODAY, 2, 3)
    # parse_aeo evaluates leases at the start of the day: a lease expiring later today still counts
    assert coordination.decide(URL, "CONTENT", [state]).blocked


def test_aeo_claim_with_only_a_post_id_matches_by_post_id() -> None:
    doc = aeo_doc(claims=[{"kind": "edit", "post_id": "7", "day": "2026-12-12", "detail": "faq"}])
    state = coordination.parse_aeo(doc, "gearuptofit.com", TODAY, 2, 3)
    assert coordination.decide(URL, "CONTENT", [state], post_id=7).blocked
    assert not coordination.decide(URL, "CONTENT", [state], post_id=8).blocked


def test_stale_or_foreign_aeo_file_is_unknown_and_blocks() -> None:
    stale = coordination.parse_aeo(aeo_doc(updated="2026-12-01"), "gearuptofit.com", TODAY, 2, 3)
    foreign = coordination.parse_aeo(aeo_doc(), "frenchyfab.com", TODAY, 2, 3)
    for state in (stale, foreign):
        assert not state.ok
        assert coordination.decide(URL, "TITLE", [state]).reason.startswith("COORDINATION_UNKNOWN")


def test_ace_lock_record_holders_by_scope_and_expiry() -> None:
    empty = coordination.parse_ace_lock({"fence": 1, "holders": [], "url": URL}, URL, NOW)
    assert empty.ok and empty.claims == []
    record = {
        "url": URL,
        "fence": 42,
        "holders": [
            {"engine": "ace", "scopes": ["index"], "token": 41, "expires": "2026-12-13T12:20:00Z"},
            {
                "engine": "ace",
                "scopes": ["content", "links"],
                "token": 42,
                "expires": "2026-12-13T11:00:00Z",
            },  # expired: a crashed holder
        ],
    }
    state = coordination.parse_ace_lock(record, URL, NOW)
    assert [c.scopes for c in state.claims] == [frozenset({"index"})]
    assert not coordination.decide(URL, "TITLE", [state]).blocked
    record["holders"][1]["expires"] = "2026-12-13T12:30:00Z"
    assert coordination.decide(
        URL, "CONTENT", [coordination.parse_ace_lock(record, URL, NOW)]
    ).blocked
    assert not coordination.parse_ace_lock({"url": URL}, URL, NOW).ok


async def test_check_reads_fresh_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    answers: dict[str, tuple[int, Any]] = {
        "data/coord/": (200, aeo_doc()),
        "leases/ace.json": (200, {"engine": "ace", "updated": "2026-12-12", "leases": []}),
        "contents/locks/": (404, None),
    }

    async def fetch(url: str, token: str | None) -> tuple[int, Any]:
        calls.append(url)
        return next(v for k, v in answers.items() if k in url)

    monkeypatch.setattr(coordination, "_fetch_json", fetch)
    monkeypatch.setattr(coordination, "_today", lambda: TODAY)
    settings = Settings(coordination_enabled=True)
    decision = await coordination.check(settings, URL, "TITLE", post_id=7)
    assert not decision.blocked and decision.reason == "NO_OVERLAPPING_CLAIM"
    await coordination.check(settings, URL, "TITLE", post_id=7)
    assert len(calls) == 6  # fresh both times: no cached claim set decides a write
    assert "ref=ace-locks" in calls[2]
    answers["contents/locks/"] = (500, None)
    blocked = await coordination.check(settings, URL, "TITLE")
    assert blocked.blocked and "ace-locks" in blocked.reason
