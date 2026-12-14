from datetime import date

from alexios_hermes_control_plane.activities.aeo_exports import crawler_payload, referral_payload
from alexios_hermes_control_plane.services import pathways

TODAY = date(2026, 12, 14)


def _meta() -> dict:
    return {
        "ga4": {
            "source": "api",
            "properties": ["1"],
            "start": "2026-11-09",
            "end": "2026-12-13",
        },
        "ga4_stream": {"properties": ["1"]},
        "ga4_properties": {
            "1": {"status": "ok", "history": {"start": "2026-10-03", "end": "2026-12-13"}}
        },
    }


def test_referrals_use_selected_stream_and_settled_window() -> None:
    csv = (
        b"date,source,landing,sessions,channel,property\n"
        b"2026-12-10,chatgpt.com,/a/,3,AI Assistant,1\n"
        b"2026-12-10,perplexity,/b/,2,Unassigned,1\n"
        b"2026-12-10,claude.ai,(not set),1,AI Assistant,1\n"
        b"2026-12-10,chatgpt.com,/a/,99,AI Assistant,2\n"
        b"2026-12-13,chatgpt.com,/a/,99,AI Assistant,1\n"
    )
    payload = referral_payload("x.test", _meta(), csv, TODAY)
    assert payload is not None
    assert payload["sessions_observed"] == 6
    assert payload["unknown_landing_sessions"] == 1
    assert payload["coverage_complete"] is True
    assert payload["rows"][0]["url"] == "https://x.test/a/"
    assert referral_payload("x.test", _meta(), None, TODAY) is None


def test_training_policy_is_not_an_indexation_fault() -> None:
    snapshot = {
        "site": "x.test",
        "updated": TODAY.isoformat(),
        "robots_status": 200,
        "sitemap_complete": True,
        "sitemap_urls": ["x.test", "x.test/a"],
        "robots_blocked": {
            "GPTBot": {"urls": 2, "example": "/"},
            "Google-Extended": {"urls": 2, "example": "/"},
        },
    }
    payload = crawler_payload("x.test", snapshot, {}, TODAY)
    assert payload is not None
    assert payload["search_blocks"] == {}
    assert set(payload["policy_blocks"]) == {"GPTBot", "Google-Extended"}

    def detect(data: dict) -> tuple:
        return pathways.detect(
            [
                {
                    "evidence_id": "ev",
                    "site_id": "x.test",
                    "kind": "ai_crawler_access",
                    "payload": data,
                }
            ]
        )

    assert detect(payload)[0] == []
    snapshot["robots_blocked"]["OAI-SearchBot"] = {"urls": 1, "example": "/a"}
    blocked = crawler_payload("x.test", snapshot, {}, TODAY)
    assert blocked is not None
    found, covered = detect(blocked)
    assert found[0]["code"] == "AI_CRAWLER_BLOCKED"
    assert ("x.test", "AI_CRAWLER_BLOCKED") in covered
    snapshot["sitemap_complete"] = False
    partial = crawler_payload("x.test", snapshot, {}, TODAY)
    assert partial is not None
    assert detect(partial) == ([], set())
