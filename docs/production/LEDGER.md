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
