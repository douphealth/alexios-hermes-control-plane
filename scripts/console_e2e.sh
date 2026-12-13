#!/usr/bin/env bash
# Operator console end-to-end tests in a real browser (Chromium through Playwright for Node).
#
#   PYTHON=.venv/bin/python bash scripts/console_e2e.sh
#
# Builds a disposable database (its name must contain "console" or "e2e"; it is dropped and
# rebuilt), seeds labelled fixtures (scripts/console_e2e_seed.py), starts the API on a free
# localhost port with two throwaway tokens (owner: every scope; reader: runs:read), and runs
# e2e/console.e2e.mjs at a desktop viewport and on an iPhone 13 profile.
#
# Environment:
#   CONSOLE_E2E_DATABASE_URL  default postgresql://postgres@127.0.0.1:55432/ahcp_console
#   CONSOLE_SHOTS_DIR         screenshots, default ${TMPDIR:-/tmp}/ahcp-console-shots
#   PYTHON                    default python3
#   CONSOLE_E2E_VIEWPORTS     default "desktop,mobile"
#
# Temporal is not needed: the API's lifespan does not connect to it, and the console never starts
# a workflow. TEMPORAL_ADDRESS points at a closed port so nothing can reach a real server.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
DSN="${CONSOLE_E2E_DATABASE_URL:-postgresql://postgres@127.0.0.1:55432/ahcp_console}"
SHOTS="${CONSOLE_SHOTS_DIR:-${TMPDIR:-/tmp}/ahcp-console-shots}"
VIEWPORTS="${CONSOLE_E2E_VIEWPORTS:-desktop,mobile}"
WORK="$(mktemp -d)"
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
cd "$ROOT"

echo "== seeding the disposable database"
"$PYTHON" scripts/console_e2e_seed.py "$DSN"

read -r OWNER_TOKEN READER_TOKEN PORT TOKENS_JSON < <(
  "$PYTHON" - <<'PY'
import hashlib, json, secrets, socket
owner, reader = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
digest = lambda t: hashlib.sha256(t.encode()).hexdigest()
scopes = ["controls:read", "controls:write", "feedback:write", "runs:read", "runs:write"]
tokens = [
    {"name": "owner", "sha256": digest(owner), "scopes": scopes},
    {"name": "reader", "sha256": digest(reader), "scopes": ["runs:read"]},
]
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
print(owner, reader, port, json.dumps(tokens, separators=(",", ":")))
PY
)

echo "== starting the API on 127.0.0.1:$PORT"
env -i PATH="$PATH" HOME="${HOME:-/tmp}" PYTHONPATH="$PYTHONPATH" \
  APP_ENV=development \
  DATABASE_URL="$DSN" \
  API_TOKENS_JSON="$TOKENS_JSON" \
  API_RATE_LIMIT_PER_MINUTE=600 \
  CONSOLE_SIGN_IN_PER_MINUTE=60 \
  COORDINATION_ENABLED=false \
  TEMPORAL_ADDRESS=127.0.0.1:9 \
  MODEL_PRICING_JSON='{"fixture-model":{"input_per_mtok":1.0,"output_per_mtok":4.0}}' \
  MODEL_DAILY_BUDGET_USD=5 \
  MODEL_DAILY_TOKEN_BUDGET=200000 \
  "$PYTHON" -m uvicorn alexios_hermes_control_plane.api.main:app \
  --host 127.0.0.1 --port "$PORT" --log-level warning --no-access-log \
  >"$WORK/server.log" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 100); do
  if "$PYTHON" -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/healthz', timeout=1)" 2>/dev/null; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    cat "$WORK/server.log"; echo "the API exited before it was ready"; exit 1
  fi
  sleep 0.2
done

mkdir -p "$SHOTS"
echo "== running the browser scenarios ($VIEWPORTS)"
status=0
CONSOLE_URL="http://127.0.0.1:$PORT" OWNER_TOKEN="$OWNER_TOKEN" READER_TOKEN="$READER_TOKEN" \
  CONSOLE_SHOTS_DIR="$SHOTS" CONSOLE_E2E_VIEWPORTS="$VIEWPORTS" \
  node e2e/console.e2e.mjs || status=$?
if [[ $status -ne 0 ]]; then
  echo "== API log"; cat "$WORK/server.log"
fi
exit "$status"
