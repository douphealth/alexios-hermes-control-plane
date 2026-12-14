import httpx
import pytest

from alexios_hermes_control_plane.activities import technical_evidence

BASE = "https://example.com"
PAGES = {
    "/": '<html><head><link rel="canonical" href="https://example.com/"></head></html>',
    "/good/": '<html><head><link href="https://example.com/good/" rel="canonical"></head></html>',
    "/hidden/": (
        '<html><head><META NAME="robots" CONTENT="NoIndex, follow">'
        '<link rel="canonical" href="https://example.com/hidden/"></head>'
        "<body>the word noindex in an article is not a directive</body></html>"
    ),
    "/dupe/": '<html><head><link rel="canonical" href="https://example.com/good/"></head></html>',
    "/private/x/": '<html><head><link rel="canonical" href="https://example.com/private/x/">',
}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/robots.txt":
        return httpx.Response(
            200,
            text="User-agent: *\nDisallow: /private/\nSitemap: https://example.com/sitemap_index.xml\n",
        )
    if path == "/sitemap_index.xml":
        return httpx.Response(
            200,
            text="<sitemapindex><sitemap><loc>https://example.com/post-sitemap.xml</loc></sitemap>"
            "<sitemap><loc>https://evil.example.net/s.xml</loc></sitemap></sitemapindex>",
        )
    if path == "/post-sitemap.xml":
        entries = [
            ("good/", "2026-12-01"),
            ("hidden/", "2026-12-05"),
            ("dupe/", "2026-11-01"),
            ("old/", "2026-10-01"),
            ("private/x/", "2026-09-01"),
        ]
        body = "".join(
            f"<url><loc>https://example.com/{p}</loc><lastmod>{d}</lastmod></url>"
            for p, d in entries
        )
        return httpx.Response(200, text=f"<urlset>{body}</urlset>")
    if path == "/old/":
        return httpx.Response(301, headers={"location": "https://example.com/good/"})
    if path in PAGES:
        return httpx.Response(200, text=PAGES[path], headers={"content-type": "text/html"})
    return httpx.Response(404)


async def test_technical_probe_is_standards_aware(monkeypatch: pytest.MonkeyPatch) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(technical_evidence, "shared_client", lambda *a, **k: client)
    result = await technical_evidence.collect_technical_evidence([{"site": "example.com"}])
    await client.aclose()
    [record] = result["evidence"]
    payload = record["payload"]
    issues = {p["url"]: p["issues"] for p in payload["probes"]}
    assert issues[f"{BASE}/"] == [] and issues[f"{BASE}/good/"] == []
    assert issues[f"{BASE}/hidden/"] == ["NOINDEX_IN_SITEMAP"]
    assert issues[f"{BASE}/dupe/"] == ["CANONICAL_POINTS_ELSEWHERE"]
    assert issues[f"{BASE}/old/"] == ["REDIRECTS_1"]  # followed to /good/, chain reported
    assert issues[f"{BASE}/private/x/"] == ["BLOCKED_BY_ROBOTS_TXT"]
    assert payload["robots"]["sitemaps_declared"] == [f"{BASE}/sitemap_index.xml"]
    assert [s["url"] for s in payload["sitemaps"]] == [
        f"{BASE}/sitemap_index.xml",
        f"{BASE}/post-sitemap.xml",
    ]  # the off-site child sitemap is ignored
    # Most recently modified first, homepage always included.
    assert [p["url"] for p in payload["probes"]][:3] == [
        f"{BASE}/",
        f"{BASE}/hidden/",
        f"{BASE}/good/",
    ]
    assert payload["issue_counts"]["NOINDEX_IN_SITEMAP"] == 1
    assert "issues:" in record["summary"]


def test_parse_sitemap_rejects_other_hosts_and_non_http() -> None:
    children, urls = technical_evidence.parse_sitemap(
        "<urlset><url><loc>https://www.example.com/a/</loc></url>"
        "<url><loc>javascript:alert(1)</loc></url>"
        "<url><loc>https://other.com/b/</loc></url></urlset>",
        BASE,
    )
    assert children == [] and urls == [("https://www.example.com/a/", "")]


async def test_unreachable_site_is_a_collection_error_not_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    monkeypatch.setattr(technical_evidence, "shared_client", lambda *a, **k: client)
    result = await technical_evidence.collect_technical_evidence([{"site": "example.com"}])
    await client.aclose()
    assert result["evidence"] == []
    assert any("UNREACHABLE" in error for error in result["errors"])


async def test_sitemap_change_alters_evidence_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    extra_sitemap = False

    def changing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            text = "User-agent: *\nSitemap: " + BASE + "/sitemap_index.xml\n"
            if extra_sitemap:
                text += "Sitemap: " + BASE + "/missing.xml\n"
            return httpx.Response(200, text=text)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(changing)) as client:
        monkeypatch.setattr(technical_evidence, "shared_client", lambda *a, **k: client)
        first = await technical_evidence.collect_technical_evidence([{"site": "example.com"}])
        extra_sitemap = True
        second = await technical_evidence.collect_technical_evidence([{"site": "example.com"}])
    assert first["evidence"][0]["evidence_id"] != second["evidence"][0]["evidence_id"]
