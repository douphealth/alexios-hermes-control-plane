#!/usr/bin/env bash
# Live local smoke for Temporal on PostgreSQL as defined in docker-compose.yml. Deploys nothing.
#
#   PYTHON=.venv/bin/python bash scripts/smoke_temporal_postgres.sh
#
# Brings up postgres -> temporal-db-role -> temporal-schema -> temporal -> temporal-namespace in its
# own compose project, starts a workflow from the host Python (a tiny inline worker runs its first
# activity, then the workflow waits for a signal), stops and starts BOTH the temporal and postgres
# containers at once, shows the same history is still there and that the workflow completes, then
# re-runs the schema and namespace jobs to prove they are idempotent. Always ends with `down -v`.
#
# Needs: docker compose, and a Python with temporalio (PYTHON, default python3).
# Uses throwaway passwords and publishes Temporal only on 127.0.0.1:$SMOKE_TEMPORAL_PORT.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT="${SMOKE_PROJECT:-ahcptemporal}"
PORT="${SMOKE_TEMPORAL_PORT:-47233}"
PYTHON="${PYTHON:-python3}"
ADDRESS="127.0.0.1:${PORT}"
WORKFLOW_ID="smoke-pg-$(date +%s)"
WORK="$(mktemp -d)"

step() { printf '\n=== %s\n' "$*"; }
fail() {
  printf 'SMOKE FAILED: %s\n' "$*" >&2
  exit 1
}
dc() {
  docker compose -p "$PROJECT" --project-directory "$ROOT" --env-file "$WORK/smoke.env" \
    -f "$ROOT/docker-compose.yml" -f "$WORK/override.yml" "$@"
}
teardown() {
  local rc=$?
  step "Tear down (down -v)"
  dc down -v --remove-orphans 2>&1 | grep -E 'Removed|Error' || true
  rm -rf "$WORK"
  exit "$rc"
}
container() { dc ps -a -q "$1"; }
started_at() { docker inspect -f '{{.State.StartedAt}}' "$1"; }
wait_healthy() {
  local id=$1 status=""
  for _ in $(seq 1 90); do
    status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$id")"
    [[ "$status" == healthy ]] && return 0
    sleep 2
  done
  fail "container $id not healthy (last: $status)"
}
quiet_tool_logs() { grep -vE 'DEBUG|^ ?Container ' || true; }

command -v docker >/dev/null || fail "docker is required"
"$PYTHON" -c 'import temporalio' 2>/dev/null || fail "$PYTHON cannot import temporalio (set PYTHON)"
[[ -z "$(docker compose -p "$PROJECT" ps -a -q 2>/dev/null)" ]] \
  || fail "compose project $PROJECT already has containers; refusing to touch it"

secret() { "$PYTHON" -c 'import secrets; print(secrets.token_hex(16))'; }
cat >"$WORK/smoke.env" <<EOF
POSTGRES_PASSWORD=$(secret)
TEMPORAL_DB_PASSWORD=$(secret)
EOF
cat >"$WORK/override.yml" <<EOF
services:
  temporal:
    ports: !override
      - "127.0.0.1:${PORT}:7233"
EOF
trap teardown EXIT

cat >"$WORK/smoke_workflow.py" <<'PY'
"""start | finish | describe <address> <workflow_id> <history_file>"""
import asyncio
import json
import sys
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

TASK_QUEUE = "ahcp-smoke"


@activity.defn
async def stamp(label: str) -> str:
    return f"stamped:{label}"


@workflow.defn
class SmokeWorkflow:
    def __init__(self) -> None:
        self._finish = False

    @workflow.run
    async def run(self, label: str) -> str:
        first = await workflow.execute_activity(
            stamp, label, start_to_close_timeout=timedelta(seconds=30)
        )
        await workflow.wait_condition(lambda: self._finish)
        second = await workflow.execute_activity(
            stamp, f"{label}-after-restart", start_to_close_timeout=timedelta(seconds=30)
        )
        return f"{first} {second}"

    @workflow.signal
    def finish(self) -> None:
        self._finish = True


def worker(client: Client) -> Worker:
    return Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[SmokeWorkflow],
        activities=[stamp],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


async def event_types(client: Client, workflow_id: str) -> list[str]:
    history = await client.get_workflow_handle(workflow_id).fetch_history()
    return [EventType.Name(event.event_type) for event in history.events]


async def report(client: Client, workflow_id: str) -> list[str]:
    desc = await client.get_workflow_handle(workflow_id).describe()
    events = await event_types(client, workflow_id)
    print(f"  workflow={workflow_id} run_id={desc.run_id} status={desc.status.name}")
    print(f"  history_length={len(events)} last_event={events[-1]}")
    return events


async def main(phase: str, address: str, workflow_id: str, history_file: str) -> None:
    client = await Client.connect(address, namespace="default")
    handle = client.get_workflow_handle(workflow_id)
    if phase == "start":
        async with worker(client):
            await client.start_workflow(
                SmokeWorkflow.run, "smoke", id=workflow_id, task_queue=TASK_QUEUE
            )
            for _ in range(150):  # first activity done and the workflow parked on its signal
                events = await event_types(client, workflow_id)
                if "EVENT_TYPE_ACTIVITY_TASK_COMPLETED" in events and events[-1].endswith(
                    "WORKFLOW_TASK_COMPLETED"
                ):
                    break
                await asyncio.sleep(0.2)
            else:
                raise SystemExit("workflow did not reach its signal wait")
        events = await report(client, workflow_id)  # worker stopped: nothing in memory anywhere
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
        with open(history_file, "w", encoding="utf-8") as fh:
            json.dump(events, fh)
    elif phase == "finish":
        with open(history_file, encoding="utf-8") as fh:
            before = json.load(fh)
        print("  after restart, before any worker runs:")
        events = await report(client, workflow_id)
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
        assert events == before, f"history changed across restart: {before} != {events}"
        print(f"  history identical to the pre-restart snapshot ({len(events)} events)")
        async with worker(client):
            await handle.signal(SmokeWorkflow.finish)
            result = await asyncio.wait_for(handle.result(), timeout=60)
        print(f"  result={result!r}")
        events = await report(client, workflow_id)
        assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
        assert events[: len(before)] == before
        assert result == "stamped:smoke stamped:smoke-after-restart"
    elif phase == "describe":
        events = await report(client, workflow_id)
        assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))
PY
smoke_py() { "$PYTHON" "$WORK/smoke_workflow.py" "$1" "$ADDRESS" "$WORKFLOW_ID" "$WORK/history.json"; }
drain_check() { "$PYTHON" "$ROOT/scripts/temporal_drain_check.py" --address "$ADDRESS"; }
schema_versions() {
  local db
  for db in temporal temporal_visibility; do
    dc exec -T postgres psql -U postgres -d "$db" -At -c \
      "SELECT '$db curr_version=' || curr_version || ' min_compatible=' || min_compatible_version FROM schema_version"
  done
}

step "Images"
dc config --images | grep -E 'temporalio|pgvector' | sort -u

step "Bring up postgres, temporal-db-role, temporal-schema and temporal (--wait)"
dc up -d --wait temporal >"$WORK/up.log" 2>&1 || { cat "$WORK/up.log"; fail "compose up failed"; }
grep -E 'Healthy|Exited' "$WORK/up.log"
dc logs --no-log-prefix temporal-db-role temporal-schema 2>&1 | grep -E '^(temporal role|database )'
for job in temporal-db-role temporal-schema; do
  [[ "$(docker inspect -f '{{.State.ExitCode}}' "$(container "$job")")" == 0 ]] || fail "$job failed"
done
dc exec -T temporal wget -q -O- http://127.0.0.1:7243/api/v1/cluster-info \
  | "$PYTHON" -c 'import json,sys; d=json.load(sys.stdin); print("  cluster-info:", {k: d[k] for k in ("serverVersion","persistenceStore","visibilityStore","historyShardCount")})'
schema_versions | tee "$WORK/schema-before.txt"

step "Namespace job (first run)"
dc run --rm temporal-namespace 2>&1 | quiet_tool_logs

step "Start a workflow from the host Python; tiny worker runs activity 1, then stops"
smoke_py start

step "Drain check while the workflow is open (expect exit 1)"
set +e; drain_check; rc=$?; set -e
echo "  drain_check exit=$rc"
[[ $rc == 1 ]] || fail "drain check should report the open workflow"

step "Restart BOTH temporal and postgres (stop both, then start both at once)"
TEMPORAL_ID="$(container temporal)"; PG_ID="$(container postgres)"
before_t="$(started_at "$TEMPORAL_ID")"; before_p="$(started_at "$PG_ID")"
docker stop -t 30 "$TEMPORAL_ID" "$PG_ID" >/dev/null
echo "  stopped: temporal=$(docker inspect -f '{{.State.Status}}' "$TEMPORAL_ID") postgres=$(docker inspect -f '{{.State.Status}}' "$PG_ID")"
docker start "$PG_ID" "$TEMPORAL_ID" >/dev/null
wait_healthy "$PG_ID"; wait_healthy "$TEMPORAL_ID"
echo "  postgres StartedAt $before_p -> $(started_at "$PG_ID")"
echo "  temporal StartedAt $before_t -> $(started_at "$TEMPORAL_ID") (restarts by policy while postgres came up: $(docker inspect -f '{{.RestartCount}}' "$TEMPORAL_ID"))"
[[ "$(started_at "$TEMPORAL_ID")" != "$before_t" && "$(started_at "$PG_ID")" != "$before_p" ]] \
  || fail "containers were not restarted"

step "Same workflow after the restart: describe, compare history, signal, complete"
smoke_py finish

step "Drain check after completion (expect exit 0)"
drain_check

step "Re-run the schema job (and its role job) against the live cluster: must be a no-op"
dc run --rm temporal-schema >"$WORK/schema-rerun.log" 2>&1 \
  || { cat "$WORK/schema-rerun.log"; fail "schema job re-run failed"; }
echo "  temporal-schema re-run exit=0"
grep -E '^database ' "$WORK/schema-rerun.log"
echo "  versioned updates applied by the re-run: $(grep -c 'Schema updated from' "$WORK/schema-rerun.log" || true)"
schema_versions | tee "$WORK/schema-after.txt"
cmp -s "$WORK/schema-before.txt" "$WORK/schema-after.txt" || fail "schema version changed on re-run"
echo "  schema versions identical before and after the re-run"
dc exec -T postgres psql -U postgres -At -c \
  "SELECT 'role temporal: superuser=' || rolsuper || ' createdb=' || rolcreatedb FROM pg_roles WHERE rolname = 'temporal'"

step "Re-run the namespace job: must be a no-op"
dc run --rm temporal-namespace 2>&1 | quiet_tool_logs

step "Workflow still describable after the re-runs"
wait_healthy "$TEMPORAL_ID"
smoke_py describe

printf '\nSMOKE PASSED: history survived a restart of temporal and postgres; schema and namespace jobs are idempotent.\n'
