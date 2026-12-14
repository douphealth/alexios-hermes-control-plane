# Rollback

Pick the smallest rollback that removes the risk. Order of preference: stop automation, then
pause writes, then roll back the image, and restore data only as a last resort.

## 1. Stop automation (seconds, no deploy)

```bash
# Kill switch: no new write reservations; in-flight writes stop at the begin_write re-check.
curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"paused": true, "reason": "rollback"}' http://127.0.0.1:8080/v1/controls/kill-switch
# Pause the schedules too: set AUTONOMOUS_GROWTH_ENABLED=false in .env, then
docker compose --env-file .env up -d scheduler   # both schedules are paused with the reason
```

Or pause directly in Temporal: `docker compose run --rm temporal-admin temporal schedule toggle
--pause --schedule-id autonomous-growth --reason rollback` (the server image has no CLI;
`temporal-admin` is the admin-tools image, profile `tools`).

## 2. Application rollback (image)

Every deploy keeps a tag `ahcp:<short-sha>` (RUNBOOK section 3).

```bash
AHCP_IMAGE_TAG=<previous-sha> docker compose --env-file .env up -d --no-build api worker scheduler
```

Workflow compatibility:
- Each workflow change on this branch is behind a `workflow.patched` marker
  (`write-reservations-v2`, `analysis-efficiency-v1`, `index-engine-evidence-v1`,
  `skip-paused-site`, `ace-exports-evidence-v1`, `per-site-analysis-v1`, `candidate-guard-mode`). New code
  replays histories from old code (tested with recorded histories in `tests/fixtures`).
- Per-site analysis (`per-site-analysis-v1`) stores findings labelled `reused_from_run_id` and a
  `site_analysis` block in run results, which code from before it cannot read back when it reuses
  such a run. It is off by default; if it was turned on, turn it off without a rollback by setting
  `ANALYSIS_PER_SITE_ENABLED=false`. Before
  rolling the image back past it, set `ANALYSIS_PER_SITE_ENABLED=false` and wait the larger of
  `ANALYSIS_REUSE_MAX_AGE_HOURS` and `ANALYSIS_MATERIALITY_MAX_AGE_HOURS` (72 h by default), or
  run the older image with both set to `0` for that long.
- Old code cannot replay histories that **new** code started with a marker. Before rolling the
  worker back past a marker, let in-flight runs finish or terminate them: list them with
  `docker compose exec -T worker python - < scripts/temporal_drain_check.py`, then
  `docker compose run --rm temporal-admin temporal workflow terminate --workflow-id <id> --reason rollback`.
- Writes that were mid-flight show up as `WRITING`/`AMBIGUOUS` in `GET /v1/writes`; reconcile
  them by reading WordPress (RUNBOOK section 5) before re-enabling automation.

Rolling back to a release that predates the Temporal Schedules scheduler also needs the schedules
removed, or both mechanisms would start cycles:
`docker compose run --rm temporal-admin temporal schedule delete --schedule-id autonomous-growth`
and `... autonomous-measurement`. Rolling back to a release without the daily digest: delete
`daily-digest` the same way (an older worker does not know `DailyDigestWorkflow`); the
`digest_log` table stays and is unused.

Feature flags that turn a part off without a rollback (`.env`, then `up -d worker scheduler`):
`ACE_EXPORTS_ENABLED=false` (GA4/Bing export evidence and its detectors),
`ENGINE_EVIDENCE_ENABLED=false` (AEO Engine evidence and its detectors), `INDEX_ENGINE_URL=` (empty),
`AUTONOMOUS_GROWTH_ENABLED=false`, `ALLOW_PRODUCTION_WRITES=false` (the default). The opportunity
detectors and outcome learning only record rows; they never write to WordPress.

`OWNERSHIP_ENFORCED=false` lifts only the ownership check on production writes (RUNBOOK section 4,
"Ownership"): use it if the contract check wrongly blocks writes, with `ALLOW_PRODUCTION_WRITES`,
the per-site authorization and the kill switch still in force; set it back to `true` after. It
does not touch routing: dispatch only records rows in Hermes's own tables and has no flag (to stop
it, roll back the image). `HOLDOUT_FRACTION=0` draws no new holdouts; existing holdouts stay held
out (their opportunities can still be rejected, never authorized).

## 3. Schema

Migrations are additive (new tables, columns and indexes); older code ignores them, so an image
rollback does not need a schema rollback. Recent additions: `009_inference_gateway` (inference
attempts, cache, budgets), `010_health_and_opportunities` (integration health, opportunities and
their events), `011_console_sessions` (console sessions; dropping its rows only signs everyone out),
`012_inference_cached_tokens` (`cache_write_tokens` on inference attempts; older code leaves it
NULL), `013_digest_log` (one row per daily digest), `014_opportunity_dispatch` (opportunity scope, owner engine, dispatch state and references,
holdout flag, two CHECK constraints and a partial index; every new column is nullable or has a
default). Code older than 014 ignores those columns: it records `NOT_DISPATCHED` and no holdout,
stops routing, and its attempt to authorize a held-out opportunity fails at the database
(CHECK `opportunities_holdout_never_acted_on`) instead of answering 409. `015_learning_calibration` (cached learning
runs and the calibration of pathway priorities, see below). There are no down migrations. Never
edit an applied
migration (`ahcp-migrate` refuses to run). To undo data, restore a dump:

```bash
docker compose stop api worker scheduler
docker compose exec -T postgres dropdb -U postgres hermes_control_plane
docker compose exec -T postgres createdb -U postgres hermes_control_plane
docker compose exec -T postgres pg_restore -U postgres -d hermes_control_plane < ahcp-<date>.dump
docker compose --env-file .env run --rm migrate      # brings the restored schema to the image
docker compose --env-file .env up -d api worker scheduler
```

Migration 015 (`learning_runs`, `learning_calibration`) is safe to leave in place under an older
image: nothing older reads it. To stop calibration from changing priorities, set
`LEARNING_CALIBRATION_ENABLED=false` and `docker compose up -d worker` (detection then uses the
priors alone; the learning run still computes and reports). Without a restart, empty the
calibration instead (the next daily run refills it):

```bash
docker compose exec -T postgres psql -U postgres hermes_control_plane \
  -c "DELETE FROM learning_calibration"
```

Priorities already stored keep their calibrated value until the next detection refreshes them;
`observed.calibration.prior_priority` holds the prior. Dropping both tables (only after the image
no longer has migration 015) also needs its `schema_migrations` row removed, or `ahcp-migrate`
will not recreate them:

```sql
DROP TABLE IF EXISTS learning_calibration; DROP TABLE IF EXISTS learning_runs;
DELETE FROM schema_migrations WHERE filename = '015_learning_calibration.sql';
```

## 4. WordPress content

Each applied change has a field-level backup (volume `wordpress_backups`, path in the intent's
receipt) and a rollback that restores only the field it changed, and only if the live value is still
the value it wrote. If a human or another engine edited the field since, the rollback stops with
`ROLLBACK_CONFLICT` instead of overwriting: compare the backup with the live post and restore by
hand, then `POST /v1/writes/{mutation_id}/resolve` with `ROLLED_BACK`.

## 5. Infrastructure

| Change | Rollback |
|---|---|
| Pinned images | Set the previous tag in `docker-compose.yml` (git revert) and `up -d` |
| Durable Temporal (SQLite volume) | Reverting to in-memory `start-dev` loses all histories and schedules on restart: drain first |
| Temporal on PostgreSQL (`temporalio/server`) | Section 6: drain, then the previous compose file brings back the SQLite server |
| Credential split (`.env.worker`, `.env.api`) | Move the variables back into `.env`; older compose files read only `.env` |
| Image security layer (`apt-get upgrade` in the Dockerfile) | Revert the layer and rebuild; it changes only Debian package versions |
| `migrate` service | Older compose files apply migrations through `/docker-entrypoint-initdb.d` only on an empty volume; keep `ahcp-migrate` for existing databases |

## 6. Temporal cutover (PostgreSQL → SQLite)

Rolling back RUNBOOK section 8 follows the same rule as the cutover: **histories are not migrated
between persistence stores**, so the PostgreSQL server is drained and the SQLite server takes
over again with its volume `temporal_data` as the cutover left it (written since then only by
`temporal-legacy`, if leftovers were finished there). Its schedules are still paused; the previous
release's scheduler rewrites them to the configured state, because the pause note no longer matches
its config digest.

If the new server never ran a workflow (the schema job or the server failed during the cutover),
skip straight to "Switch back". Otherwise drain it first:

```bash
# .env: AUTONOMOUS_GROWTH_ENABLED=false
docker compose stop scheduler
for s in autonomous-growth autonomous-measurement daily-digest; do
  docker compose run --rm temporal-admin temporal schedule toggle --pause --schedule-id "$s" \
    --reason rollback
done
# Repeat until RESULT: DRAINED (exit 0); terminate deliberately what cannot finish (section 2).
docker compose exec -T worker python - --require-paused-schedules < scripts/temporal_drain_check.py
docker compose exec -T postgres pg_dump -U postgres -Fc temporal > temporal-rollback-$(date +%F).dump
docker compose exec -T postgres pg_dump -U postgres -Fc temporal_visibility > temporal-visibility-rollback-$(date +%F).dump
```

Switch back:

```bash
# Nothing else may mount temporal_data when the previous release's `temporal` starts.
docker compose --profile legacy-temporal rm -sf worker-legacy temporal-legacy
docker compose stop scheduler api worker temporal
git checkout <previous-release>
docker compose --env-file .env up -d --wait --remove-orphans postgres temporal   # SQLite dev server
docker compose --env-file .env up -d api worker
# Restore AUTONOMOUS_GROWTH_ENABLED in .env, then:
docker compose --env-file .env up -d scheduler
docker compose logs scheduler | grep 'schedule ensured'            # action=updated paused=false
docker compose exec -T temporal temporal schedule list --address localhost:7233
curl -fsS http://127.0.0.1:8080/readyz
```

Workflows that ran on PostgreSQL stay readable only there. The databases `temporal` and
`temporal_visibility` and the role `temporal` are left in place and are reused by a later cutover
attempt; to remove them for good, with the server stopped: `DROP DATABASE temporal;
DROP DATABASE temporal_visibility; DROP ROLE temporal;` (as `postgres`).
