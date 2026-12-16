"""The cross-engine edit history (services/engine_logs.py) on SYNTHETIC fixtures."""

import json
from datetime import date
from typing import Any

import httpx
import pytest
from engine_fixtures import OWNERSHIP_YAML

from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import engine_logs
from alexios_hermes_control_plane.services.ownership import parse_ownership

SINCE = date(2026, 12, 1)
OWNERS = parse_ownership(OWNERSHIP_YAML)

# SYNTHETIC rows in ACE's data/edits.csv layout (ace/ledger.py FIELDS).
ACE_CSV = (
    "date,site,url,post_id,change,asins,run,detail\n"
    "2026-11-30,x.test,https://x.test/old/,10,box_added,B000000001,2026-11-30,fixed\n"
    "2026-12-02,x.test,https://x.test/a/,11,box_added,B000000002,2026-12-02,fixed\n"
    "2026-12-03,www.x.test,https://x.test/b/,12,affiliate_rel,,2026-12-03,fixed\n"
    "2026-12-03,y.test,https://y.test/c/,13,box_added,,2026-12-03,fixed\n"
    "2026-12-04,x.test,,,edited,,2026-12-04,no url or post\n"
    "not-a-date,x.test,https://x.test/d/,14,box_added,,r,bad date\n"
)

# SYNTHETIC records in the AEO Engine's data/fixes/<domain>.json shape (aeo/modules/fixer.py).
AEO_FIXES = [
    {"date": "2026-12-05", "url": "https://x.test/a/", "fix": "faq_schema", "result": "live",
     "post_id": 11, "at": "2026-12-05T03:00:00Z"},
    {"date": "2026-12-05", "url": "https://x.test/a/", "target": "https://x.test/b/",
     "fix": "internal_links", "result": "saved", "post_id": 11, "at": "2026-12-05T03:00:00Z"},
    {"date": "2026-12-05", "url": "https://x.test/a/", "target": "https://x.test/c/",
     "fix": "internal_links", "result": "saved", "post_id": 11, "at": "2026-12-05T03:00:00Z"},
    {"date": "2026-12-06", "url": "https://x.test/b/", "fix": "meta_trim", "result": "skipped",
     "detail": "already short"},
    {"date": "2026-12-06", "url": "https://x.test/e/", "fix": "brand_new_kind",
     "result": "unverified"},
    {"date": "2026-11-20", "url": "https://x.test/f/", "fix": "meta_trim", "result": "live"},
]  # fmt: skip


def _coord(domain: str, claims: list[dict[str, Any]]) -> dict[str, Any]:
    """SYNTHETIC portfolio-coord/1 file (engine/portfolio_coord.py build)."""
    return {
        "schema": "portfolio-coord/1",
        "repo": "example/index-engine",
        "domain": domain,
        "updated": "2026-12-14",
        "keep_days": 30,
        "claims": claims,
    }


def test_ace_rows_are_filtered_and_scoped() -> None:
    edits = engine_logs.parse_ace_edits(ACE_CSV.encode(), {"x.test"}, SINCE, OWNERS)
    assert [(e.url, e.kind, e.scope, e.on.isoformat()) for e in edits] == [
        ("https://x.test/a/", "box_added", None, "2026-12-02"),  # not in the writes map
        ("https://x.test/b/", "affiliate_rel", "affiliate_compliance", "2026-12-03"),
    ]
    assert all(e.engine == "ace" and e.site == "x.test" for e in edits)
    assert edits[0].ref == "ace:data/edits.csv:2026-12-02:2026-12-02:11:box_added"


def test_aeo_fix_records_count_only_writes() -> None:
    edits = engine_logs.parse_aeo_fixes(AEO_FIXES, "x.test", SINCE, OWNERS)
    assert edits is not None
    assert [(e.kind, e.scope) for e in edits] == [
        ("faq_schema", "answerability"),
        ("internal_links", "internal_links"),
        ("internal_links", "internal_links"),
        ("brand_new_kind", None),
    ]
    assert len({e.ref for e in edits}) == 4  # two links saved in one batch stay two edits
    assert engine_logs.parse_aeo_fixes({"not": "a list"}, "x.test", SINCE, OWNERS) is None


def test_coord_edit_claims_need_the_schema_and_the_domain() -> None:
    doc = _coord(
        "x.test",
        [
            {"kind": "edit", "url": "https://x.test/p/", "day": "2026-12-07", "detail": "links"},
            {"kind": "edit", "post_id": "9", "day": "2026-12-08", "detail": "internal_links"},
            {"kind": "inspect", "url": "https://x.test/q/", "day": "2026-12-08"},
            {"kind": "edit", "url": "https://x.test/r/", "day": "2026-11-01", "detail": "x"},
        ],
    )
    edits = engine_logs.parse_coord_edits(doc, "x.test", SINCE, OWNERS, "index-engine")
    assert edits is not None
    assert [(e.url, e.kind, e.scope) for e in edits] == [
        ("https://x.test/p/", "links", None),
        ("", "internal_links", "internal_links"),
    ]
    assert engine_logs.parse_coord_edits(doc, "y.test", SINCE, OWNERS, "index-engine") is None
    wrong = {**doc, "schema": "portfolio-coord/2"}
    assert engine_logs.parse_coord_edits(wrong, "x.test", SINCE, OWNERS, "index-engine") is None


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "files": {
            ("example/aeo", "contracts/ownership.yaml"): OWNERSHIP_YAML.encode(),
            ("example/ace", "data/edits.csv"): ACE_CSV.encode(),
            ("example/aeo", "data/fixes/x.test.json"): json.dumps(AEO_FIXES).encode(),
            ("example/aeo", "data/fixes/y.test.json"): b"{broken",
            ("example/index-engine", "data/coord/y.test.json"): json.dumps(
                _coord(
                    "y.test", [{"kind": "edit", "url": "https://y.test/z/", "day": "2026-12-09"}]
                )
            ).encode(),
        },
        "seen": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "raw.githubusercontent.com"
        owner, name, _, path = request.url.path.lstrip("/").split("/", 3)
        state["seen"].append((f"{owner}/{name}", path))
        body = state["files"].get((f"{owner}/{name}", path))
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(engine_logs, "shared_client", lambda *a, **k: client)
    monkeypatch.setattr(engine_logs, "_cache", {})
    monkeypatch.setenv("AEO_ENGINE_REPO", "example/aeo")
    monkeypatch.setenv("COORDINATION_ACE_REPO", "example/ace")
    get_settings.cache_clear()
    yield state
    get_settings.cache_clear()


async def test_one_history_across_engines_with_the_sources_read(served: dict[str, Any]) -> None:
    log = await engine_logs.load_edit_log(get_settings(), ["x.test", "https://www.y.test/"], SINCE)
    assert log.ownership_version == 3
    status = {(s.engine, s.path): s.status for s in log.sources}
    assert status == {
        ("aeo", "contracts/ownership.yaml"): "read",
        ("ace", "data/edits.csv"): "read",
        ("aeo", "data/fixes/x.test.json"): "read",
        ("aeo", "data/fixes/y.test.json"): "failed",  # unusable: only this source degrades
        ("index-engine", "data/coord/x.test.json"): "not_published",
        ("index-engine", "data/coord/y.test.json"): "read",
    }
    # The Index Engine's repository comes from the ownership matrix.
    assert ("example/index-engine", "data/coord/x.test.json") in served["seen"]
    assert [e.on for e in log.edits] == sorted((e.on for e in log.edits), reverse=True)
    assert {e.engine for e in log.edits} == {"ace", "aeo", "index-engine"}
    assert {e.site for e in log.edits} == {"x.test", "y.test"}
    assert log.describe()[0]["engine"] == "aeo"
    edits = await engine_logs.load_edits(get_settings(), ["x.test", "y.test"], SINCE)
    assert edits == log.edits


async def test_without_the_matrix_every_scope_is_unknown(served: dict[str, Any]) -> None:
    served["files"][("example/aeo", "contracts/ownership.yaml")] = b"version: 2\n"
    log = await engine_logs.load_edit_log(get_settings(), ["x.test"], SINCE)
    assert log.ownership_version is None
    assert (
        log.sources[0].status == "failed" and "unknown ownership version" in log.sources[0].detail
    )
    assert log.edits and {e.scope for e in log.edits} == {None}
    # Without the matrix the Index Engine is read from its default repository.
    assert (engine_logs.INDEX_ENGINE_REPO, "data/coord/x.test.json") in served["seen"]
