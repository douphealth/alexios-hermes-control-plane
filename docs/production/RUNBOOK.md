# Operations runbook

Everything here runs on the VPS from the repository checkout. Commands assume `ENV_FILE=.env`.
Production writes stay **off** (`ALLOW_PRODUCTION_WRITES=false`) until the owner approves the
safety acceptance in `LEDGER.md`.

## 1. Topology

| Service | Image | State | Health |
|---|---|---|---|
| postgres | `pgvector/pgvector:1.0.0-pg16` | volume `postgres_data` | `pg_isready` |
| temporal-db-role | `pgvector/pgvector:1.0.0-pg16` | one-shot: role `temporal` (LOGIN, CREATEDB, no superuser), password from `TEMPORAL_DB_PASSWORD` | exit 0 |
| temporal-schema | `temporalio/admin-tools:1.32.3` | one-shot: `temporal-sql-tool` creates databases `temporal`, `temporal_visibility` and applies their schema | exit 0 |
| temporal | `temporalio/server:1.32.3` | PostgreSQL databases `temporal`, `temporal_visibility` (on `postgres`) | `GET :7243/api/v1/cluster-info` (503 while PostgreSQL is unreachable) |
| temporal-namespace | `temporalio/admin-tools:1.32.3` | one-shot: namespace `default` | exit 0 |
| temporal-admin (profile `tools`) | `temporalio/admin-tools:1.32.3` | none | operator CLI: `docker compose run --rm temporal-admin temporal ...` |
| temporal-legacy, worker-legacy (profile `legacy-temporal`) | `temporalio/temporal:1.10.2` (`start-dev`, SQLite), app image | volume `temporal_data` | drain only (section 8) |
| migrate | `ahcp:${AHCP_IMAGE_TAG}` | one-shot `ahcp-migrate` | exit 0 |
| api | same image | none | `GET /healthz` (process), `GET /readyz` (DB + Temporal) |
| worker | same image | volume `wordpress_backups` | logs |
| scheduler | same image | Temporal Schedules | log `schedule ensured ... paused=` |

The api, worker and scheduler start only after `migrate` and `temporal-namespace` exit 0; the
server starts only after `temporal-schema` exits 0. The Temporal one-shots are idempotent and re-run
on every `up`. App containers run as uid 10001 and the PostgreSQL-backed Temporal containers as
non-root users, all with `no-new-privileges` and every Linux capability dropped. Logs are rotated json-file logs
(10 MB x 5 per service).

## 2. Configuration (.env, .env.worker, .env.api)

Never commit any env file. Only set what you use; a missing credential disables only its
integration (`GET /v1/integrations/health` shows what a real probe verified).

**Credential isolation.** `.env` is loaded by every service; `.env.worker` only by the worker and
scheduler; `.env.api` only by the API. Put WordPress application passwords
(`WORDPRESS_*_SITES_JSON`), model keys (`OPENAI_API_KEY`, `GLM_*`, `DEEPSEEK_API_KEY`),
`AXIOM_CC_TOKEN`, `INDEX_ENGINE_READ_TOKEN` and `COORDINATION_TOKEN` in `.env.worker`;
`API_TOKENS_JSON` and `TELEGRAM_WEBHOOK_SECRET` in `.env.api`. Check (names only, never values):
`python3 scripts/check_credential_isolation.py . --strict`. Deploy scripts run it and refuse with
`STRICT_CREDENTIAL_ISOLATION=1`. The API process then cannot read a WordPress password or a model
key even if it is compromised.

| Variable | Purpose |
|---|---|
| `DATABASE_URL`, `POSTGRES_PASSWORD` | Ledger database; the password must match the one the volume was created with |
| `TEMPORAL_ADDRESS` | `temporal:7233` inside Compose |
| `TEMPORAL_DB_PASSWORD` | **Required**; Compose refuses to run without it. Password of Temporal's PostgreSQL role `temporal`, re-applied to the role on every `up`: to rotate, change it here and run `docker compose --env-file .env up -d --wait temporal` |
| `TEMPORAL_NAMESPACE_RETENTION` | Closed-workflow retention of namespace `default`, applied only when the namespace is created (default `168h`) |
| `API_TOKENS_JSON` | `[{"name","sha256","scopes"}]`. Store SHA-256 hashes only. Scopes: `runs:read`, `runs:write`, `feedback:write`, `controls:read`, `controls:write`. Unset: every `/v1` route answers 503 |
| `API_RATE_LIMIT_PER_MINUTE`, `API_TRUSTED_PROXIES` | Per-principal limit; proxies whose `X-Forwarded-For` is trusted |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_ALLOWED_USER_IDS` | Telegram needs all three |
| `AUTONOMOUS_NOTIFICATION_CHAT_ID` | Chat that receives cycle summaries and the daily digest |
| `DAILY_DIGEST_ENABLED`, `DAILY_DIGEST_HOUR_UTC`, `CONSOLE_PUBLIC_URL` | Daily Telegram digest (section 4); off by default, sent at 06:00 UTC unless set; console link omitted when the URL is unset |
| `GSC_SERVICE_ACCOUNT_FILE`, `GSC_FINAL_LAG_DAYS` | Search Console evidence; windows end `lag` days ago (final data only) |
| `INDEX_ENGINE_URL`, `INDEX_ENGINE_READ_TOKEN` | Index Engine read-only evidence (the GET-only `READ_TOKEN`, never `ENGINE_TOKEN`) |
| `MODEL_PRICING_JSON`, `MODEL_DAILY_BUDGET_USD` | Cost accounting and a daily cap (the cap requires prices). Per model `input_per_mtok`, `output_per_mtok` and optionally `cached_input_per_mtok` for input the provider served from its prompt cache (default: the input price). The console's inference card and `model_spend` in `/v1/console/summary` show the cached share of input tokens over calls whose provider reported it |
| `ANALYSIS_REUSE_MAX_AGE_HOURS` | Reuse an identical earlier analysis (default 20; 0 disables) |
| `ANALYSIS_MATERIALITY_MAX_AGE_HOURS`, `ANALYSIS_PER_SITE_ENABLED` | Reuse an analysis whose evidence changed only immaterially (default 72; 0 disables), and re-analyse only the sites whose own evidence changed, carrying the other sites' findings forward (default false: it cut context 43.5% but added 33% model calls in the replay, BENCHMARKS.md; when on, the run's `site_analysis` and notes say which) |
| `AUTONOMOUS_GROWTH_ENABLED`, `AUTONOMOUS_GROWTH_MODE`, `AUTONOMOUS_GROWTH_INTERVAL_HOURS`, `AUTONOMOUS_MEASUREMENT_HOUR_UTC` | Schedules. Disabled or unsafe settings pause them |
| `WORDPRESS_SITES_JSON`, `WORDPRESS_STAGING_SITES_JSON` | Production and staging registries (staging hosts must differ from public hosts) |
| `ALLOW_PRODUCTION_WRITES` | Hard gate. Production writes also need a per-site authorization (section 5) |
| `OWNERSHIP_ENFORCED` | Default `true`. A production write is refused when the ownership contract gives its scope to another engine (`OWNED_BY:<engine>:<scope>`; TITLE and CONTENT are scope `content`, the AEO Engine's in contract v3) or cannot be read (`OWNERSHIP_UNKNOWN:<why>`). Section 4, "Ownership". `false` turns off only this check |
| `HOLDOUT_FRACTION` | Default `0.2`: share of newly detected opportunities held out for measurement (`0` to `1`; `0` draws no new holdouts) |
| `LEARNING_CALIBRATION_ENABLED` | Default `true`: matched-control calibration adjusts pathway priorities. `false` keeps the priors; the daily learning run still computes and reports |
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
records them; later runs print `none pending`. `up ... temporal` runs `temporal-db-role` and
`temporal-schema` first; `up ... api worker scheduler` runs `temporal-namespace` first.

Upgrading Temporal: change the `temporalio/server` and `temporalio/admin-tools` tags together, one
minor version at a time (1.32 -> 1.33, never skipping one). `temporal-schema` applies the new
schema before the new server starts. `NUM_HISTORY_SHARDS` (4) can never change after the first
start. The first deploy of this topology over the SQLite server is a cutover: section 8.

## 4. Verify

```bash
curl -fsS http://127.0.0.1:8080/readyz                    # {"status":"ready","database":true,"temporal":true}
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/capabilities
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/console/summary
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/system/status    # runs, writes and model calls in flight, kill switch
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/integrations/health  # last probe result per integration
docker compose run --rm scheduler ahcp-probe-integrations   # real read-only probe of every integration
docker compose run --rm temporal-admin temporal schedule list
docker compose exec -T temporal wget -qO- http://127.0.0.1:7243/api/v1/cluster-info  # "persistenceStore":"postgres12"
docker compose logs --since 10m scheduler | grep 'schedule ensured'
```

Operator console: `http://<host>:8080/console`. Sign in with an API token; the session cookie is
HttpOnly, SameSite=Strict, bound to that token (rotating the token ends it) and every change needs the
CSRF header the page sends. Daily check (under a minute): Command Center shows blockers, what is
running, pending approvals, top missions, verified results, model spend and integration health.
`GET /v1/capabilities` reflects configuration only; health is VERIFIED only after a real read-only
probe (`ahcp-probe-integrations`, also run by the scheduler every 30 minutes).

### Daily digest (Telegram)

One message per UTC day with the same ledger values as the console: blockers (count and top 2),
what is running, approvals waiting, the top 3 missions, results verified in the last 24 h
(measured windows with OK status only), model spend today against the budget (USD only when every
charged call was priced, tokens otherwise) and FAILED/DEGRADED integrations, plus a link to the
console. A value that cannot be read says "unavailable"; nothing is estimated. It is read-only and
independent of `AUTONOMOUS_GROWTH_ENABLED` and the kill switch.

To turn it on, set in `.env` (the worker sends it, the scheduler owns its schedule):

```bash
DAILY_DIGEST_ENABLED=true
DAILY_DIGEST_HOUR_UTC=6                            # 0-23, default 6
CONSOLE_PUBLIC_URL=https://<host>/console          # optional; no link when unset
# Needs TELEGRAM_BOT_TOKEN and AUTONOMOUS_NOTIFICATION_CHAT_ID. A private chat (positive id) must
# also be listed in TELEGRAM_ALLOWED_USER_IDS; a group chat (negative id) is sent as configured.
```

```bash
docker compose --env-file .env run --rm migrate             # 013_digest_log.sql
docker compose --env-file .env up -d worker scheduler
docker compose logs scheduler | grep 'digest schedule ensured'   # schedule_id=daily-digest ... paused=false
docker compose run --rm temporal-admin temporal schedule trigger --schedule-id daily-digest  # send today's now
docker compose exec -T postgres psql -U postgres hermes_control_plane \
  -c "SELECT digest_day, chat_id, status, detail FROM digest_log ORDER BY digest_day DESC LIMIT 5"
```

While it is off, or Telegram has no bot token or no allowlisted chat, the `daily-digest` schedule
stays paused with the reason in its note (`paused=DAILY_DIGEST_ENABLED=false` in the log) and a
manual trigger sends nothing. `digest_log` keeps it to at most one digest per UTC day per chat:
a second trigger the same day is skipped. `SENT` is delivered; a send Telegram refused is
released and retried (up to 3 attempts); `UNKNOWN` (timeout after the request left) and a stale
`SENDING` row are never re-sent that day, so a lost digest is possible but a duplicate is not. To
send again on purpose, delete that day's row first. To turn it off, set
`DAILY_DIGEST_ENABLED=false` and `up -d scheduler`: the schedule is paused, its history kept.

Learning (`GET /v1/learning`, console "Results & Learning"): execution (did the change land and
hold?) is reported apart from impact; how to read the rest is in "Reading the learning report"
below.

### Reading the learning report

`GET /v1/learning` returns cached rows only (nothing is recomputed per request):

| Section | What it is | Controlled for |
|---|---|---|
| `execution` | Hermes' writes by type and site: validated, rolled back | n/a |
| `impact` | Pre/post on the URL Hermes changed: 7/14/28 days vs the same-length window before (daily GSC) | nothing: site-wide trends, seasonality and core updates are inside the number |
| `by_model_prompt` | Hermes' writes by implementer model and analysis prompt version ("not recorded" where the ledger has none), with the 28-day pre/post click change | nothing (as `impact`) |
| `did` | Latest matched-control difference-in-differences run (services/causal.py) over every engine's edits | level differences between pages; shocks shared with matched same-site pages |
| `calibration` | Per engine x kind and per opportunity code: n, clicks/week effect, interval, multiplier | as `did` |

How `did` is computed (the full text is `did.method`): weekly Search Console page data from ACE's
export (`data/gsc/<site>/page_weekly.csv`; the data is weekly, so the edit's own week is dropped
and every window is in whole Monday-start weeks). One edit is engine + site + canonical URL + kind
+ day. Pre = the 4 complete weeks before the edit week; post = the 1, 2 or 4 complete weeks after
it, each judged on its own. An edit is analysed only with a clean window (no other edit by any
engine on the URL from pre start to post end) and at least one control: up to 5 same-site pages
that no engine edited in that window, nearest on log baseline clicks and impressions (each within
0.7, about 2x) and in the same position bucket. Effect = (treated post - pre) - mean(controls
post - pre) per week, for clicks, impressions, CTR (pp) and position (negative = up).

Reading a row:
- `n` is the number of analysed edits; fewer than 5 is `INSUFFICIENT_DATA` and shows no number.
- `[low, high]` is a 90% Student-t interval; `IMPROVED`/`WORSENED` only when it excludes zero.
  Intervals assume independent edits; controls are reused across edits, so they may be too narrow.
- `baseline_clicks_per_week` is the treated pages' pre level: an effect of +0.01 on a baseline of
  0.02 is not a business result.
- `did.coverage` says how many edits were found and, per window, how many were analysable and why
  the rest were excluded (`not_in_export`: the URL never had an impression in the export, or is a
  URL variant; `post_not_yet_observed`: wait; `overlapping_edit`; `no_controls`;
  `pre_before_export_start`; `weeks_missing`: a week with no export rows is missing, never zero;
  `rolled_back`: a Hermes change that was undone only makes its page ineligible as a control).
- `did.status` PARTIAL: an engine's edit log could not be read, so a "control" may have been
  edited unseen; the calibration was left as it was. `last_attempt` shows a later failure.
- `did.holdouts`: held-out vs dispatched opportunities by assignment, contaminated holdouts (edited
  anyway) excluded and counted. "holdouts not available" until migration 014 adds
  `opportunities.holdout`.

Not controlled for: which pages the engines chose to edit (observational: selection on an expected
change is possible), shocks specific to the edited page, edits the logs do not show (before an
engine's first published record, e.g. ACE's ledger starts 2026-11-26, or made by people) and
spill-over between pages. Treat a verdict as an association with a control, not proof.

Calibration of pathway priorities: per opportunity code, the longest window with a multiplier;
multiplier = 1 + effect/baseline, shrunk toward 1 by n/(n+20), bounded 0.5-2.0, only with n >= 5
and a baseline of at least 1 click/week; otherwise the prior stands. Detection records it in each
opportunity's `observed.calibration` (with `prior_priority`, `applied` and the reason when not
applied); MONETIZATION is never adjusted (its outcome is Amazon clicks).

Schedule: the scheduler checks hourly and computes when the last OK run is 20 hours old (a failed
or PARTIAL run is retried after an hour), as a background task bounded to 10 minutes. By hand:

```bash
docker compose run --rm scheduler ahcp-learning-refresh             # compute and store now
docker compose run --rm scheduler ahcp-learning-refresh --dry-run   # live sources, print, store nothing
docker compose logs --since 25h scheduler | grep 'learning refresh'
```

### Ownership, dispatch and holdouts

Hermes plans and measures; the engine that owns a scope in the ownership contract
(`contracts/ownership.yaml` in `AEO_ENGINE_REPO`) does the work. Hermes writes nothing to another
engine or repository: routing and completion are rows in `opportunities` and `opportunity_events`
(actor `dispatch`). Each opportunity records its `scope` and `owner_engine` (empty when the
contract was not readable or the scope has no single owner; filled in on a later run).

After an analysis run records its detections, it routes AUTHORIZED opportunities whose owner is
another engine (highest priority first, at most 100 per run, never a holdout) and checks the
owners' edit logs. Bounded (contract read 5 s, completion 10 s); a failure shows only as
`"dispatch": {"error": "<type>"}` in the `opportunities` result of the `ledger_prepare_analysis`
activity (worker log `opportunity dispatch failed`) and never loses the detections.

| `dispatch_state` | Meaning | What happens next |
|---|---|---|
| `NOT_DISPATCHED` | Not handed over: not authorized yet, or the owner is unknown | Handed over at the first analysis run after authorization |
| `DISPATCHED` | An AEO Engine queue row (`data/actions.json`) on the same canonical page with the same scope, or the row the opportunity was raised from. `dispatch_ref` is `aeo:data/actions.json#<id>` (the engine has no per-item link) | The AEO Engine does it (auto) or asks its owner (owner rows) |
| `NEEDS_OWNER_ACTION` | No matching queue row: ACE and the Index Engine publish no queue Hermes reads, or the AEO Engine has not queued it. The instruction (title, page, acceptance criteria) is the latest note in the opportunity's History | Pass it to the owner engine. Re-checked every run; becomes `DISPATCHED` when the engine queues it |
| `COMPLETED_BY_OWNER` | The owner's edit log shows an edit on the same page in the same scope (an edit kind the contract does not map, e.g. ACE's, counts when it is compatible with the scope: `affiliate_link_added` for `affiliate_links`) on or after the authorization day. State `VALIDATED`; `completed_ref` names the edit | MEASURING and LEARNED as for any validated opportunity |
| `HELD_OUT` | Drawn into the measurement holdout | Never authorized or handed over |

Holdouts: at first detection a share `HOLDOUT_FRACTION` of new opportunities is drawn from a salted
hash of site, canonical URL and code (deterministic; never redrawn, also not when the fraction
changes). Each draw is an `opportunity_events` note (actor `holdout`). A holdout is excluded from
approvals and missions, the console shows no Authorize button for it,
`POST /v1/opportunities/{id}/decision` with `AUTHORIZED` answers 409, and the database refuses the
state change (CHECK `opportunities_holdout_never_acted_on`). Rejecting it is allowed.

Hermes's own production writes follow the contract (`OWNERSHIP_ENFORCED`). Before every
`PRODUCTION_APPROVED` write the contract is read from GitHub (not from stored evidence; cached up
to 10 minutes per process). TITLE (the post title) and CONTENT (the post body) are scope `content`.
If another engine owns it the write is not made (`NOT_APPLIED`, detail `OWNED_BY:<engine>:content`)
and the autonomous cycle skips such candidates before reserving them; if the contract cannot be
read, has an unknown version or several owners for the scope, the write is refused too
(`OWNERSHIP_UNKNOWN:<why>`). Staging writes (`STAGING`, staging acceptance) are not checked.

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
# Temporal state (histories, schedules, visibility): its two databases on the same server.
docker compose exec -T postgres pg_dump -U postgres -Fc temporal > temporal-$(date +%F).dump
docker compose exec -T postgres pg_dump -U postgres -Fc temporal_visibility > temporal-visibility-$(date +%F).dump
# Compose prefixes volumes with the project name (the checkout's directory name by default).
P=$(docker compose config --format json | python3 -c 'import json,sys;print(json.load(sys.stdin)["name"])')
# Legacy SQLite Temporal state (volume temporal_data), until it is retired (section 8). Nothing may
# mount it while copying: before the cutover stop `temporal`, afterwards `temporal-legacy`.
docker run --rm -v "${P}_temporal_data":/d:ro -v "$PWD":/b busybox \
  tar czf /b/temporal-sqlite-$(date +%F).tgz -C /d .
# WordPress field backups written before every change: volume wordpress_backups.
docker run --rm -v "${P}_wordpress_backups":/d -v "$PWD":/b busybox tar czf /b/wp-backups-$(date +%F).tgz -C /d .
```

Restore a ledger dump with
`pg_restore -U postgres -d hermes_control_plane --clean`. Restore the two Temporal dumps together,
from the same backup run, with `temporal` stopped.

Restore drill (run it after changing the backup commands, and at least monthly on a disposable
server): `python scripts/backup_restore_check.py <server dsn>` dumps a fixture ledger with
`pg_dump -Fc`, restores it into an empty database, runs `ahcp-migrate` (must report none pending)
and compares every table's row count and content digest. CI runs it on every push.

Worker restarts: on SIGTERM (`docker compose up -d`, `docker compose stop`) the worker stops polling
and lets in-flight activities finish for `WORKER_SHUTDOWN_GRACE_SECONDS` (default 60; compose waits
90 s), so a model call or write in progress reports its result instead of being retried after its
timeout. Activities still running at the deadline are cancelled and retried by the next worker.

## 7. Incidents

| Symptom | First action |
|---|---|
| Unexpected edits | `PUT /v1/controls/kill-switch` paused=true, then inspect `GET /v1/writes` |
| `/readyz` 503 | `docker compose ps`, then the failing dependency's logs |
| Migration refused ("changed after it was applied") | An applied file was edited: restore it and add a new numbered migration |
| Workflow task failures with NondeterminismError | A workflow change shipped without `workflow.patched`: roll back the image (ROLLBACK.md) |
| `BUDGET_EXHAUSTED` notes | Daily model cap reached; raise `MODEL_DAILY_BUDGET_USD` deliberately or wait for the UTC day |
| `NO_EVIDENCE` notes | All evidence connectors failed or are unconfigured; see the run's connector errors |
| `temporal-db-role` exits 1 | `POSTGRES_PASSWORD` does not match the one the volume was created with |
| No daily digest | `docker compose logs scheduler \| grep 'digest schedule ensured'` shows the pause reason; `digest_log` shows `UNKNOWN`/`SENDING` rows (not re-sent that day); `docker compose logs worker \| grep digest` |
| Integration FAILED/DEGRADED on the console | `docker compose run --rm scheduler ahcp-probe-integrations`; the error names the HTTP status, never the credential |
| Credential exposed (in a repo, log or chat) | Revoke it at the provider first (WordPress: Users → Profile → Application Passwords → Revoke), issue a new one, put it in `.env.worker` (never `.env`), `docker compose up -d worker scheduler`, run the probe; then remove the copy from the source and ask the repository owner about a history purge |
| Learning `did` NOT_COMPUTED or `last_attempt` FAILED | `docker compose logs scheduler \| grep 'learning refresh'`; `ahcp-learning-refresh --dry-run` shows which source fails; the previous calibration stays in force |
| `OWNED_BY:aeo:content` on production writes | Expected under contract v3: the AEO Engine owns post content. Authorize the opportunity instead; it is handed to the AEO Engine (section 4, "Ownership") |
| `OWNERSHIP_UNKNOWN:<why>` on production writes | The contract was not readable (`HTTP_404`, `READ_FAILED_*`) or not understood: check `AEO_ENGINE_REPO` and `COORDINATION_TOKEN`. Writes stay refused until it reads |
| Opportunities stay `NEEDS_OWNER_ACTION` | Pass the History instruction to the owner engine; completion is read from its edit log, nothing is sent to it |
| `temporal` unhealthy | `docker compose logs temporal-schema temporal`; 503 from the healthcheck means PostgreSQL is unreachable |

## 8. Temporal cutover (SQLite → PostgreSQL)

The first deploy of this topology replaces the SQLite dev server (`temporalio/temporal`
`start-dev`, volume `temporal_data`) with `temporalio/server` on PostgreSQL.

**Workflow histories, schedules and visibility records are NOT migrated between persistence
stores.** Temporal has no supported tool for that; the new server starts empty. Draining is the
supported path: everything open on the SQLite server finishes there, then the switch happens and
the scheduler re-creates the two schedules on the new server. The ledger database
(`hermes_control_plane`) is not touched. Closed histories stay readable on the SQLite volume
through `temporal-legacy`. An interval boundary that passes while the schedules are paused is
skipped, not caught up (step 7 shows how to start a cycle by hand). Temporal's own workflow-id
deduplication starts empty; the API's `api_idempotency` table still answers repeated POSTs.

1. **Prepare** (no downtime). Only files change; running containers are untouched.

   ```bash
   git fetch origin && git checkout <release-commit>
   echo "TEMPORAL_DB_PASSWORD=$(openssl rand -hex 24)" >> .env
   docker compose --env-file .env config --quiet
   docker compose exec -T postgres pg_dump -U postgres -Fc hermes_control_plane > ahcp-$(date +%F).dump
   docker compose --env-file .env build api && docker tag ahcp:local ahcp:$(git rev-parse --short HEAD)
   ```

   Do not run `docker compose up` before step 4: it would replace the running SQLite server.
   Until then `temporal` is still the old dev-server container, which has the `temporal` CLI.

2. **Pause the schedules** on the SQLite server. Set `AUTONOMOUS_GROWTH_ENABLED=false` in `.env`
   first, so no later scheduler start unpauses them.

   ```bash
   docker compose stop scheduler
   for s in autonomous-growth autonomous-measurement; do
     docker compose exec -T temporal temporal schedule toggle --pause --schedule-id "$s" \
       --reason "temporal cutover" --address localhost:7233
   done
   ```

3. **Drain.** The running worker finishes in-flight runs. Repeat until `RESULT: DRAINED` (exit 0):

   ```bash
   docker compose exec -T worker python - --require-paused-schedules < scripts/temporal_drain_check.py
   ```

   It prints the open executions by workflow type (with ids) and every schedule with `paused=`.
   Exit 1 means work is still open or a schedule is unpaused; exit 2 means the server could not be
   queried. A run that cannot finish must be terminated deliberately
   (`docker compose exec -T temporal temporal workflow terminate --workflow-id <id> --reason
   "temporal cutover" --address localhost:7233`), then its writes reconciled (section 5).
   `--allow-type <WorkflowType>` exempts a type only when abandoning its open runs is acceptable;
   those runs can still be finished later (below).

4. **Stop the SQLite server and the app, back up SQLite, start the new server.** `up` runs
   `temporal-db-role` and `temporal-schema` before the server; both are idempotent.

   ```bash
   docker compose stop scheduler api worker temporal
   P=$(docker compose config --format json | python3 -c 'import json,sys;print(json.load(sys.stdin)["name"])')
   docker run --rm -v "${P}_temporal_data":/d:ro -v "$PWD":/b busybox \
     tar czf /b/temporal-sqlite-$(date +%F).tgz -C /d .
   docker compose --env-file .env up -d --wait postgres temporal
   docker compose logs temporal-db-role temporal-schema | grep -E 'temporal role ready|schema up to date'
   docker compose exec -T temporal wget -qO- http://127.0.0.1:7243/api/v1/cluster-info   # postgres12
   ```

5. **Start the worker and API.** `temporal-namespace` creates namespace `default` first.

   ```bash
   docker compose --env-file .env run --rm migrate
   docker compose --env-file .env up -d api worker
   docker compose logs temporal-namespace          # "namespace default: created" then "serving"
   ```

6. **Re-create the schedules.** `autonomous_scheduler.ensure_schedules` is idempotent: it creates
   missing schedules and updates them only when the configuration changes.

   ```bash
   docker compose --env-file .env up -d scheduler
   docker compose logs scheduler | grep 'schedule ensured'    # action=created paused=AUTONOMOUS_GROWTH_ENABLED=false
   # Set AUTONOMOUS_GROWTH_ENABLED back to its previous value (true) in .env, then:
   docker compose --env-file .env up -d scheduler
   docker compose logs scheduler | grep 'schedule ensured'    # action=updated paused=false
   ```

   Steps 4-6 are also what `scripts/deploy-autonomous.sh` does, once the drain has passed and
   `AUTONOMOUS_GROWTH_ENABLED` is restored.

7. **Verify.**

   ```bash
   curl -fsS http://127.0.0.1:8080/readyz                     # "temporal":true
   docker compose run --rm temporal-admin temporal operator namespace describe --namespace default
   docker compose run --rm temporal-admin temporal schedule list
   docker compose exec -T worker python - < scripts/temporal_drain_check.py   # new server's view
   # Optional, if an interval boundary was skipped while paused:
   docker compose run --rm temporal-admin temporal schedule trigger --schedule-id autonomous-growth
   ```

**Finishing leftovers on SQLite later** (drain skipped, `--allow-type` used, or a rollback
decision pending). The legacy server serves on `127.0.0.1:17233` (UI `127.0.0.1:8233`) and
`worker-legacy` is the app worker pointed at it. Never start `temporal-legacy` while any
container of the previous release still mounts `temporal_data`.

```bash
docker compose --profile legacy-temporal up -d --wait temporal-legacy
docker compose exec -T worker python - --address temporal-legacy:7233 --require-paused-schedules \
  < scripts/temporal_drain_check.py
# If a schedule shows paused=false, pause it before starting the worker:
docker compose exec -T temporal-legacy temporal schedule toggle --pause \
  --schedule-id <id> --reason "temporal cutover" --address localhost:7233
docker compose --profile legacy-temporal up -d worker-legacy
# Repeat the drain check until RESULT: DRAINED, then:
docker compose --profile legacy-temporal rm -sf worker-legacy temporal-legacy
```

The smoke test `PYTHON=.venv/bin/python bash scripts/smoke_temporal_postgres.sh` proves on any
Docker host (its own Compose project, `down -v` at the end) that histories survive a restart of
both `temporal` and `postgres` and that the schema and namespace jobs are idempotent. Retire the
SQLite volume (back it up, then `docker volume rm "${P}_temporal_data"`) only once a rollback to
SQLite is no longer wanted; ROLLBACK.md section 6 needs it.
