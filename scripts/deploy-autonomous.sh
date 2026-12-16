#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="${ENV_FILE:-.env}"
API_URL="${API_URL:-http://127.0.0.1:8080}"

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

command -v docker >/dev/null 2>&1 || fail "docker is required"
command -v curl >/dev/null 2>&1 || fail "curl is required"
[[ -f "$ENV_FILE" ]] || fail "environment file not found: $ENV_FILE"

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

[[ -n "${TEMPORAL_DB_PASSWORD:-}" ]] \
  || fail "TEMPORAL_DB_PASSWORD is required in $ENV_FILE (Temporal's PostgreSQL role; RUNBOOK section 2)"

# Credential isolation (names only): STRICT_CREDENTIAL_ISOLATION=1 refuses to deploy when a
# worker secret would reach the API process or the reverse (RUNBOOK, "Credential isolation").
python3 scripts/check_credential_isolation.py "$(dirname "$ENV_FILE")" \
  ${STRICT_CREDENTIAL_ISOLATION:+--strict} \
  || fail "credential isolation check failed; move the listed secrets"

MODE="${AUTONOMOUS_GROWTH_MODE:-READ_ONLY}"
ENABLED="${AUTONOMOUS_GROWTH_ENABLED:-false}"

case "$MODE" in
  READ_ONLY|DRAFT|STAGING|PRODUCTION_APPROVED) ;;
  *) fail "invalid AUTONOMOUS_GROWTH_MODE=$MODE" ;;
esac

if [[ "$MODE" != "READ_ONLY" && -z "${WORDPRESS_SITES_JSON:-}" ]]; then
  fail "WORDPRESS_SITES_JSON is required for $MODE"
fi
if [[ "$MODE" == "PRODUCTION_APPROVED" && "${ALLOW_PRODUCTION_WRITES:-false}" != "true" ]]; then
  fail "PRODUCTION_APPROVED requires ALLOW_PRODUCTION_WRITES=true"
fi

printf 'Validating compose configuration...\n'
docker compose --env-file "$ENV_FILE" config --quiet

printf 'Building control-plane application images...\n'
docker compose --env-file "$ENV_FILE" build api

printf 'Starting data services...\n'
docker compose --env-file "$ENV_FILE" up -d --wait postgres temporal

printf 'Applying managed database migrations (checksummed, advisory-locked)...\n'
docker compose --env-file "$ENV_FILE" run --rm migrate \
  || fail "database migration failed; application services were not restarted"

printf 'Starting core control-plane services...\n'
docker compose --env-file "$ENV_FILE" up -d api worker

printf 'Repairing rollback backup volume ownership...\n'
# One-off root step: app services drop all capabilities, so grant only what chown needs here.
docker compose --env-file "$ENV_FILE" run --rm --no-deps --user 0 \
  --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER worker \
  sh -c 'mkdir -p /var/lib/ahcp/backups && chown -R 10001:10001 /var/lib/ahcp/backups'

printf 'Waiting for API health...\n'
for _ in $(seq 1 45); do
  if curl -fsS "$API_URL/healthz" >/tmp/ahcp-health.json; then
    break
  fi
  sleep 2
done
curl -fsS "$API_URL/healthz" >/tmp/ahcp-health.json || fail "API health check failed"
curl -fsS "$API_URL/readyz" >/tmp/ahcp-ready.json || fail "API readiness check failed"

printf 'Verifying worker runtime...\n'
WORKER_ID="$(docker compose --env-file "$ENV_FILE" ps -q worker)"
[[ -n "$WORKER_ID" ]] || fail "worker is not running"

if [[ -n "${GSC_SERVICE_ACCOUNT_FILE:-}" ]]; then
  docker compose --env-file "$ENV_FILE" exec -T worker \
    test -r "$GSC_SERVICE_ACCOUNT_FILE" || fail "worker cannot read GSC credential"
fi

docker compose --env-file "$ENV_FILE" exec -T worker \
  sh -c 'touch /var/lib/ahcp/backups/.acceptance-test && rm /var/lib/ahcp/backups/.acceptance-test' \
  || fail "worker cannot write rollback backup volume"

printf 'Running structured-output provider acceptance...\n'
docker compose --env-file "$ENV_FILE" exec -T worker \
  ahcp-provider-smoke --mode "$MODE" || fail "provider acceptance failed"

printf 'Starting freshly rebuilt autonomous scheduler after acceptance gates...\n'
docker compose --env-file "$ENV_FILE" up -d --force-recreate scheduler
SCHEDULER_ID="$(docker compose --env-file "$ENV_FILE" ps -q scheduler)"
[[ -n "$SCHEDULER_ID" ]] || fail "scheduler is not running"

printf 'Verifying scheduler runtime reconciles Temporal Schedules (overlap SKIP)...\n'
docker compose --env-file "$ENV_FILE" exec -T scheduler python - <<'PY' \
  || fail "scheduler runtime does not contain the Temporal Schedules implementation"
import inspect
import alexios_hermes_control_plane.autonomous_scheduler as scheduler

source = inspect.getsource(scheduler)
required = ("ScheduleOverlapPolicy.SKIP", "def ensure_schedules", "fail closed")
if not all(marker in source for marker in required):
    raise SystemExit(1)
PY

if [[ "$ENABLED" == "true" ]]; then
  printf 'Verifying autonomous workflow satisfaction...\n'
  verified=false
  for _ in $(seq 1 30); do
    SCHEDULER_ID="$(docker compose --env-file "$ENV_FILE" ps -q scheduler)"
    [[ -n "$SCHEDULER_ID" ]] || fail "scheduler exited before workflow verification"
    if docker compose --env-file "$ENV_FILE" logs --no-color scheduler 2>&1 \
      | grep -q 'autonomous growth schedule ensured schedule_id=autonomous-growth action=.* paused=false'; then
      verified=true
      break
    fi
    sleep 2
  done
  [[ "$verified" == "true" ]] || {
    docker compose --env-file "$ENV_FILE" logs --tail=120 scheduler >&2 || true
    fail "scheduler did not confirm an unpaused autonomous-growth schedule within 60 seconds"
  }
fi

docker compose --env-file "$ENV_FILE" ps worker scheduler

printf '\nAUTONOMOUS CONTROL PLANE DEPLOYED\n'
printf 'enabled=%s mode=%s production_writes=%s\n' \
  "$ENABLED" "$MODE" "${ALLOW_PRODUCTION_WRITES:-false}"
printf 'No manual portfolio POST is required when AUTONOMOUS_GROWTH_ENABLED=true.\n'
