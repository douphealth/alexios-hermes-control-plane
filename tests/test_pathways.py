from typing import Any

import pytest

from alexios_hermes_control_plane.db import pool
from alexios_hermes_control_plane.services import opportunities, pathways


def _ev(kind: str, payload: dict[str, Any], site: str = "x.test") -> dict[str, Any]:
    return {"evidence_id": f"ev_{site}_{kind}", "site_id": site, "kind": kind, "payload": payload}


def _technical(**robots: Any) -> dict[str, Any]:
    return _ev(
        "technical_health",
        {
            "robots": {
                "url": "https://x.test/robots.txt",
                "status": 200,
                "homepage_allowed_for_googlebot": True,
                "sitemaps_declared": [],
                **robots,
            },
            "sitemaps": [{"url": "https://x.test/sitemap.xml", "status": 200}],
            "probes": [
                {"url": "https://x.test/", "status": 200, "issues": []},
                {"url": "https://x.test/gone/", "status": 404, "issues": ["STATUS_404"]},
                {"url": "https://x.test/hidden/", "status": 200, "issues": ["NOINDEX_IN_SITEMAP"]},
                {
                    "url": "https://x.test/flaky/",
                    "status": None,
                    "issues": ["FETCH_ERROR:ConnectTimeout"],
                },
                {"url": "https://x.test/hop/", "status": 200, "issues": ["REDIRECTS_1"]},
            ],
        },
    )


def _pages(rows: list[tuple[str, float, float, float]]) -> dict[str, Any]:
    return _ev(
        "top_pages",
        {
            "rows": [
                {"page": p, "clicks": c, "impressions": i, "ctr": c / i, "position": pos}
                for p, c, i, pos in rows
            ]
        },
    )


def _codes(found: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for item in found:
        out.setdefault(item["code"], []).append(item["target"])
    return out


def test_recovery_from_technical_probes_without_gsc() -> None:
    found, covered = pathways.detect([_technical()])
    codes = _codes(found)
    assert codes == {
        "URL_ERROR": ["https://x.test/gone/"],
        "NOINDEX_IN_SITEMAP": ["https://x.test/hidden/"],
    }
    # A failed fetch from one vantage point and a single redirect are not site faults.
    assert ("x.test", "URL_ERROR") in covered and ("x.test", "LOW_CTR") not in covered
    for item in found:
        assert item["pathway"] == "RECOVERY"
        assert item["evidence_ids"] == ["ev_x.test_technical_health"]
        assert item["acceptance_criteria"] and item["observed"]["stake_unit"]
        assert 0 < item["priority"] < 20


def test_blocked_homepage_outranks_page_level_issues() -> None:
    found, _ = pathways.detect([_technical(homepage_allowed_for_googlebot=False)])
    assert found[0]["code"] == "ROBOTS_BLOCKS_HOMEPAGE"


def test_page_clicks_from_gsc_raise_the_stake_of_a_broken_url() -> None:
    plain, _ = pathways.detect([_technical()])
    with_gsc, _ = pathways.detect([_technical(), _pages([("https://x.test/gone", 400, 9000, 3)])])
    before = next(o for o in plain if o["code"] == "URL_ERROR")
    after = next(o for o in with_gsc if o["code"] == "URL_ERROR")
    assert after["observed"]["stake"] == 400 and after["priority"] > before["priority"]
    assert before["opportunity_id"] == after["opportunity_id"]


def test_traffic_drops_need_both_relative_and_absolute_moves() -> None:
    def summary(prev: float, cur: float) -> dict[str, Any]:
        return _ev(
            "search_performance_summary", {"current": {"clicks": cur}, "previous": {"clicks": prev}}
        )

    assert _codes(pathways.detect([summary(1000, 700)])[0]) == {
        "GSC_CLICKS_DROP": ["https://x.test/"]
    }
    assert pathways.detect([summary(30, 15)])[0] == []  # 50% but only 15 clicks (floor 20)
    assert pathways.detect([summary(1000, 900)])[0] == []  # 100 clicks but only 10%

    ga4 = _ev(
        "ga4_traffic",
        {
            "stale": False,
            "organic_daily": {
                "comparable": True,
                "current": {"organic_sessions": 100},
                "previous": {"organic_sessions": 200},
            },
        },
    )
    assert _codes(pathways.detect([ga4])[0]) == {"GA4_ORGANIC_DROP": ["https://x.test/"]}
    ga4["payload"]["organic_daily"]["comparable"] = False
    assert pathways.detect([ga4])[0] == []


def test_growth_uses_the_sites_own_ctr_norms() -> None:
    rows = [
        ("https://x.test/a/", 60, 1000, 2.0),
        ("https://x.test/b/", 50, 1000, 2.5),
        ("https://x.test/c/", 55, 1000, 2.8),
        ("https://x.test/weak/", 10, 1000, 2.2),
        ("https://x.test/d/", 30, 1000, 5.0),
        ("https://x.test/e/", 25, 1000, 4.5),
        ("https://x.test/f/", 28, 1000, 5.5),
        ("https://x.test/near/", 3, 800, 12.0),
        ("https://x.test/tiny/", 0, 50, 11.0),
    ]
    found, _ = pathways.detect([_pages(rows)])
    codes = _codes(found)
    assert codes["LOW_CTR"] == ["https://x.test/weak/"]
    assert codes["STRIKING_DISTANCE"] == ["https://x.test/near/"]
    weak = next(o for o in found if o["code"] == "LOW_CTR")
    assert weak["observed"]["site_median_ctr"] == 0.0525
    assert weak["observed"]["stake"] == pytest.approx(1000 * (0.0525 - 0.01))
    near = next(o for o in found if o["code"] == "STRIKING_DISTANCE")
    assert near["observed"]["stake_unit"].startswith("clicks (gap to the site's median")


def test_monetization_only_where_amazon_clicks_are_measured() -> None:
    def ga4(site_clicks: int) -> dict[str, Any]:
        return _ev(
            "ga4_traffic",
            {
                "stale": False,
                "organic_daily": {"comparable": False},
                "amazon_clicks_on_tracked_pages": site_clicks,
                "landing_pages": [
                    {"page": "/", "sessions": 500, "amazon_clicks": 0},
                    {"page": "/review/x/", "sessions": 80, "amazon_clicks": 4},
                    {"page": "/guide/y/", "sessions": 60, "amazon_clicks": 0},
                    {"page": "/category/z/", "sessions": 40, "amazon_clicks": 0},
                    {"page": "/small/", "sessions": 5, "amazon_clicks": 0},
                ],
            },
        )

    assert pathways.detect([ga4(0)])[0] == []
    found, _ = pathways.detect([ga4(9)])
    assert _codes(found) == {
        "UNMONETIZED_TRAFFIC": ["https://x.test/guide/y/", "https://x.test/category/z/"]
    }
    listing = next(o for o in found if o["target"].endswith("/category/z/"))
    assert "LISTING_PAGE" in listing["reason_codes"] and listing["uncertainty"] == 0.8


def test_bing_crawl_detects_linked_errors_and_index_drop() -> None:
    crawl = _ev(
        "bing_crawl",
        {
            "stale": False,
            "latest": {"date": "2026-12-09", "in_index": 600, "code_5xx": 7},
            "recent_7d_mean": {"code_5xx": 7.0},
            "baseline": {"date": "2026-11-01", "in_index": 900},
            "top_error_urls": [
                {"url": "https://x.test/gone/", "http_code": 404, "in_links": 3},
                {"url": "https://x.test/err/", "http_code": 500, "in_links": 0},
            ],
        },
    )
    assert _codes(pathways.detect([crawl])[0]) == {
        "LINKED_URL_ERROR": ["https://x.test/gone/"],
        "BING_INDEX_DROP": ["https://x.test/"],
        "BING_5XX": ["https://x.test/"],
    }


async def test_lifecycle_supersedes_only_where_the_detector_ran(database: None) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
        "VALUES('ev_x.test_technical_health', 'live_http_probe', 'x.test', "
        "'technical_health', 't', '{}')"
    )
    found, covered = pathways.detect([_technical()])
    first = await opportunities.record_detected(found, covered)
    assert first == {"created": 2, "refreshed": 0, "superseded": 0}
    states = {r["code"]: r["state"] for r in await opportunities.listing(None, 50, None)}
    assert states == {"URL_ERROR": "PRIORITIZED", "NOINDEX_IN_SITEMAP": "PRIORITIZED"}

    # Next run: GSC only (no technical evidence) -> nothing is superseded.
    assert (await opportunities.record_detected([], {("x.test", "LOW_CTR")}))["superseded"] == 0
    # The technical detector ran again and the 404 is gone -> only that one is superseded.
    fixed = [o for o in found if o["code"] != "URL_ERROR"]
    # The omitted URL is not cleared unless it was explicitly verified.
    missed = await opportunities.record_detected(fixed, covered)
    assert missed["superseded"] == 0
    clear = {("x.test", "URL_ERROR", "https://x.test/gone/")}
    again = await opportunities.record_detected(fixed, covered, clear)
    assert again == {"created": 0, "refreshed": 1, "superseded": 1}
    states = {r["code"]: r["state"] for r in await opportunities.listing(None, 50, None)}
    assert states == {"URL_ERROR": "SUPERSEDED", "NOINDEX_IN_SITEMAP": "PRIORITIZED"}


async def test_an_opportunity_without_cited_evidence_is_never_verified(database: None) -> None:
    found, _ = pathways.detect([_technical()])
    bare = {**found[0], "evidence_ids": []}
    await opportunities.record_detected([bare], set())
    (row,) = await opportunities.listing(None, 5)
    assert row["state"] == "DISCOVERED"


async def test_recurrence_preserves_original_incident(database: None) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
        "VALUES('ev_x.test_technical_health', 'live_http_probe', 'x.test', "
        "'technical_health', 't', '{}')"
    )
    found, covered = pathways.detect([_technical()])
    original = found[0]["opportunity_id"]
    await opportunities.record_detected(found[:1], covered)
    item = found[0]
    clear = {(item["site_id"], item["code"], item["target"])}
    await opportunities.record_detected([], covered, clear)
    row = await opportunities.get(original)
    assert row is not None and row["state"] == "SUPERSEDED"
    await opportunities.record_detected(found[:1], covered)
    rows = await opportunities.listing(None, 10)
    assert {row["state"] for row in rows} == {"SUPERSEDED", "PRIORITIZED"}
    assert len({row["opportunity_id"] for row in rows}) == 2


async def test_authorized_evidence_snapshot_is_not_overwritten(database: None) -> None:
    connection_pool = await pool()
    await connection_pool.execute(
        "INSERT INTO evidence_items(evidence_id, source, site_id, kind, summary, payload) "
        "VALUES('ev_x.test_technical_health', 'live_http_probe', 'x.test', "
        "'technical_health', 't', '{}')"
    )
    found, covered = pathways.detect([_technical()])
    item = found[0]
    oid = item["opportunity_id"]
    await opportunities.record_detected([item], covered)
    await opportunities.decide(oid, "AUTHORIZED", "owner", "verified")
    await opportunities.record_detected([{**item, "evidence_ids": ["new-unverified"]}], covered)
    row = await opportunities.get(oid)
    assert row is not None
    assert row["state"] == "AUTHORIZED"
    assert row["evidence_ids"] == item["evidence_ids"]


def test_short_ids_join_with_domain_evidence() -> None:
    registry = [{"site_id": "x", "site": "x.test"}]
    technical = {**_technical(), "site_id": "x"}
    pages = _pages([("https://x.test/gone/", 400, 9000, 3)])
    found, _ = pathways.detect([technical, pages], registry)
    broken = next(o for o in found if o["code"] == "URL_ERROR")
    assert broken["site_id"] == "x.test"
    assert broken["observed"]["stake"] == 400
    assert all(o["target"].startswith("https://x.test/") for o in found)


def test_clearance_requires_exact_successful_probe() -> None:
    item = _technical()
    item["payload"]["probes"] = [
        {
            "url": "https://x.test/good/",
            "status": 200,
            "redirects": [],
            "truncated": False,
            "content_type": "text/html",
            "canonical_count": 1,
            "canonical": "https://x.test/good/",
            "noindex": False,
        },
        {"url": "https://x.test/omitted/", "status": None},
        {
            "url": "https://x.test/truncated/",
            "status": 200,
            "redirects": [],
            "truncated": True,
        },
    ]
    cleared = pathways.clearance_targets([item])
    assert ("x.test", "URL_ERROR", "https://x.test/good/") in cleared
    assert ("x.test", "NOINDEX_IN_SITEMAP", "https://x.test/good/") in cleared
    assert not any(url.endswith(("omitted/", "truncated/")) for _, _, url in cleared)
