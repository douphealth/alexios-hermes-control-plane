"""AEO Engine evidence (activities/engine_evidence.py) on SYNTHETIC fixtures."""

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from engine_fixtures import OWNERSHIP_YAML, SITE, actions, files, geo, impact, recovery

from alexios_hermes_control_plane.activities import engine_evidence
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services import integration_probes, ownership, repo_files
from alexios_hermes_control_plane.services.materiality import material_changes, signature

TODAY = date(2026, 12, 14)


def _build(**overrides: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    evidence, notes = engine_evidence.build_evidence(
        [SITE], files(**overrides), "example/aeo", TODAY, "now", 3
    )
    return {str(e["kind"]): e for e in evidence}, notes


def test_every_verified_kind_with_provenance_and_missing_never_zero() -> None:
    items, notes = _build()
    assert sorted(items) == [
        "ai_visibility",
        "engine_actions",
        "engine_impact",
        "engine_ownership",
        "engine_recovery",
        "engine_revenue",
    ]
    assert notes == []
    vis = items["ai_visibility"]
    assert vis["evidence_id"].startswith("aeo_") and vis["source"] == "aeo_engine"
    assert vis["source_property"] == f"example/aeo:data/geo/{SITE}.json"
    payload = vis["payload"]
    assert payload["path"] == f"data/geo/{SITE}.json" and payload["updated"] == "2026-12-14"
    assert payload["schema"].startswith("geo v1") and payload["stale"] is False
    assert payload["comparable"] is True and payload["sessions"] == 40
    assert vis["period_start"] == "2026-11-16" and vis["period_end"] == "2026-12-13"
    revenue = items["engine_revenue"]["payload"]
    assert revenue["revenue_per_organic_visit"] is None  # not tracked: missing, never 0
    assert revenue["organic"] == {"sessions": 100, "revenue": None, "ad_impressions": None}
    assert revenue["tracking_gaps"] == ["no_revenue_tracking"]
    owners = items["engine_ownership"]
    assert owners["site_id"] is None and owners["payload"]["version"] == 3
    assert owners["payload"]["writes"]["faq_schema"] == "answerability"
    assert owners["payload"]["conflicts"] == ["affiliate_rel"]
    work = {k["kind"]: k for k in items["engine_impact"]["payload"]["kinds"]}
    assert work["internal_links"]["verdict"] == "helps"
    assert work["internal_links"]["scope"] == "internal_links"
    assert work["internal_links"]["prior_verdict"] == "not enough data"
    assert work["internal_links"]["effect_pct"] == 12.0
    assert work["prune_noindex"]["n"] is None  # no metric block: unknown, not 0
    assert items["engine_impact"]["payload"]["comparable"] is True
    assert "changes" not in json.dumps(items["engine_impact"]["payload"])  # compact


def test_actions_follow_the_engines_own_order_and_carry_scope() -> None:
    items, _ = _build()
    payload = items["engine_actions"]["payload"]
    assert payload["updated"] == "2026-12-14" and payload["path"] == "data/actions.json"
    # done, grouped and info rows never reach the top list; another site's row is not counted
    assert [row["id"] for row in payload["top"]] == [1, 2, 3]
    assert payload["open"] == 5 and payload["awaiting_owner"] == 2
    scopes = {row["id"]: row["scope"] for row in payload["top"]}
    assert scopes == {1: "content", 2: "internal_links", 3: "seo_titles_descriptions"}


def test_action_scope_falls_back_on_the_queues_own_evidence() -> None:
    owners = ownership.parse_ownership(OWNERSHIP_YAML)
    rows = [
        {"source": "links", "handler": "fix:internal_links"},
        {"source": "links", "handler": ""},  # the owner's copy of the same plan
        {"source": "entity audit", "handler": "prepare.entity_facts"},
        {"source": "gsc:rising_query", "handler": ""},
    ]
    by_source = engine_evidence.source_scopes(rows, owners)
    assert by_source == {"links": "internal_links"}
    scopes = [engine_evidence.action_scope(r, owners, by_source) for r in rows]
    assert scopes == [
        ("internal_links", "handler"),
        ("internal_links", "source's fix handler"),
        ("entity", "source words"),
        (None, None),  # nothing maps: no guess
    ]
    assert engine_evidence.action_scope(rows[0], None) == (None, None)


def test_engine_order_mirrors_priority_sort_key() -> None:
    rows = [
        {"id": 1, "priority": "P2", "unit": "clicks/28d", "value": 10, "confidence": "high"},
        {"id": 2, "priority": "P2", "unit": "pages", "value": 999, "confidence": "high"},
        {"id": 3, "priority": "P2", "unit": "clicks/28d", "value": None},
        {"id": 4, "priority": "P3", "source": "triage:server_error"},  # critical first
        {"id": 5, "priority": "P1", "unit": "clicks/28d", "value": 1, "confidence": "low"},
        {"id": 6, "impact": 50},  # not yet prioritised: last
        {"id": 7, "priority": "P2", "unit": "clicks/28d", "value": 20, "confidence": "low"},
    ]
    ordered = [r["id"] for r in sorted(rows, key=engine_evidence.engine_order)]
    assert ordered == [4, 5, 1, 7, 3, 2, 6]


def test_one_bad_file_degrades_only_its_kind() -> None:
    items, notes = _build(**{f"data/geo/{SITE}.json": b"<html>not json</html>"})
    assert "ai_visibility" not in items and len(items) == 5
    assert notes == [f"{SITE} ai_visibility unusable: geo file is not a JSON object"]
    items, notes = _build(**{"data/actions.json": {"not": "a list"}})
    assert "engine_actions" not in items and "data/actions.json unusable" in notes[0]


def test_unknown_ownership_version_is_refused() -> None:
    items, notes = _build(
        **{"contracts/ownership.yaml": OWNERSHIP_YAML.replace("version: 3", "version: 4").encode()}
    )
    assert "engine_ownership" not in items
    assert "refused: unknown ownership version '4'" in notes[0]
    assert {row["scope"] for row in items["engine_actions"]["payload"]["top"]} == {None}


def test_ownership_parser_refuses_a_changed_shape() -> None:
    parsed = ownership.parse_ownership(OWNERSHIP_YAML)
    assert parsed.scope_of("meta_trim") == "seo_titles_descriptions"
    assert parsed.owner_of("answerability") == "aeo" and parsed.scope_of("unknown") is None
    assert parsed.repo_of("index-engine") == "example/index-engine"
    for broken in (
        OWNERSHIP_YAML.replace("  faq_schema: answerability", "  faq_schema: {nested: map}"),
        OWNERSHIP_YAML.replace("    owns: [url_inspection", "    owns: url_inspection, ["),
        OWNERSHIP_YAML.replace("version: 3", "version: three"),
        OWNERSHIP_YAML.replace("  faq_schema", "\tfaq_schema"),
    ):
        with pytest.raises(ownership.OwnershipError):
            ownership.parse_ownership(broken)


def test_stale_flags_follow_each_files_cadence() -> None:
    old = "2026-12-09"  # five days: stale for daily files, not for the weekly impact run
    items, _ = _build(
        **{
            f"data/geo/{SITE}.json": geo(updated=old),
            f"data/impact/{SITE}.json": impact(updated=old),
            f"data/recovery/{SITE}.json": recovery(updated="no date"),
        }
    )
    assert items["ai_visibility"]["payload"]["stale"] is True
    assert items["ai_visibility"]["payload"]["age_days"] == 5
    assert items["engine_impact"]["payload"]["stale"] is False
    assert items["engine_recovery"]["payload"]["stale"] is True  # no date: stale
    assert items["engine_recovery"]["payload"]["age_days"] is None


def test_too_few_sessions_is_not_comparable() -> None:
    items, _ = _build(**{f"data/geo/{SITE}.json": geo(status="too_few", sessions=3)})
    assert items["ai_visibility"]["payload"]["comparable"] is False


def test_materiality_follows_new_detections_and_flags() -> None:
    def sig(**overrides: Any) -> dict[str, Any]:
        evidence, _ = engine_evidence.build_evidence(
            [SITE], files(**overrides), "example/aeo", TODAY, "now", 3
        )
        return signature(
            objective="o", mode="m", context={"evidence": evidence}, prompt_version="p", routing={}
        )

    base = sig()
    # Counters drift without a new finding: immaterial.
    assert material_changes(base, sig(**{f"data/geo/{SITE}.json": geo(sessions=41)})) == []
    more = actions()
    more[0]["value"] = 125.0
    assert material_changes(base, sig(**{"data/actions.json": more})) == []
    # A new finding is material; the file going stale is a state change.
    extra = geo()
    extra["ai_visibility"]["pages"].append(
        {"url": "https://x.test/new-block/", "sessions": 3, "crawlers_ok": False}
    )
    reasons = material_changes(base, sig(**{f"data/geo/{SITE}.json": extra}))
    assert any("new detections" in r and "AI_CRAWLER_BLOCKED" in r for r in reasons)
    stale = material_changes(base, sig(**{f"data/geo/{SITE}.json": geo(updated="2026-12-01")}))
    assert any("state changed" in r for r in stale)


def test_raw_urls_cannot_leave_the_repository() -> None:
    assert repo_files.raw_url("o/r", "data/geo/x.test.json") == (
        "https://raw.githubusercontent.com/o/r/main/data/geo/x.test.json"
    )
    for repo, path in (
        ("o/r", "data/geo/../../secrets.json"),
        ("o/r", "data//x.json"),
        ("o/r", "data/geo/a?b.json"),
        ("o", "data/x.json"),
        ("o/r/extra", "data/x.json"),
        ("o/..", "data/x.json"),
        ("evil.example/r", "data/x.json"),
    ):
        with pytest.raises(ValueError):
            repo_files.raw_url(repo, path)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"files": files(), "seen": [], "auth": []}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "raw.githubusercontent.com"
        path = request.url.path.split("/main/", 1)[1]
        state["seen"].append(path)
        state["auth"].append(request.headers.get("authorization"))
        if path.startswith("data/") and "big.test" in path:
            return httpx.Response(200, content=b"x" * (engine_evidence.MAX_BYTES + 1))
        body = state["files"].get(path)
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(engine_evidence, "shared_client", lambda *a, **k: client)
    monkeypatch.setattr(engine_evidence, "_cache", {})
    monkeypatch.setenv("AEO_ENGINE_REPO", "example/aeo")
    monkeypatch.setenv("COORDINATION_TOKEN", "read-only-secret")
    get_settings.cache_clear()
    yield state
    get_settings.cache_clear()


async def test_activity_is_fail_soft_per_file(served: dict[str, Any]) -> None:
    served["files"].pop(f"data/recovery/{SITE}.json")
    result = await engine_evidence.collect_engine_evidence(
        [{"site": SITE}, {"site": "https://www.big.test/"}]
    )
    kinds = sorted(e["kind"] for e in result["evidence"])
    assert kinds == [
        "ai_visibility",
        "engine_actions",
        "engine_impact",
        "engine_ownership",
        "engine_revenue",
    ]
    assert f"data/recovery/{SITE}.json" in result["note"]  # not published, not an error
    assert any("big.test" in e and "ExportTooLarge" in e for e in result["errors"])
    assert "AI-answer intelligence not read" in result["note"]
    assert not any("answer-intel" in p for p in served["seen"])  # unverified: never read
    assert set(served["auth"]) == {"Bearer read-only-secret"}
    assert "read-only-secret" not in json.dumps(result)


async def test_disabled_reads_nothing(
    served: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENGINE_EVIDENCE_ENABLED", "false")
    get_settings.cache_clear()
    result = await engine_evidence.collect_engine_evidence([{"site": SITE}])
    assert result["evidence"] == [] and served["seen"] == []


async def test_probe_needs_a_real_fresh_read(
    served: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PORTFOLIO_SITES_JSON", json.dumps([{"site": SITE, "name": "x"}]))
    get_settings.cache_clear()
    today = datetime.now(UTC).date().isoformat()  # the probe reads the real clock
    served["files"][f"data/geo/{SITE}.json"] = json.dumps(geo(updated=today)).encode()
    [fresh] = await integration_probes.probe_aeo_engine(get_settings())
    assert fresh["integration"] == "aeo_engine" and fresh["status"] == "VERIFIED"
    assert "1 fresh" in fresh["detail"] and "ownership v3" in fresh["detail"]
    reads = len(served["seen"])
    [again] = await integration_probes.probe_aeo_engine(get_settings())
    assert again["status"] == "VERIFIED" and len(served["seen"]) == 2 * reads  # never cached

    served["files"][f"data/geo/{SITE}.json"] = json.dumps(geo(updated="2026-01-01")).encode()
    [stale] = await integration_probes.probe_aeo_engine(get_settings())
    assert stale["status"] == "DEGRADED" and "stale: x.test" in stale["detail"]

    monkeypatch.setenv(
        "PORTFOLIO_SITES_JSON",
        json.dumps([{"site": SITE, "name": "x"}, {"site": "y.test", "name": "y"}]),
    )
    get_settings.cache_clear()
    served["files"]["data/geo/y.test.json"] = json.dumps(geo(updated=today)).encode()
    [mixed] = await integration_probes.probe_aeo_engine(get_settings())
    assert mixed["status"] == "DEGRADED" and "1 fresh, 1 stale" in mixed["detail"]

    served["files"]["contracts/ownership.yaml"] = b"version: 9\n"
    served["files"][f"data/geo/{SITE}.json"] = json.dumps(geo(updated=today)).encode()
    [refused] = await integration_probes.probe_aeo_engine(get_settings())
    assert refused["status"] == "DEGRADED" and "unknown ownership version" in refused["detail"]
    assert "read-only-secret" not in json.dumps([fresh, stale, mixed, refused])

    served["files"].clear()
    [down] = await integration_probes.probe_aeo_engine(get_settings())
    assert down["status"] == "FAILED"

    monkeypatch.setenv("ENGINE_EVIDENCE_ENABLED", "false")
    get_settings.cache_clear()
    [off] = await integration_probes.probe_aeo_engine(get_settings())
    assert off["status"] == "NOT_CONFIGURED"
