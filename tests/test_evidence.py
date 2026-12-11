from datetime import date

import httpx
import pytest

from alexios_hermes_control_plane.activities.evidence import (
    _delta,
    _evidence_id,
    _payload_hash,
    _totals,
)


def test_payload_hash_is_stable_for_key_order() -> None:
    assert _payload_hash({"b": 2, "a": 1}) == _payload_hash({"a": 1, "b": 2})


def test_evidence_id_is_deterministic() -> None:
    start = date(2026, 8, 1)
    end = date(2026, 8, 28)
    first = _evidence_id("gearuptofit", "top_pages", start, end, "abc")
    second = _evidence_id("gearuptofit", "top_pages", start, end, "abc")
    assert first == second
    assert first.startswith("gsc_")


def test_totals_uses_impression_weighted_position() -> None:
    result = _totals(
        [
            {"clicks": 10.0, "impressions": 100.0, "position": 2.0},
            {"clicks": 5.0, "impressions": 50.0, "position": 8.0},
        ]
    )
    assert result["clicks"] == 15.0
    assert result["impressions"] == 150.0
    assert result["ctr"] == 0.1
    assert result["position"] == 4.0


def test_delta_handles_zero_baseline() -> None:
    assert _delta(10.0, 0.0) is None
    assert _delta(120.0, 100.0) == 0.2


def test_totals_without_impressions_are_undefined_not_zero() -> None:
    result = _totals([])
    assert result == {"clicks": 0.0, "impressions": 0.0, "ctr": None, "position": None}
    assert _delta(None, 0.5) is None and _delta(0.5, None) is None


def test_windows_end_on_final_data_and_are_equal_length() -> None:
    from alexios_hermes_control_plane.activities.evidence import gsc_windows

    w = gsc_windows(date(2026, 12, 11), 28, 3)
    assert w["current_end"] == date(2026, 12, 8)
    assert (w["current_end"] - w["current_start"]).days == 27
    assert (w["previous_end"] - w["previous_start"]).days == 27
    assert (w["current_start"] - w["previous_end"]).days == 1


class FakeGsc:
    """Search Analytics double: 60 page rows, a property aggregate row, an empty previous."""

    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        import json

        import httpx

        body = json.loads(request.content)
        self.requests.append(body)
        dims = body.get("dimensions")
        if not dims:
            if body["startDate"] < "2026-11-01":
                return httpx.Response(200, json={})  # previous window: no data at all
            return httpx.Response(
                200,
                json={
                    "rows": [{"clicks": 900, "impressions": 40000, "ctr": 0.0225, "position": 14.2}]
                },
            )
        total = 60
        start, size = int(body.get("startRow", 0)), int(body["rowLimit"])
        rows = [
            {
                "keys": [f"https://gearuptofit.com/p{i}/" if dims == ["page"] else f"q{i}"],
                "clicks": max(0, 50 - i),
                "impressions": 100 + (i * 37) % 900,
                "ctr": 0.01,
                "position": 9.0,
            }
            for i in range(start, min(total, start + size))
        ]
        return httpx.Response(200, json={"rows": rows})


async def test_site_evidence_uses_property_totals_pagination_and_coverage(
    monkeypatch: "pytest.MonkeyPatch",
) -> None:
    import httpx

    from alexios_hermes_control_plane.activities import evidence
    from alexios_hermes_control_plane.config import Settings

    monkeypatch.setattr(
        evidence,
        "get_settings",
        lambda: Settings(_env_file=None, gsc_max_rows=50, gsc_row_limit=25),
    )
    monkeypatch.setattr(evidence, "_GSC_PAGE_SIZE", 20)
    fake = FakeGsc()
    windows = evidence.gsc_windows(date(2026, 12, 11), 28, 3)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as client:
        records, error = await evidence._site_evidence(
            client,
            "token",
            {"site": "gearuptofit.com", "gsc_property": "sc-domain:x"},
            windows,
            "2026-12-11T00:00:00Z",
        )
    assert error is None
    summary, pages, queries = records
    assert summary["payload"]["current"]["clicks"] == 900  # property aggregate, not row sums
    assert summary["payload"]["previous"] == {
        "clicks": 0.0,
        "impressions": 0.0,
        "ctr": None,
        "position": None,
        "rows": 0,
    }
    assert summary["payload"]["delta"]["clicks_pct"] is None  # no baseline: undefined
    assert summary["payload"]["window"]["current"][1] == "2026-12-08"
    coverage = pages["payload"]["coverage"]
    assert coverage["fetched_rows"] == 50 and coverage["complete"] is False
    assert [
        r["startRow"] for r in fake.requests if r.get("dimensions") == ["page"] and "startRow" in r
    ] == [20, 40]
    page_urls = {row["page"] for row in pages["payload"]["rows"]}
    top_impression = max(
        (
            row
            for row in evidence._normalize_rows(
                [
                    {
                        "keys": [f"https://gearuptofit.com/p{i}/"],
                        "clicks": max(0, 50 - i),
                        "impressions": 100 + (i * 37) % 900,
                    }
                    for i in range(50)
                ],
                "page",
            )
        ),
        key=lambda r: r["impressions"],
    )["page"]
    assert top_impression in page_urls  # a high-impression, low-click page is kept
    assert all(r["dataState"] == "final" for r in fake.requests)
    assert queries["kind"] == "top_queries"
