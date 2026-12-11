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

Or pause directly in Temporal: `temporal schedule toggle --pause --schedule-id autonomous-growth
--reason rollback --address localhost:7233` (inside the temporal container).

## 2. Application rollback (image)

Every deploy keeps a tag `ahcp:<short-sha>` (RUNBOOK section 3).

```bash
AHCP_IMAGE_TAG=<previous-sha> docker compose --env-file .env up -d --no-build api worker scheduler
```

Workflow compatibility:
- Each workflow change on this branch is behind a `workflow.patched` marker
  (`write-reservations-v2`, `analysis-efficiency-v1`, `index-engine-evidence-v1`). New code replays
  histories from old code (tested with recorded histories in `tests/fixtures`).
- Old code cannot replay histories that **new** code started with a marker. Before rolling the
  worker back past a marker, let in-flight runs finish or terminate them:
  `temporal workflow list --query 'ExecutionStatus="Running"'`, then
  `temporal workflow terminate --workflow-id <id> --reason rollback`.
- Writes that were mid-flight show up as `WRITING`/`AMBIGUOUS` in `GET /v1/writes`; reconcile
  them by reading WordPress (RUNBOOK section 5) before re-enabling automation.

Rolling back to a release that predates the Temporal Schedules scheduler also needs the schedules
removed, or both mechanisms would start cycles:
`temporal schedule delete --schedule-id autonomous-growth` and `... autonomous-measurement`.

## 3. Schema

Migrations are additive (new tables, columns and indexes); older code ignores them, so an image
rollback does not need a schema rollback. There are no down migrations. Never edit an applied
migration (`ahcp-migrate` refuses to run). To undo data, restore a dump:

```bash
docker compose stop api worker scheduler
docker compose exec -T postgres dropdb -U postgres hermes_control_plane
docker compose exec -T postgres createdb -U postgres hermes_control_plane
docker compose exec -T postgres pg_restore -U postgres -d hermes_control_plane < ahcp-<date>.dump
docker compose --env-file .env run --rm migrate      # brings the restored schema to the image
docker compose --env-file .env up -d api worker scheduler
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
| `migrate` service | Older compose files apply migrations through `/docker-entrypoint-initdb.d` only on an empty volume; keep `ahcp-migrate` for existing databases |
