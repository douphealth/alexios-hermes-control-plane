"""SYNTHETIC fixtures shaped like the AEO Engine's and ACE's committed files (field names from
docs/engine-contracts.md C9, C11, C14.W, C30.A, C32.C and contracts/ownership.yaml v3). Every
domain, URL and number here is invented for tests; none is real business data."""

import json
from typing import Any

SITE = "x.test"
DAY = "2026-12-14"

OWNERSHIP_YAML = """\
# SYNTHETIC ownership matrix in the contract's shape (version 3).
version: 3
updated: "2026-12-13"
engines:
  index-engine:
    repo: example/index-engine
    owns: [url_inspection, canonical_redirect_index_recovery]
  aeo:
    repo: example/aeo-optimization
    owns: [content, answerability, entity, internal_links, seo_titles_descriptions]
  ace:
    repo: example/amazon-optimization
    owns: [affiliate_links, product_boxes, affiliate_compliance]
defer:
  inspect: {owner: index-engine, fresh_days: 2, active_days: 7}
protect:
  # a comment inside a skipped block
  commercial: {owner: ace, path: data/evidence/urls.csv}
writes:
  faq_schema: answerability
  internal_links: internal_links
  meta_trim: seo_titles_descriptions  # trailing comment
  affiliate_rel: affiliate_compliance
  duplicate_draft: content
conflicts:
  affiliate_rel: {owner: ace, scope: affiliate_compliance, note: "AEO adds rel; ACE owns it"}
siblings:
  other:
    repo: example/other
    publishes: nothing
"""


def geo(
    *,
    updated: str = DAY,
    status: str = "measured",
    losses_status: str = "evaluated",
    sessions: int | None = 40,
    prior_sessions: int | None = 30,
) -> dict[str, Any]:
    return {
        "updated": updated,
        "version": 1,
        "site": SITE,
        "ai_visibility": {
            "status": status,
            "period": {"start": "2026-11-16", "end": "2026-12-13"},
            "prior": {"start": "2026-10-19", "end": "2026-11-15"},
            "sessions": sessions,
            "prior_sessions": prior_sessions,
            "by_source": [{"source": "chatgpt.com", "sessions": 30, "prior": 20}],
            "pages": [
                {
                    "url": "https://x.test/blocked/",
                    "sessions": 4,
                    "sources": ["chatgpt.com"],
                    "google_index": "indexed",
                    "google_verdict": "Submitted and indexed",
                    "bing_ai_citations": None,
                    "answer_first": True,
                    "crawlers_ok": False,
                },
                {
                    "url": "https://x.test/rambling/",
                    "sessions": 5,
                    "sources": ["perplexity"],
                    "google_index": "indexed",
                    "google_verdict": None,
                    "bing_ai_citations": None,
                    "answer_first": False,
                    "crawlers_ok": True,
                },
                {
                    "url": "https://x.test/one-visit/",
                    "sessions": 1,
                    "sources": ["claude.ai"],
                    "google_index": "unknown",
                    "google_verdict": None,
                    "bing_ai_citations": None,
                    "answer_first": False,
                    "crawlers_ok": None,
                },
            ],
            "eligible": {"checked": 10, "eligible": 4, "index_and_crawl": 6, "answer_first": 5},
            "bing_ai": {"status": "missing", "period": None, "citations": None, "pages": []},
            "losses": [{"url": "https://x.test/lost/", "prior": 12, "recent": 0, "note": "n"}]
            if losses_status == "evaluated"
            else [],
            "losses_status": losses_status,
            "losses_reason": None if losses_status == "evaluated" else "update settling",
            "updated": updated,
        },
    }


def actions() -> list[dict[str, Any]]:
    base = {"site": SITE, "status": "open", "added": "2026-12-01", "last_seen": DAY}
    return [
        {
            **base,
            "id": 1,
            "action": "rewrite the comparison table",
            "source": "group:content",
            "priority": "P1",
            "value": 120.0,
            "unit": "clicks/28d",
            "confidence": "medium",
            "risk": "medium",
            "executor": "owner",
            "execution": "HUMAN_APPROVAL_REQUIRED",
            "handler": "",
            "link": "https://x.test/compare/",
        },
        {
            **base,
            "id": 2,
            "action": "add internal links",
            "source": "links",
            "priority": "P2",
            "value": 300.0,
            "unit": "clicks/28d",
            "confidence": "high",
            "risk": "low",
            "executor": "auto",
            "execution": "AUTO_EXECUTE",
            "handler": "fix:internal_links",
            "link": "",
        },
        {
            **base,
            "id": 3,
            "action": "confirm pages left the sitemap",
            "source": "publish-to-index",
            "priority": "P3",
            "value": 40.0,
            "unit": "pages",
            "confidence": "low",
            "risk": "low",
            "executor": "owner",
            "execution": "HUMAN_APPROVAL_REQUIRED",
            "handler": "prepare.meta_trim",
            "link": "",
        },
        {**base, "id": 4, "action": "watch", "priority": "P2", "executor": "info"},
        {**base, "id": 5, "action": "grouped", "priority": "P1", "grouped_into": 9},
        {**base, "id": 6, "action": "closed", "priority": "P1", "status": "done"},
        {**base, "id": 7, "site": "other.test", "action": "elsewhere", "priority": "P1"},
    ]


def impact(updated: str = DAY) -> dict[str, Any]:
    return {
        "updated": updated,
        "changes": [{"large": "ignored"}],
        "works": {
            "internal_links": {
                "units": 30,
                "primary": "clicks",
                "clicks": {
                    "n": 24,
                    "clusters": 4,
                    "effect": 0.11,
                    "effect_pct": 12.0,
                    "ci95_pct": [3.0, 21.0],
                },
                "verdict": "helps",
                "why": "synthetic",
                "switched_off": None,
            },
            "prune_noindex": {"units": 2, "primary": "impressions", "verdict": "not judged"},
        },
        "works_history": {
            "internal_links": [
                {"day": "2026-12-07", "verdict": "not enough data"},
                {"day": DAY, "verdict": "helps"},
            ]
        },
    }


def revenue(updated: str = DAY) -> dict[str, Any]:
    return {
        "updated": updated,
        "domain": SITE,
        "status": "not_tracked",
        "ga4_status": "not_tracked",
        "reason": "sessions recorded, no revenue",
        "period": {"start": "2026-11-14", "end": "2026-12-11", "aligned_with": "gsc", "days": 28},
        "currency": "USD",
        "organic": {"channel": "Organic Search", "sessions": 100, "revenue": None},
        "revenue_per_organic_visit": None,
        "value_per_visit": None,
        "excludes": ["affiliate commissions"],
        "lower_bound": True,
        "tracking_gaps": [{"key": "no_revenue_tracking"}],
    }


def recovery(updated: str = DAY) -> dict[str, Any]:
    def checks(state14: str | None, passed: bool = True) -> dict[str, Any]:
        done = {"due": "2026-12-08", "state": state14, "inspected": None, "changed": None}
        return {
            "7": {"due": "2026-12-01", "state": None, "inspected": None, "changed": None},
            "14": done if passed else {"due": "2026-12-20", "state": None},
            "28": {"due": "2026-12-29", "state": None},
        }

    return {
        "updated": updated,
        "domain": SITE,
        "indexed": 3,
        "total": 20,
        "suppressed": False,
        "missing": ["affiliate_clicks_90d"],
        "counts": {"cohort": 4, "owner_checks": 0, "causes": {"not_discovered": 4}},
        "rows": [
            {
                "url": "https://x.test/stalled/",
                "rank": 200.0,
                "value": {"gsc_clicks_16m": 15.0, "bing_clicks": 5.0, "ga4_sessions_90d": None},
                "diagnosis": {"coverage": "Crawled - currently not indexed"},
                "cause": {"class": "crawled_not_indexed", "confirmed": True},
            },
            {
                "url": "https://www.x.test/uninspected",
                "rank": 50.0,
                "value": {"gsc_clicks_16m": None, "bing_clicks": None},
                "cause": {"class": "not_inspected", "confirmed": False},
            },
        ],
        "tracking": {
            "x.test/stalled": {
                "url": "https://x.test/stalled/",
                "repairs": [{"kind": "internal_links"}],
                "first_live": "2026-11-24",
                "baseline": {"state": "Crawled - currently not indexed"},
                "checks": checks("Crawled - currently not indexed"),
                "inspect_queued": False,
            },
            "x.test/uninspected": {
                "url": "https://x.test/uninspected/",
                "repairs": [{"kind": "internal_links"}],
                "first_live": "2026-11-24",
                "baseline": {"state": None},
                "checks": checks(None),
                "inspect_queued": True,
            },
            "x.test/recovered": {
                "url": "https://x.test/recovered/",
                "repairs": [{"kind": "internal_links"}],
                "first_live": "2026-11-24",
                "baseline": {"state": None},
                "checks": checks("indexed"),
                "inspect_queued": False,
            },
            "x.test/early": {
                "url": "https://x.test/early/",
                "repairs": [{"kind": "internal_links"}],
                "first_live": "2026-12-06",
                "baseline": {"state": None},
                "checks": checks(None, passed=False),
                "inspect_queued": True,
            },
        },
    }


def files(**overrides: Any) -> dict[str, bytes | None]:
    """path -> body, as engine_evidence.read_files returns them."""
    docs: dict[str, Any] = {
        f"data/geo/{SITE}.json": geo(),
        "data/actions.json": actions(),
        f"data/impact/{SITE}.json": impact(),
        f"data/revenue/{SITE}.json": revenue(),
        f"data/recovery/{SITE}.json": recovery(),
    }
    docs.update(overrides)
    out: dict[str, bytes | None] = {
        path: (doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        for path, doc in docs.items()
        if doc is not None
    }
    if "contracts/ownership.yaml" not in overrides:
        out["contracts/ownership.yaml"] = OWNERSHIP_YAML.encode()
    elif overrides["contracts/ownership.yaml"] is None:
        out.pop("contracts/ownership.yaml", None)
    return out
