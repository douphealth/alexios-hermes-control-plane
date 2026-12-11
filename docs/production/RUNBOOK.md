# Operations runbook

Everything here runs on the VPS from the repository checkout. Commands assume `ENV_FILE=.env`.
Production writes stay **off** (`ALLOW_PRODUCTION_WRITES=false`) until the owner approves the
safety acceptance in `LEDGER.md`.

## 1. Topology

| Service | Image | State | Health |
|---|---|---|---|
| postgres | `pgvector/pgvector:1.0.0-pg16` | volume `postgres_data` | `pg_isready` |
| temporal | `temporalio/temporal:1.10.2` (`start-dev`, SQLite) | volume `temporal_data` (`/home/temporal/temporal.db`) | `temporal operator cluster health` |
| migrate | `ahcp:${AHCP_IMAGE_TAG}` | one-shot `ahcp-migrate` | exit 0 |
| api | same image | none | `GET /healthz` (process), `GET /readyz` (DB + Temporal) |
| worker | same image | volume `wordpress_backups` | logs |
| scheduler | same image | Temporal Schedules | log `schedule ensured ... paused=` |

The api, worker and scheduler start only after `migrate` exits 0. App containers run as uid
10001 with `no-new-privileges` and every Linux capability dropped. Logs are rotated json-file logs
(10 MB x 5 per service).

## 2. Configuration (.env)

Never commit `.env`. Only set what you use; a missing credential disables only its integration
(check `GET /v1/capabilities`).

| Variable | Purpose |
|---|---|
| `DATABASE_URL`, `POSTGRES_PASSWORD` | Ledger database; the password must match the one the volume was created with |
| `TEMPORAL_ADDRESS` | `temporal:7233` inside Compose |
| `API_TOKENS_JSON` | `[{"name","sha256","scopes"}]`. Store SHA-256 hashes only. Scopes: `runs:read`, `runs:write`, `feedback:write`, `controls:read`, `controls:write`. Unset: every `/v1` route answers 503 |
| `API_RATE_LIMIT_PER_MINUTE`, `API_TRUSTED_PROXIES` | Per-principal limit; proxies whose `X-Forwarded-For` is trusted |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_ALLOWED_USER_IDS` | Telegram needs all three |
| `GSC_SERVICE_ACCOUNT_FILE`, `GSC_FINAL_LAG_DAYS` | Search Console evidence; windows end `lag` days ago (final data only) |
| `INDEX_ENGINE_URL`, `INDEX_ENGINE_READ_TOKEN` | Index Engine read-only evidence (the GET-only `READ_TOKEN`, never `ENGINE_TOKEN`) |
| `MODEL_PRICING_JSON`, `MODEL_DAILY_BUDGET_USD` | Cost accounting and a daily cap (the cap requires prices) |
| `ANALYSIS_REUSE_MAX_AGE_HOURS` | Reuse an identical earlier analysis (default 20; 0 disables) |
| `AUTONOMOUS_GROWTH_ENABLED`, `AUTONOMOUS_GROWTH_MODE`, `AUTONOMOUS_GROWTH_INTERVAL_HOURS`, `AUTONOMOUS_MEASUREMENT_HOUR_UTC` | Schedules. Disabled or unsafe settings pause them |
| `WORDPRESS_SITES_JSON`, `WORDPRESS_STAGING_SITES_JSON` | Production and staging registries (staging hosts must differ from public hosts) |
| `ALLOW_PRODUCTION_WRITES` | Hard gate. Production writes also need a per-site authorization (section 5) |
| `WORDPRESS_PAUSED_SITES` | Sites whose posts belong to another engine |
| `AHCP_IMAGE_TAG` | Image tag for api/worker/scheduler/migrate (default `local`) |

## 3. Deploy

```bash
git fetch origin && git checkout <release-commit>
docker compose --env-file .env config --quiet
docker compose --env-file .env build api                 # one image for all app services
docker tag ahcp:local ahcp:$(git rev-parse --short HEAD)  # keep a rollback tag
docker compose --env-file .env up -d --wait postgres temporal
docker compose --env-file .env run --rm migrate          # aborts here on any migration error
docker compose --env-file .env up -d api worker scheduler
curl -fsS http://127.0.0.1:8080/readyz
```

`scripts/deploy-autonomous.sh` performs the same order with acceptance checks. The first
`ahcp-migrate` on a database built by the old psql loop re-applies the (idempotent) files once and
records them; later runs print `none pending`.

## 4. Verify

```bash
curl -fsS http://127.0.0.1:8080/readyz                    # {"status":"ready","database":true,"temporal":true}
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/capabilities
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/console/summary
docker compose exec -T temporal temporal schedule list --address localhost:7233
docker compose logs --since 10m scheduler | grep 'schedule ensured'
```

## 5. Controls (scope `controls:write`)

| Action | Request |
|---|---|
| Global kill switch | `PUT /v1/controls/kill-switch` `{"paused": true, "reason": "..."}` |
| Pause one site | `PUT /v1/controls/sites/{site}` `{"paused": true, "reason": "..."}` |
| Authorize production writes for one site | `POST /v1/controls/authorizations` `{"site", "url_prefix"?, "mutation_types": ["TITLE"], "max_mutations": 1-20, "expires_in_hours": 1-72, "reason"}` |
| Revoke | `DELETE /v1/controls/authorizations/{id}` |
| List writes | `GET /v1/writes?state=AMBIGUOUS` |
| Resolve a write after checking WordPress yourself | `POST /v1/writes/{mutation_id}/resolve` `{"resolution": "VALIDATED" \| "ROLLED_BACK" \| "NOT_APPLIED", "note"}` |

Every control change is audited (`api_audit_log`) in the same transaction. A paused site or the
kill switch stops new reservations immediately and is re-checked before the write itself.

### Unresolved writes

States `WRITING`, `APPLIED`, `VALIDATION_FAILED`, `AMBIGUOUS`, `CONFLICT`, `ROLLBACK_CONFLICT` and
`ROLLBACK_FAILED` block further writes to that URL. Each autonomous cycle first reconciles stale
`WRITING`/`AMBIGUOUS` intents by reading WordPress (never by re-sending). What remains needs a
human: open the post, compare it with the backup file named in the intent, then resolve it.

## 6. Backups

```bash
# Ledger (daily, keep 14): the database of record for runs, evidence, intents and audit.
docker compose exec -T postgres pg_dump -U postgres -Fc hermes_control_plane > ahcp-$(date +%F).dump
# Compose prefixes volumes with the project name (the checkout's directory name by default).
P=$(docker compose config --format json | python3 -c 'import json,sys;print(json.load(sys.stdin)["name"])')
# Temporal state: stop temporal briefly for a consistent copy of the SQLite file.
docker compose stop temporal && docker run --rm -v "${P}_temporal_data":/d -v "$PWD":/b busybox \
  tar czf /b/temporal-$(date +%F).tgz -C /d . && docker compose start temporal
# WordPress field backups written before every change: volume wordpress_backups.
docker run --rm -v "${P}_wordpress_backups":/d -v "$PWD":/b busybox tar czf /b/wp-backups-$(date +%F).tgz -C /d .
```

Restore a ledger dump with
`pg_restore -U postgres -d hermes_control_plane --clean`. Restore tests belong in the release
checklist.

## 7. Incidents

| Symptom | First action |
|---|---|
| Unexpected edits | `PUT /v1/controls/kill-switch` paused=true, then inspect `GET /v1/writes` |
| `/readyz` 503 | `docker compose ps`, then the failing dependency's logs |
| Migration refused ("changed after it was applied") | An applied file was edited: restore it and add a new numbered migration |
| Workflow task failures with NondeterminismError | A workflow change shipped without `workflow.patched`: roll back the image (ROLLBACK.md) |
| `BUDGET_EXHAUSTED` notes | Daily model cap reached; raise `MODEL_DAILY_BUDGET_USD` deliberately or wait for the UTC day |
| `NO_EVIDENCE` notes | All evidence connectors failed or are unconfigured; see the run's connector errors |
