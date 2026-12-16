"""TEST FIXTURES ONLY: build a disposable database for the operator console end-to-end tests.

Usage: python scripts/console_e2e_seed.py <dsn>

The database name must contain "console" or "e2e": it is created when missing, its public schema
is dropped and rebuilt from db/migrations, and it is filled with fixture rows. Every fixture is
labelled: titles and reasons start with "[fixture]", sites live under fixture.example (a reserved
domain), and the model and provider names are placeholders. Nothing here is real data.
"""

import asyncio
import hashlib
import json
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg  # type: ignore[import-untyped]

from alexios_hermes_control_plane import db
from alexios_hermes_control_plane.services import calibration, causal
from alexios_hermes_control_plane.services.engine_logs import EngineEdit

ROOT = Path(__file__).resolve().parents[1]
SHOES = "shoes.fixture.example"
GARDEN = "garden.fixture.example"
TOOLS = "tools.fixture.example"


def _guard(dsn: str) -> str:
    name = urlsplit(dsn).path.lstrip("/")
    if not name or not any(marker in name for marker in ("console", "e2e")):
        raise SystemExit("refusing: the e2e database name must contain 'console' or 'e2e'")
    return name


async def _ensure_database(dsn: str, name: str) -> None:
    parts = urlsplit(dsn)
    maintenance = urlunsplit(parts._replace(path="/postgres"))
    connection = await asyncpg.connect(maintenance)
    try:
        exists = await connection.fetchval("SELECT 1 FROM pg_database WHERE datname=$1", name)
        if not exists:
            await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()


def _sha(label: str) -> str:
    return hashlib.sha256(f"fixture:{label}".encode()).hexdigest()


OPPORTUNITIES: list[dict[str, Any]] = [
    {
        "opportunity_id": "opp-fx-sitemap",
        "scope": "sitemap_indexability",
        "owner_engine": "index-engine",
        "pathway": "RECOVERY",
        "code": "SITEMAP_ERROR",
        "site_id": SHOES,
        "target": f"https://{SHOES}/sitemap.xml",
        "title": "[fixture] Fix the sitemap that answers HTTP 500",
        "state": "PRIORITIZED",
        "reason_codes": ["SITEMAP_HTTP_500", "INDEXED_PAGES_FALLING"],
        "evidence_ids": ["ev-fx-sitemap-probe", "ev-fx-gsc-coverage"],
        "observed": {"http_status": 500, "indexed_pages_28d_change": -0.18},
        "acceptance_criteria": ["sitemap.xml answers 200", "indexed pages stop falling in 14 days"],
        "scores": (8, 0.2, 0.2, 0.9, 7, 0.1, 6.4),
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
        ],
    },
    {
        "opportunity_id": "opp-fx-ctr",
        "scope": "seo_titles_descriptions",
        "owner_engine": "aeo",
        "pathway": "GROWTH",
        "code": "CTR_BELOW_EXPECTED",
        "site_id": GARDEN,
        "target": f"https://{GARDEN}/raised-bed-soil-mix/",
        "title": "[fixture] Rewrite the title of the raised-bed soil guide",
        "state": "PRIORITIZED",
        "reason_codes": ["CTR_GAP_AT_POSITION_4"],
        "evidence_ids": ["ev-fx-gsc-page-ctr"],
        "observed": {"position": 4.2, "ctr": 0.021, "expected_ctr": 0.055},
        "acceptance_criteria": ["CTR at or above 0.04 over 28 days at similar position"],
        "scores": (6, 0.4, 0.1, 1.0, 14, 0.05, 4.8),
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
        ],
    },
    {
        "opportunity_id": "opp-fx-affiliate",
        "scope": "affiliate_links",
        "owner_engine": "ace",
        "pathway": "MONETIZATION",
        "code": "AFFILIATE_LINK_ROT",
        "site_id": SHOES,
        "target": f"https://{SHOES}/best-trail-shoes/",
        "title": "[fixture] Replace three dead affiliate links",
        "state": "PRIORITIZED",
        "reason_codes": ["AFFILIATE_HTTP_404"],
        "evidence_ids": ["ev-fx-link-check"],
        "observed": {"dead_links": 3, "links_checked": 41},
        "acceptance_criteria": ["no affiliate link answers 404"],
        "scores": (5, 0.3, 0.2, 0.8, 7, 0.1, 3.9),
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
        ],
    },
    {
        "opportunity_id": "opp-fx-schema",
        "scope": "answerability",
        "owner_engine": "aeo",
        "pathway": "GROWTH",
        "code": "FAQ_SCHEMA_MISSING",
        "site_id": TOOLS,
        "target": f"https://{TOOLS}/cordless-drill-guide/",
        "title": "[fixture] Unverified: FAQ markup may be missing",
        "state": "DISCOVERED",
        "reason_codes": [],
        "evidence_ids": [],
        "observed": {},
        "acceptance_criteria": [],
        "scores": (3, 0.8, 0.1, 1.0, 28, 0.2, 1.1),
        "history": [("detector", None, "DISCOVERED")],
    },
    {
        "opportunity_id": "opp-fx-redirects",
        "scope": "canonical_redirect_index_recovery",
        "owner_engine": "index-engine",
        "pathway": "RECOVERY",
        "code": "REDIRECT_CHAIN",
        "site_id": GARDEN,
        "target": f"https://{GARDEN}/compost/",
        "title": "[fixture] Collapse a three-hop redirect chain",
        "state": "AUTHORIZED",
        "reason_codes": ["REDIRECT_HOPS_3"],
        "evidence_ids": ["ev-fx-redirect-probe"],
        "observed": {"hops": 3},
        "acceptance_criteria": ["one redirect hop at most"],
        "scores": (7, 0.1, 0.1, 1.0, 7, 0.05, 7.2),
        "decided_by": "owner",
        "decision_note": "[fixture] approved in planning review",
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
            ("owner", "PRIORITIZED", "AUTHORIZED"),
            (
                "dispatch",
                "AUTHORIZED",
                "AUTHORIZED",
                "[fixture] NEEDS_OWNER_ACTION: Index Engine owns "
                "`canonical_redirect_index_recovery` (ownership contract v3); Index Engine "
                "publishes no queue Hermes reads. Ask Index Engine to take it: [fixture] Collapse "
                "a three-hop redirect chain "
                f"(https://{GARDEN}/compost/). Done when: one redirect hop at most. Hermes changes "
                "nothing here and marks it done when Index Engine's edit log shows a "
                "`canonical_redirect_index_recovery` edit on this page.",
            ),
        ],
        "dispatch_state": "NEEDS_OWNER_ACTION",
    },
    {
        "opportunity_id": "opp-fx-thin",
        "scope": "content",
        "owner_engine": "aeo",
        "pathway": "GROWTH",
        "code": "THIN_CONTENT",
        "site_id": TOOLS,
        "target": f"https://{TOOLS}/impact-driver-vs-drill/",
        "title": "[fixture] Expand a thin comparison page",
        "state": "REJECTED",
        "reason_codes": ["WORD_COUNT_LOW"],
        "evidence_ids": ["ev-fx-page-signals"],
        "observed": {"words": 310},
        "acceptance_criteria": ["page answers the comparison query"],
        "scores": (4, 0.6, 0.3, 0.9, 28, 0.4, 1.5),
        "decided_by": "owner",
        "decision_note": "[fixture] another engine owns this page",
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
            ("owner", "PRIORITIZED", "REJECTED"),
        ],
    },
    {
        "opportunity_id": "opp-fx-heldout",
        "pathway": "GROWTH",
        "code": "NOT_ANSWER_FIRST",
        "scope": "answerability",
        "owner_engine": "aeo",
        "site_id": GARDEN,
        "target": f"https://{GARDEN}/pruning-roses/",
        "title": "[fixture] Held out: put the answer first on the rose pruning guide",
        "state": "PRIORITIZED",
        "reason_codes": ["NOT_ANSWER_FIRST"],
        "evidence_ids": ["ev-fx-ai-visibility"],
        "observed": {"answer_first": False},
        "acceptance_criteria": ["answer_first true for the page"],
        "scores": (6, 0.3, 0.1, 1.0, 28, 0.1, 5.5),
        "history": [
            ("detector", None, "DISCOVERED"),
            (
                "holdout",
                "DISCOVERED",
                "DISCOVERED",
                "[fixture] HELD_OUT: drawn into the measurement holdout (HOLDOUT_FRACTION 0.2); "
                "never authorized or handed to an engine",
            ),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
        ],
        "dispatch_state": "HELD_OUT",
        "holdout": True,
    },
    {
        "opportunity_id": "opp-fx-dispatched",
        "pathway": "GROWTH",
        "code": "ENGINE_ACTION_HIGH_VALUE",
        "scope": "content",
        "owner_engine": "aeo",
        "site_id": SHOES,
        "target": f"https://{SHOES}/trail-shoe-sizing/",
        "title": "[fixture] Rewrite the trail-shoe sizing table",
        "state": "AUTHORIZED",
        "reason_codes": ["AEO_ACTION_P1"],
        "evidence_ids": ["ev-fx-aeo-actions"],
        "observed": {"aeo_action_id": 4021},
        "acceptance_criteria": ["AEO Engine action 4021 closed with evidence or no longer raised"],
        "scores": (5, 0.3, 0.2, 0.9, 28, 0.1, 3.0),
        "decided_by": "owner",
        "decision_note": "[fixture] hand it to the content engine",
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
            ("owner", "PRIORITIZED", "AUTHORIZED"),
            (
                "dispatch",
                "AUTHORIZED",
                "AUTHORIZED",
                "[fixture] DISPATCHED: this opportunity is AEO Engine queue item #4021. Hermes "
                "changes nothing; completion is read from the AEO Engine's edit log.",
            ),
        ],
        "dispatch_state": "DISPATCHED",
        "dispatch_ref": "aeo:data/actions.json#4021",
    },
    {
        "opportunity_id": "opp-fx-done",
        "pathway": "GROWTH",
        "code": "AI_CRAWLER_BLOCKED",
        "scope": "answerability",
        "owner_engine": "aeo",
        "site_id": TOOLS,
        "target": f"https://{TOOLS}/router-bits-explained/",
        "title": "[fixture] Let AI crawlers read the router bits guide",
        "state": "VALIDATED",
        "reason_codes": ["CRAWLERS_BLOCKED"],
        "evidence_ids": ["ev-fx-ai-visibility"],
        "observed": {"crawlers_ok": False},
        "acceptance_criteria": ["crawlers_ok true for the page"],
        "scores": (5, 0.2, 0.1, 1.0, 14, 0.1, 2.5),
        "decided_by": "owner",
        "decision_note": "[fixture] owner engine to fix",
        "history": [
            ("detector", None, "DISCOVERED"),
            ("detector", "DISCOVERED", "EVIDENCE_VERIFIED"),
            ("detector", "EVIDENCE_VERIFIED", "PRIORITIZED"),
            ("owner", "PRIORITIZED", "AUTHORIZED"),
            ("dispatch", "AUTHORIZED", "AUTHORIZED", "[fixture] DISPATCHED: AEO Engine item #77"),
            ("dispatch", "AUTHORIZED", "EXECUTING", "[fixture] COMPLETED_BY_OWNER"),
            (
                "dispatch",
                "EXECUTING",
                "VALIDATED",
                "[fixture] COMPLETED_BY_OWNER: AEO Engine edited this page (faq_schema, "
                "scope answerability)",
            ),
        ],
        "dispatch_state": "COMPLETED_BY_OWNER",
        "dispatch_ref": "aeo:data/actions.json#77",
        "completed_ref": f"aeo:data/fixes/{TOOLS}.json:faq_schema:88@fixture",
    },
]


async def _seed(connection: asyncpg.Connection) -> None:
    now = datetime.now(UTC)
    for item in OPPORTUNITIES:
        impact, uncertainty, risk, reversibility, days, cost, priority = item["scores"]
        await connection.execute(
            """
            INSERT INTO opportunities(opportunity_id, pathway, code, site_id, target, title, state,
                reason_codes, evidence_ids, observed, acceptance_criteria, impact, uncertainty,
                risk, reversibility, time_to_signal_days, cost, priority, decided_by,
                decision_note, first_seen_at, last_seen_at, updated_at, scope, owner_engine,
                dispatch_state, holdout, dispatch_ref, dispatched_at, completed_ref,
                completed_at)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10::jsonb,$11::jsonb,$12,$13,$14,$15,
                   $16,$17,$18,$19,$20, now() - interval '3 days', now(), now(), $21, $22, $23,
                   $24, $25,
                   CASE WHEN $23 IN ('DISPATCHED', 'NEEDS_OWNER_ACTION', 'COMPLETED_BY_OWNER')
                        THEN now() - interval '1 day' END,
                   $26, CASE WHEN $26::text IS NULL THEN NULL ELSE now() - interval '2 hours' END)
            """,
            item["opportunity_id"],
            item["pathway"],
            item["code"],
            item["site_id"],
            item["target"],
            item["title"],
            item["state"],
            json.dumps(item["reason_codes"]),
            json.dumps(item["evidence_ids"]),
            json.dumps(item["observed"]),
            json.dumps(item["acceptance_criteria"]),
            impact,
            uncertainty,
            risk,
            reversibility,
            days,
            cost,
            priority,
            item.get("decided_by"),
            item.get("decision_note"),
            item["scope"],
            item["owner_engine"],
            item.get("dispatch_state", "NOT_DISPATCHED"),
            item.get("holdout", False),
            item.get("dispatch_ref"),
            item.get("completed_ref"),
        )
        for step, (actor, before, after, *note) in enumerate(item["history"]):
            await connection.execute(
                "INSERT INTO opportunity_events(opportunity_id, from_state, to_state, actor, note, "
                "at) VALUES($1,$2,$3,$4,$5, now() - make_interval(hours => $6))",
                item["opportunity_id"],
                before,
                after,
                actor,
                note[0]
                if note
                else item.get("decision_note")
                if actor != "detector"
                else "[fixture] detector step",
                72 - step,
            )

    health = [
        ("google_search_console", SHOES, "VERIFIED", "[fixture] property read OK", 412, 0, True),
        (
            "google_search_console",
            GARDEN,
            "FAILED",
            "[fixture] HTTP 403: the service account lost access to the property",
            380,
            3,
            False,
        ),
        ("wordpress", SHOES, "VERIFIED", "[fixture] authenticated REST read OK", 655, 0, True),
        (
            "index_engine",
            "global",
            "NOT_CONFIGURED",
            "[fixture] INDEX_ENGINE_URL is not set",
            None,
            0,
            False,
        ),
        (
            "model_provider",
            "global",
            "DEGRADED",
            "[fixture] 2 of 5 recent calls failed",
            None,
            0,
            True,
        ),
    ]
    for integration, scope, status, detail, latency, failures, verified in health:
        await connection.execute(
            """
            INSERT INTO integration_health(integration, scope, status, detail, checked_at,
                latency_ms, consecutive_failures, last_verified_at)
            VALUES($1,$2,$3,$4, now() - interval '12 minutes', $5, $6,
                   CASE WHEN $7 THEN now() - interval '12 minutes' END)
            """,
            integration,
            scope,
            status,
            detail,
            latency,
            failures,
            verified,
        )

    await connection.execute(
        "INSERT INTO control_flags(scope, paused, reason, set_by) VALUES($1, true, $2, 'owner')",
        f"site:{GARDEN}",
        "[fixture] Search Console access failure under investigation",
    )

    intents = [
        (
            "mx-fx-ambiguous",
            "STAGING",
            SHOES,
            "/best-trail-shoes/",
            101,
            "title",
            "AMBIGUOUS",
            "[fixture] write timed out; WordPress state unknown",
            None,
            None,
        ),
        (
            "mx-fx-conflict",
            "PRODUCTION_APPROVED",
            GARDEN,
            "/raised-bed-soil-mix/",
            202,
            "content",
            "CONFLICT",
            "[fixture] post changed between read and write",
            41,
            None,
        ),
        (
            "mx-fx-validated",
            "STAGING",
            TOOLS,
            "/cordless-drill-guide/",
            303,
            "title",
            "VALIDATED",
            "[fixture] title verified after write",
            17,
            now - timedelta(days=2),
        ),
    ]
    for mutation_id, mode, site, path, post_id, field, state, detail, lock_seq, released in intents:
        await connection.execute(
            """
            INSERT INTO write_intents(mutation_id, workflow_id, mode, site_id, site_key,
                canonical_url, target_url, post_id, post_type, field, before_sha256,
                intended_sha256, fencing_token, state, detail, attempts, change_lock_site,
                change_lock_seq, change_lock_released_at, conditional_write)
            VALUES($1, 'wf-fixture', $2, $3, $3, $4, $5, $6, 'posts', $7, $8, $9, 1, $10, $11, 1,
                   CASE WHEN $12::int IS NULL THEN NULL ELSE $3 END, $12, $13, true)
            """,
            mutation_id,
            mode,
            site,
            f"{site}{path}",
            f"https://{site}{path}",
            post_id,
            field,
            _sha(f"{mutation_id}:before"),
            _sha(f"{mutation_id}:after"),
            state,
            detail,
            lock_seq,
            released,
        )

    applied = now - timedelta(days=30)
    for mutation_id, site, path, kind in (
        ("am-fx-title", SHOES, "/best-trail-shoes/", "TITLE"),
        ("am-fx-content", GARDEN, "/raised-bed-soil-mix/", "CONTENT"),
    ):
        await connection.execute(
            """
            INSERT INTO autonomous_mutations(mutation_id, workflow_id, site_id, target_url,
                post_id, mutation_type, status, evidence_ids, before_sha256, after_sha256,
                baseline_json, applied_at)
            VALUES($1, 'wf-fixture', $2, $3, 101, $7, 'VALIDATED', '["ev-fx-gsc"]'::jsonb,
                   $4, $5, '{}'::jsonb, $6)
            """,
            mutation_id,
            site,
            f"https://{site}{path}",
            _sha(f"{mutation_id}:before"),
            _sha(f"{mutation_id}:after"),
            applied,
            kind,
        )
    start = applied.date() + timedelta(days=1)
    measurements: list[tuple[Any, ...]] = [
        # One complete, measured 7-day window.
        (
            "am-fx-title",
            7,
            "OK",
            "OK",
            7,
            (140.0, 5200.0, 0.0269, 8.4),
            (120.0, 5000.0, 0.024, 9.1),
            {
                "clicks_pct": 0.166667,
                "impressions_pct": 0.04,
                "ctr_pct": 0.120833,
                "position_change": -0.7,
            },
        ),
        # Search Console had not reported every day: no metrics, never zero.
        (
            "am-fx-title",
            14,
            "INCOMPLETE_WINDOW",
            "OK",
            11,
            (None, None, None, None),
            (240.0, 9900.0, 0.0242, 9.0),
            {"clicks_pct": None, "impressions_pct": None, "ctr_pct": None, "position_change": None},
        ),
        # Complete window without a row for this URL.
        (
            "am-fx-content",
            7,
            "NO_PAGE_DATA",
            "OK",
            7,
            (None, None, None, None),
            (35.0, 1800.0, 0.0194, 12.3),
            {"clicks_pct": None, "impressions_pct": None, "ctr_pct": None, "position_change": None},
        ),
    ]
    for mutation_id, days, status, baseline_status, reported, observed, base, delta in measurements:
        await connection.execute(
            """
            INSERT INTO autonomous_measurements(mutation_id, window_days, period_start, period_end,
                clicks, impressions, ctr, position, baseline_clicks, baseline_impressions,
                baseline_ctr, baseline_position, delta_json, status, baseline_status,
                days_reported, measured_at)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14,$15,$16, now())
            """,
            mutation_id,
            days,
            start,
            start + timedelta(days=days - 1),
            *observed,
            *base,
            json.dumps(delta),
            status,
            baseline_status,
            reported,
        )

    attempts = [
        ("SUCCEEDED", 0.0124, 5200),
        ("SUCCEEDED", 0.0101, 4100),
        ("SUCCEEDED", 0.0088, 3900),
        ("CACHE_HIT", None, None),
        ("CACHE_HIT", None, None),
        ("SKIPPED", None, None),
        ("REFUSED", None, None),
        ("FAILED", 0.0, 0),
    ]
    for state, cost, tokens in attempts:
        await connection.execute(
            """
            INSERT INTO inference_attempts(attempt_id, run_id, role, tier, provider, model,
                fingerprint, state, reason, reserved_usd, reserved_tokens, total_tokens, cost_usd,
                cost_basis, created_at, finished_at)
            VALUES($1, 'run-fx-1', 'analyst', 'fixture-tier', 'fixture-provider',
                   'fixture-model', $2, $3, $4, $5, 0, $6, $5, 'fixture', now(), now())
            """,
            uuid.uuid4(),
            _sha(f"attempt:{uuid.uuid4()}"),
            state,
            "[fixture] budget reached" if state == "REFUSED" else None,
            cost,
            tokens,
        )

    runs = [
        (
            "run-fx-1",
            "[fixture] Audit revenue pages on the shoes site",
            ["Fix the sitemap that answers HTTP 500", "Replace dead affiliate links"],
        ),
        ("run-fx-2", "[fixture] Weekly garden site review", []),
    ]
    for offset, (run_id, objective, titles) in enumerate(runs):
        await connection.execute(
            "INSERT INTO runs(run_id, objective, mode, status, result_json, created_at, "
            "completed_at) VALUES($1,$2,'READ_ONLY','DONE',$3::jsonb, "
            "now() - make_interval(hours => $4), now() - make_interval(hours => $4))",
            run_id,
            objective,
            json.dumps({"interventions": [{"title": t} for t in titles]}),
            offset + 2,
        )
    # The implementer model behind the fixture mutations (two days ago: not in today's counters).
    await connection.execute(
        "INSERT INTO inference_attempts(attempt_id, run_id, role, tier, provider, model, "
        "fingerprint, state, created_at, finished_at) VALUES($1, 'wf-fixture', 'implementer', "
        "'fixture-tier', 'fixture-provider', 'fixture-model', $2, 'SUCCEEDED', "
        "now() - interval '2 days', now() - interval '2 days')",
        uuid.uuid4(),
        _sha("attempt:implementer"),
    )
    await _learning(connection)


# Learning fixture: a weekly Search Console panel and engine edits on the fixture sites, run
# through the real computation (calibration.build_report -> services/causal.py) and stored with
# calibration.persist, so every figure the console shows was computed, none typed in.
LEARNING_WEEKS = [date(2026, 9, 7) + timedelta(weeks=k) for k in range(12)]  # Mondays
LEARNING_EDIT_DAY = LEARNING_WEEKS[5] + timedelta(days=2)


def _weekly(rows: dict[str, list[tuple[float, float, float]]]) -> bytes:
    """page_weekly.csv for one site: rows[page] = (clicks, impressions, position) per week."""
    lines = ["page,week_start,clicks,impressions,position"]
    for page, weeks in sorted(rows.items()):
        for week, (clicks, impressions, position) in zip(LEARNING_WEEKS, weeks, strict=True):
            lines.append(f"{page},{week.isoformat()},{clicks},{impressions},{position}")
    return ("\n".join(lines) + "\n").encode()


def _path(before: tuple[float, float, float], after: tuple[float, float, float]) -> list[Any]:
    return [before] * 6 + [after] * 6  # weeks 0-5 (edit week 5), then 6-11


async def _learning(connection: asyncpg.Connection) -> None:
    shoes: dict[str, list[tuple[float, float, float]]] = {}
    garden: dict[str, list[tuple[float, float, float]]] = {}
    edits: list[EngineEdit] = []

    def edit(engine: str, site: str, page: str, kind: str, on: date) -> None:
        edits.append(EngineEdit(engine, site, page, kind, None, on, f"[fixture] {engine}:{page}"))

    for i in range(6):  # ACE adds a product box to six reviews
        page = f"https://{SHOES}/fx-review-{i}/"
        shoes[page] = _path((20, 400, 6.0), (26 + i, 520 + 10 * i, 5.6))
        edit("ace", SHOES, page, "box_added", LEARNING_EDIT_DAY)
    for j in range(7):  # unedited guides: the shared shock is +3 clicks, +60 impressions a week
        shoes[f"https://{SHOES}/fx-guide-{j}/"] = _path(
            (18 + j % 3, 380 + 10 * (j % 3), 6.5), (21 + j % 3, 440 + 10 * (j % 3), 6.4)
        )
    shoes[f"https://{SHOES}/fx-overlap/"] = _path((15, 300, 7.0), (19, 360, 7.0))
    edit("ace", SHOES, f"https://{SHOES}/fx-overlap/", "box_added", LEARNING_EDIT_DAY)
    edit(
        "aeo", SHOES, f"https://{SHOES}/fx-overlap/", "faq_schema", LEARNING_EDIT_DAY + timedelta(7)
    )
    edit("ace", SHOES, f"https://{SHOES}/fx-unseen/", "box_added", LEARNING_EDIT_DAY)
    for i in range(5):  # the AEO Engine adds FAQ markup to five garden pages
        page = f"https://{GARDEN}/fx-bed-{i}/"
        garden[page] = _path((8, 300, 12.0), (9 + (i - 2), 320, 12.0))
        edit("aeo", GARDEN, page, "faq_schema", LEARNING_EDIT_DAY)
    for j in range(6):
        garden[f"https://{GARDEN}/fx-path-{j}/"] = _path(
            (8 + j % 2, 290 + 5 * j, 13.0), (9 + j % 2, 310 + 5 * j, 13.0)
        )
    end = LEARNING_WEEKS[-1] + timedelta(days=6)
    panels = {
        SHOES: causal.parse_page_weekly(SHOES, _weekly(shoes), end),
        GARDEN: causal.parse_page_weekly(GARDEN, _weekly(garden), end),
    }
    links = {
        (SHOES, f"{SHOES}/fx-review-{i}/"): [
            causal.OpportunityLink("LOW_CTR", LEARNING_WEEKS[3], LEARNING_WEEKS[5])
        ]
        for i in range(5)
    }
    report = calibration.build_report(
        edits=edits,
        panels=panels,
        links=links,
        not_treatment={},
        variants={},
        holdouts={"status": "NOT_AVAILABLE", "note": calibration.HOLDOUTS_NOT_AVAILABLE},
        sites=[GARDEN, SHOES],
        since=LEARNING_WEEKS[0],
        sources={
            "edit_log": [
                {
                    "engine": "fixture",
                    "path": "[fixture] seeded edits",
                    "status": "read",
                    "edits": len(edits),
                    "detail": "",
                }
            ],
            "hermes_ledger": {"status": "not_read", "detail": "[fixture] not part of this panel"},
            "gsc_weekly": [
                {"site": site, "status": "read", "pages": len(panel.pages)}
                for site, panel in sorted(panels.items())
            ],
        },
        unreadable=[],
    )
    await calibration.persist(report, connection)


async def main(dsn: str) -> None:
    name = _guard(dsn)
    await _ensure_database(dsn, name)
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
    finally:
        await connection.close()
    applied = await db.migrate(dsn, ROOT / "db" / "migrations")
    print(f"migrations applied: {len(applied)} ({applied[-1]})")
    connection = await asyncpg.connect(dsn)
    try:
        async with connection.transaction():
            await _seed(connection)
    finally:
        await connection.close()
    print(f"fixtures seeded on {date.today().isoformat()}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: console_e2e_seed.py <dsn>")
    asyncio.run(main(sys.argv[1]))
