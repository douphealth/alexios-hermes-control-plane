import json
from datetime import date, timedelta

import httpx
import pytest

from alexios_hermes_control_plane.activities import ace_exports
from alexios_hermes_control_plane.config import get_settings
from alexios_hermes_control_plane.services.materiality import material_changes, signature

TODAY = date(2026, 12, 10)


def _daily(days: int, end: date, **values: int) -> str:
    lines = ["date," + ",".join(values)]
    for offset in range(days):
        day = end - timedelta(days=offset)
        lines.append(day.isoformat() + "," + ",".join(str(v) for v in values.values()))
    return "\n".join(lines) + "\n"


def _site_files(organic: int = 10, crawl_5xx: int = 1) -> dict[str, bytes | None]:
    end = date(2026, 12, 8)
    return {
        "ga4/meta.json": json.dumps(
            {
                "property": "1",
                "start": "2026-11-11",
                "end": "2026-12-08",
                "pulled": "2026-12-10",
                "sessions": 900,
                "organic_sessions": 280,
                "amazon_clicks": 12,
                "service_account": "never-copied@example.invalid",
            }
        ).encode(),
        "ga4/daily.csv": _daily(
            56, end, sessions=30, engaged_sessions=9, organic_sessions=organic
        ).encode(),
        "ga4/page_weekly.csv": (
            b"page,week_start,amazon_clicks,sessions\n"
            b"/old/,2026-10-26,5,500\n"
            b"/a/,2026-11-09,0,10\n/a/,2026-11-16,0,10\n/a/,2026-11-23,0,10\n/a/,2026-11-30,0,10\n"
            b"/b/,2026-11-30,7,15\n"
        ),
        "bing/meta.json": json.dumps(
            {"site_url": "https://x.test/", "pulled": "2026-12-01"}
        ).encode(),
        "bing/daily.csv": _daily(56, end, clicks=2, impressions=50).encode(),
        "bing/crawl.csv": (
            "date,crawled_pages,in_index,code_2xx,code_301,code_302,code_4xx,code_5xx,"
            "crawl_errors,blocked_by_robots,in_links\n"
            f"2026-11-01,100,900,90,1,0,3,0,3,1,10\n2026-12-09,100,600,90,1,0,4,{crawl_5xx},4,1,10\n"
        ).encode(),
        "bing/crawl_issues.csv": (
            b"url,http_code,issues,in_links\n"
            b"http://x.test/,301,redirect_301,2\n"
            b"https://x.test/gone/,404,not_found,3\n"
            b"https://x.test/err/,500,server_error,0\n"
        ),
    }


def test_site_evidence_reads_each_export_without_guessing() -> None:
    records = ace_exports.site_evidence(
        "x.test", _site_files(), "o/r", TODAY, "2026-12-10T00:00:00+00:00"
    )
    by_kind = {r["kind"]: r for r in records}
    assert set(by_kind) == {"ga4_traffic", "bing_performance", "bing_crawl"}
    ga4 = by_kind["ga4_traffic"]["payload"]
    assert ga4["stale"] is False and ga4["export_age_days"] == 0
    assert ga4["organic_daily"]["comparable"] is True
    assert ga4["organic_daily"]["current"]["organic_sessions"] == 280.0
    # Only the last 4 exported weeks count; the October page is out of the window.
    assert [p["page"] for p in ga4["landing_pages"]] == ["/a/", "/b/"]
    assert ga4["amazon_clicks_on_tracked_pages"] == 7
    assert "service_account" not in json.dumps(by_kind["ga4_traffic"])
    bing = by_kind["bing_performance"]["payload"]
    assert bing["stale"] is True and bing["export_age_days"] == 9
    crawl = by_kind["bing_crawl"]["payload"]
    assert crawl["latest"]["in_index"] == 600 and crawl["baseline"]["in_index"] == 900
    assert crawl["recent_7d_mean"]["code_5xx"] == 1.0  # only 2026-12-09 is within 7 days
    assert [e["url"] for e in crawl["top_error_urls"]] == [
        "https://x.test/gone/",
        "https://x.test/err/",
    ]
    assert crawl["issue_counts_by_status"] == {"301": 1, "404": 1, "500": 1}
    assert all(r["evidence_id"].startswith("ace_") for r in records)


def test_missing_days_are_counted_not_assumed_zero() -> None:
    sparse = "date,clicks,impressions\n2026-12-08,5,10\n2026-11-01,9,10\n"
    totals = ace_exports.window_totals(list(ace_exports._rows(sparse.encode())), ("clicks",))
    assert totals["current"]["days_present"] == 1
    assert totals["comparable"] is False


def test_a_site_without_exports_produces_no_evidence() -> None:
    assert ace_exports.site_evidence("none.test", {}, "o/r", TODAY, "now") == []


def test_exports_are_material_only_through_new_detections() -> None:
    def sig(files: dict[str, bytes | None]) -> dict:
        ev = ace_exports.site_evidence("x.test", files, "o/r", TODAY, "now")
        return signature(
            objective="o", mode="m", context={"evidence": ev}, prompt_version="p", routing={}
        )

    base = sig(_site_files())
    # Counters drift (organic sessions +100%) without a new finding: no fresh analysis.
    assert material_changes(base, sig(_site_files(organic=20))) == []
    # Bing server errors cross the detector threshold: a new finding is material.
    spiking = sig(_site_files(crawl_5xx=9))
    reasons = material_changes(base, spiking)
    assert any("new detections" in r and "BING_5XX" in r for r in reasons)
    # The finding clearing again needs no model work.
    assert material_changes(spiking, base) == []


@pytest.fixture
def mocked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    files = {
        f"{src}/x.test/{name.split('/', 1)[1]}": body
        for name, body in _site_files().items()
        for src in [name.split("/", 1)[0]]
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/main/data/", 1)[1]
        seen.append(path)
        if path.startswith("ga4/big.test/"):
            return httpx.Response(200, content=b"x" * (ace_exports.MAX_BYTES + 1))
        body = files.get(path)
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(ace_exports, "shared_client", lambda *a, **k: client)
    monkeypatch.setattr(ace_exports, "_cache", {})
    get_settings.cache_clear()
    return seen


async def test_activity_reports_missing_and_oversized_exports(mocked: list[str]) -> None:
    result = await ace_exports.collect_ace_export_evidence(
        [{"site": "x.test"}, {"site": "www.none.test"}, {"site": "big.test"}]
    )
    kinds = sorted(e["kind"] for e in result["evidence"])
    assert kinds == ["bing_crawl", "bing_performance", "ga4_traffic"]
    assert "none.test (ga4)" in result["note"] and "none.test (bing)" in result["note"]
    assert any("big.test" in e and "ExportTooLarge" in e for e in result["errors"])
    assert all(p.split("/")[1] in {"x.test", "none.test", "big.test"} for p in mocked)


async def test_disabled_reads_nothing(mocked: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACE_EXPORTS_ENABLED", "false")
    get_settings.cache_clear()
    result = await ace_exports.collect_ace_export_evidence([{"site": "x.test"}])
    assert result["evidence"] == [] and mocked == []
    get_settings.cache_clear()
