# Production finalization ledger

Durable progress record for the production-finalization branch (`claude/jolly-volta-2puswq`).
One line per verified fact or decision; newest last. No secrets.

## Baseline (2026-12-11, branch HEAD 050279b, main 9577b24)
- main CI red since the openai SDK resolved to 3.67.0: mypy `call-overload` + unused ignore in
  `models/openai_responses.py`. Branch fix 050279b types `reasoning` as `Reasoning` (TypedDict).
- Dependencies are ranges only (`openai>=3.7,<4` ...), no lock file; images `temporalio/temporal:latest`
  and `pgvector/pgvector:pg16` float; Temporal runs `start-dev` without a database file (in-memory).
- Branch: ruff clean, mypy strict clean, pytest 68 passed; `ruff format --check` 8 files unformatted.
- Writes: check-then-write (cooldown query, then POST); no reservation, lease, fencing or intent;
  apply timeout after a remote success leaves no record; rollback overwrites title AND content.
- WordPress: snapshot taken before the implementer call is never re-checked before the write; slug-only
  target lookup; `follow_redirects=True` with credentials; STAGING shares the production registry.
- Grounding: PARTIAL findings stay decision-eligible (confidence halved); judge interventions are not
  checked against evidence IDs, sites or targets; finding IDs are not namespaced across specialists.
- API: `/v1/runs*` and feedback have no authentication; idempotency keys are global, not scoped;
  Telegram accepts every user outside production when the allowlist is empty.
- GSC: totals summed from the top-N page rows; window ends yesterday (not finalized); CTR/position 0.0
  when there are no impressions; no pagination or coverage flag.
- Efficiency: a new ModelRegistry, provider client and DB connection per activity call; the scheduler
  reconnects to Temporal every 60 s and polls; specialists run even with zero evidence.

## P0 write safety + grounding (verified 2026-12-11)
- Deps: `requirements/runtime.lock` + `dev.lock` (uv, hashed, universal, py3.12); openai `>=3.67,<4`.
- Migration 005 + `ahcp-migrate` (advisory lock, checksums, refuses edited files); applied twice on
  PostgreSQL 16 + pgvector 1.0.0: second run is a no-op (tests/conftest.py asserts it).
- Reservation protocol (activities/write_safety.py): one transaction for kill switch / site pause,
  unresolved writes, duplicates, cooldown, production authorization budget, fencing token, URL+site
  leases, RESERVED intent. 8 concurrent reservations on one URL admit exactly 1 (test).
- Adapter v2 (activities/wordpress.py): typed modes; staging registry must be another host; post link
  must equal the target (slug collisions refused); field hashes + modified_gmt re-read before the
  write; content guard; atomic backup; one POST; APPLIED / NOT_APPLIED / AMBIGUOUS; read-only
  reconcile; field-level rollback that never clobbers later edits. Legacy unreserved apply refuses.
- DRAFT no longer converts a published post to draft in WordPress (old adapter did when status
  changes were enabled; the workflow never reached it): DRAFT never writes.
- Workflow: v2 path behind `workflow.patched("write-reservations-v2")`; 3 histories recorded from the
  pre-change code replay deterministically (forcing v2 on makes replay fail: test is not vacuous).
- Grounding (services/grounding.py, in run_judge): role-namespaced unique finding ids; unknown
  evidence dropped; interventions need known same-site evidence that mentions the URL target and a
  verifier-cleared supporting finding; confidence clamped; production_eligible only if all support
  is GROUNDED. Fields hidden from the model's strict JSON schema (unchanged token cost).
- Checks: ruff clean, mypy strict 43 files clean, pytest 124 passed with PostgreSQL (90 + 34 skipped
  without it).

## P0 API + P1 + P2 + P3 (verified 2026-12-11)
- API (943da45): SHA-256 bearer tokens with scopes, 503 when unconfigured; per-address and
  per-principal rate limits; scoped idempotency bound to the request hash (409 on mismatch); 256 KiB
  body cap; redacted errors and logs; audit log for /v1 and Telegram; Telegram secret + allowlist
  required in every environment, update_id dedupe. Controls: kill switch, site pause, expiring
  production authorizations, write listing and human resolution, each audited in-transaction.
- GSC (3b3b7b8): final data only (windows end GSC_FINAL_LAG_DAYS ago), totals from the property
  aggregate, startRow pagination with a coverage flag, CTR/position None without impressions.
- Technical crawl: robots.txt-aware (Googlebot), sitemaps from robots.txt, same-site only, byte/URL/
  concurrency caps. A site with no HTTP response is a collection error, not evidence (found by the
  live smoke run below).
- Model-call avoidance (409cece, `analysis-efficiency-v1`): no evidence -> no model call; identical
  inputs (fingerprint over objective, mode, sites, rules, memory, evidence ids/hashes, prompt version,
  routing) -> explicit reuse with reused_from_run_id; daily budget -> BUDGET_EXHAUSTED.
  agent_results.cost_usd only from MODEL_PRICING_JSON (never guessed).
- Scheduling (758a6e3): Temporal Schedules, overlap SKIP, epoch-aligned like the old bucket ids,
  bounded catch-up, fail-closed pause with the reason in the note. Verified on a real local Temporal
  dev server and in the Compose stack (schedules survive a Temporal restart).
- Pools: ledger, mutation guard and outcomes share one asyncpg pool per loop.
- P2: Index Engine read-only adapter (contract verified in index-engine main: READ_TOKEN, GET
  /api/data/summary, evidence_schema 2) behind `index-engine-evidence-v1`. Capability registry
  (`GET /v1/capabilities`): backlink-command-center and growthpilot-ai have no verified
  machine-readable contract and are reported UNAVAILABLE; no endpoint is assumed. Evidence lineage
  (migration 006: evidence_items + run_evidence).
- P3: python:3.12.16-slim-bookworm image from the hash-locked runtime lock (pip check clean);
  pinned pgvector/pgvector:1.0.0-pg16 and temporalio/temporal:1.10.2; Temporal on SQLite in a volume;
  one-shot `migrate` service before api/worker/scheduler; cap_drop ALL + no-new-privileges; rotated
  logs; API health check. The deploy's backup-ownership step needed CHOWN/DAC_OVERRIDE/FOWNER once
  caps were dropped (caught in the smoke stack, fixed in the script).
- Live Compose smoke (sandbox, pinned images, no secrets, READ_ONLY, automation disabled): migrate
  applied 001-005 then `none pending`; /readyz 200 (DB + Temporal); /v1 503 without tokens; schedules
  created paused; a portfolio run via the API with no reachable evidence finished
  NEEDS_VERIFICATION_OR_DATA with 0 model calls (before the crawl fix: 3 failed specialist calls).
  pg_dump -> pg_restore round trip and Temporal volume backup verified.
- FIXTURE benchmark (scripts/benchmark_efficiency.py; local doubles, not production numbers): model
  calls per run 5 -> 0 (no evidence), 5 -> 5 (fresh evidence, unchanged analysis), 5 -> 0 (identical
  inputs); ledger read median 4.41 ms (new connection) -> 0.18 ms (pool), local PostgreSQL, n=200.
- CI on GitHub (ebbe74c, run 48895353600): green with PostgreSQL service, double migration, DB tests
  asserted not skipped, compose config, image build.
- Not done / owner decisions: merge to main and deploy; enabling production writes; secrets found
  in hermes-config-001 MEMORY.md (report only, untouched); GA4/Bing/backlink/GrowthPilot evidence
  need verified contracts.

## Final production completion pass (verified 2026-12-12/13)
- Write path (83f1705, 394ee3a, 3ef08cf): AXIOM cross-agent lock + PG reservation, final-boundary
  re-check, conditional POST (`X-Hermes-If-Match`, hermes-cw mu-plugin answers 412 on mismatch),
  field-level verified rollback. Staging acceptance on a real WordPress: 7/7 PASS on the final code.
- Temporal on PostgreSQL (9ae0587) with drain check, cutover and rollback docs; live smoke (6da65a8).
- P0 API/outbound: SSRF guard (1300b57); transactional idempotency, streamed body cap, PG-shared
  rate limits, retention (4f96fa1); credential isolation `.env.worker`/`.env.api` (81af8d4).
- Inference gateway (9470f66): cache, breaker, PG single-flight, advisory-lock budget reservation,
  every attempt in `inference_attempts`; fails closed without pricing for USD budgets.
- Measured on real GSC history, 9 sites x 35 days: model calls 175 -> 105 (-40.0%); with GA4/Bing
  export evidence 175 -> 115 (-34.3%). Target 70-90% NOT met. Per-site analysis
  (`per-site-analysis-v1`, now implemented) cuts site-analyses 189 -> 95 against portfolio-level
  (315 -> 95 against exact reuse) but raises model calls 105 -> 140 at 72h; carried GSC findings
  rarely survive because daily windows change evidence ids (BENCHMARKS.md).
- Growth pathways (71f174b): deterministic RECOVERY/GROWTH/MONETIZATION detectors before any model;
  missing GSC does not block RECOVERY; lifecycle DISCOVERED -> LEARNED driven by ledger outcomes;
  learning report separates execution from impact (7/14/28-day windows, 90% t-intervals, n >= 5;
  no matched control or holdout).
- Integration probes (096821b): VERIFIED only after a real authenticated read; a live run here:
  postgres, staging WordPress, GA4 and Bing exports VERIFIED; GSC, AXIOM, Index Engine, Telegram
  NOT_CONFIGURED in the sandbox; models UNVERIFIED (no attempts).
- Console (/console, 5 workspaces, cookie sessions + CSRF + Origin, strict CSP): browser suite 29/29
  desktop + iPhone 13. CI caught a 1 px overflow at 360 px with DejaVu Sans; fixed (ccfd0df).
- Worker SIGTERM (8777043): before, `docker stop` took 10.1 s and exit 137 (SIGKILL mid-activity);
  after, 0.3 s, exit 0, in-flight activities drained. Interruption test on a real dev server.
- Backup/restore drill (scripts/backup_restore_check.py): 8/8 PASS locally and in CI.
- Security: pip-audit clean (runtime + dev locks); grype 0.122.1 (DB 2026-12-13) on the image:
  Critical/High with a fix available 0 (were 23 High); 3 Critical remain, Debian wont-fix.
- Credential exposure: 2 WordPress application passwords were in hermes-config-001 MEMORY files;
  redacted on that repo's branch (3ad53a1). Rotation and history purge are owner actions.

## Learning: matched-control DiD and calibration (verified 2026-12-14)
- services/causal.py (5573df7): difference-in-differences on ACE's weekly Search Console export
  (weekly data: the edit week is dropped; pre 4 weeks, post 1/2/4 weeks), clean-window rule, up to
  5 same-site controls unedited by any engine (caliper 0.7 on log clicks and impressions, same
  position bucket); holdout vs dispatched comparison with contamination excluded and counted.
- Migration 015 + services/calibration.py (c5ab0dc): learning_runs (cached daily result) and
  learning_calibration; posterior multiplier 1 + effect/baseline shrunk by n/(n+20), bounded
  0.5-2.0, n >= 5, baseline >= 1 click/week, else the prior stands; wired into pathways.detect via
  `observed.calibration`; daily background pass in the scheduler (no workflow change);
  `opportunities.holdout` (migration 014) is feature-detected.
- Console (bc6cc1a): DiD table, coverage, holdouts, calibration and method; browser suite 29/29
  desktop + iPhone 13, 360 px without overflow.
- Live read-only smoke, 2026-12-14 17:37 UTC (`ahcp-learning-refresh --dry-run`, 9 ACE export
  sites, edit log since 2026-06-15; Hermes ledger, opportunities and holdouts not read: no
  production database here). Edit log: 3,097 records (ACE data/edits.csv 2,399 from 2026-11-26,
  AEO data/fixes 698 from 2026-11-30; Index Engine coord files not published) = 2,992 distinct
  edits. Export weeks 2026-08-03 .. 2026-11-30 (end 2026-12-06), all 9 sites read.
  - 1-week window: 75 analysable; excluded: URL not in the export 2,444, post not yet observed
    247, overlapping edit 202, no controls 24. 2- and 4-week windows: 0 analysable (548 post not
    yet observed, 2,444 not in export). Every analysable edit is ACE `box_added` from 2026-11-26..29.
  - ACE box_added, 1 week, n=75 (baseline 0.017 clicks/week, 6.13 impressions/week): clicks/week
    +0.003 [-0.019, +0.026] INCONCLUSIVE; impressions/week +5.555 [+2.902, +8.207]; CTR +0.538 pp
    [+0.121, +0.955] (n=31 with a defined CTR); position +4.29 [-1.671, +10.251]
    (n=31, inconclusive). By site: plantastichaven.com n=42 clicks +0.006 [-0.035, +0.047],
    impressions +8.282 [+4.358, +12.207]; mysticaldigits.com n=14 and frenchyfab.com n=10
    clicks 0 [0, 0] (every edit's effect exactly 0); four sites below n=5.
  - Calibration: no multiplier (baseline below 1 click/week); every pathway prior stands.
  - Reading: the edited pages barely had search traffic; one post week is all the export allows
    yet; impressions moved relative to controls, clicks did not. Not a causal claim (RUNBOOK).

## Integration of the engine-brain workstreams (verified 2026-12-14)
- Merged on this branch: engine evidence + detectors (90b96cc), daily digest (fc15ae8), per-site
  analysis and prompt-cache telemetry (f47036c; per-site ships OFF, BENCHMARKS.md), matched-control
  learning (646d758), ownership-aware dispatch, holdouts and write-path enforcement (0676ff9).
- Fix found in integration: migration 014 gave every existing opportunity `holdout=false`, so the
  learning comparison would have counted never-randomized rows as the worked-on arm. 014 now adds
  `holdout_at` (set in either arm when a row takes part in a draw); services/calibration.py
  compares only rows with `holdout_at` and reports "not available" without the column.
- Gates on the merged tree: ruff format/check, mypy strict (79 files), pytest 440 passed
  (PostgreSQL-backed, replay fixtures included), console browser suite 29/29 desktop + iPhone 13,
  staging WordPress: hermes-cw conditional-write checks (a)-(l) all PASS, staging acceptance 7/7
  PASS (staging torn down after), backup/restore drill ALL PASSED (27 tables), Temporal on
  PostgreSQL restart smoke PASSED. CI green on 0676ff9 (test, console-e2e).
- Live read-only data check (2026-12-14, public engine files and public pages; nothing written):
  - ACE's weekly Search Console export (`data/gsc/<site>/page_weekly.csv`, "every page with
    impressions") holds 13 gearuptofit.com pages (1 page per week since 2026-10-26) while ACE's edit
    log has 1,344 edits on 799 gearuptofit.com URLs; affiliatemarketingforsuccess.com: 1 page in
    the export, 54 edits on 29 URLs. This, not URL matching, is why 2,444 of 2,992 edits are
    "not in export" for the learning run (plantastichaven.com: 207 of 214 edits matched).
  - The AEO Engine's recovery file agrees: gearuptofit.com 1 of 468 pages indexed, `suppressed`
    true; affiliatemarketingforsuccess.com 1 of 93, `suppressed` false.
  - 100 random ACE-edited gearuptofit.com URLs fetched: 51 serve `index`, 48 `noindex, follow`,
    1 redirects. 47 of the 48 noindexed URLs are outside the AEO Engine's recovery cohort, and its
    fix log has no noindex action for the site; who set them is not established here.
- New detector from this finding: SITE_INDEX_SUPPRESSED (services/pathways.py) on the AEO Engine's
  own recovery counts (its `suppressed` flag, or under 5% of 20+ pages indexed), scope
  canonical_redirect_index_recovery (Index Engine). Live: gearuptofit.com priority 5.12 and
  affiliatemarketingforsuccess.com 3.56, the two highest in the portfolio (next 1.13).
