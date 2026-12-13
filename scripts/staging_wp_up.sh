#!/usr/bin/env bash
# Bring up the disposable staging WordPress (deploy/staging-wordpress) and provision it for
# scripts/staging_wp_conditional_check.py.
#
#   scripts/staging_wp_up.sh <state_dir>
#
# Writes <state_dir>/credentials.json (mode 600): base_url, username, application_password,
# post_id, page_id. The application password is never printed. Safe to re-run: the fixture post
# and page are reset to their known content and the application password is rotated.
# Tear down with:
#   docker compose -p ahcpwp -f deploy/staging-wordpress/docker-compose.yml down -v
set -euo pipefail

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

[[ $# -eq 1 && -n "$1" ]] || fail "usage: $0 <state_dir>"
for cmd in docker python3; do
  command -v "$cmd" >/dev/null 2>&1 || fail "required command not found: $cmd"
done

umask 077
mkdir -p "$1"
STATE_DIR="$(cd "$1" && pwd)"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/deploy/staging-wordpress/docker-compose.yml"
PROJECT=ahcpwp
BASE_URL=http://127.0.0.1:8088
EDITOR_USER=hermes-editor
APP_PASSWORD_NAME=hermes-control-plane

# The DB password only has to be stable for the life of the db volume, so keep it in the state dir.
ENV_FILE="$STATE_DIR/compose.env"
if [[ ! -s "$ENV_FILE" ]]; then
  python3 -c 'import secrets; print("AHCPWP_DB_PASSWORD=" + secrets.token_hex(24))' >"$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

compose() {
  docker compose -p "$PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"
}
wp() {
  compose run --rm -T wpcli wp "$@"
}

printf 'Starting %s ...\n' "$PROJECT"
compose up -d --wait

if ! wp core is-installed >/dev/null 2>&1; then
  printf 'Installing WordPress at %s ...\n' "$BASE_URL"
  # No --admin_password: WP-CLI generates one and prints it, so stdout is discarded.
  wp core install --url="$BASE_URL" --title="Hermes CW staging" --admin_user=admin \
    --admin_email=admin@example.test --skip-email >/dev/null
fi

wp rewrite structure '/%postname%/' >/dev/null
wp rewrite flush >/dev/null

if ! wp user get "$EDITOR_USER" --field=ID >/dev/null 2>&1; then
  # No --user_pass: a random one is generated and, with --porcelain, never printed.
  wp user create "$EDITOR_USER" hermes-editor@example.test --role=editor --porcelain >/dev/null
fi

# Rotate: exactly one application password with this name exists afterwards.
for uuid in $(wp user application-password list "$EDITOR_USER" --name="$APP_PASSWORD_NAME" --field=uuid); do
  wp user application-password delete "$EDITOR_USER" "$uuid" >/dev/null
done
# WordPress mails a notice about the new application password; the containers have no MTA.
APP_PASSWORD="$(wp user application-password create "$EDITOR_USER" "$APP_PASSWORD_NAME" \
  --porcelain 2> >(grep -v '^sendmail: ' >&2))"
[[ "$APP_PASSWORD" =~ ^[A-Za-z0-9\ ]{24,}$ ]] || fail "unexpected application password format from WP-CLI"

# Known fixture content: HTML, a link, a shortcode-like [gallery] and an affiliate disclosure.
read -r -d '' FIXTURE_CONTENT <<'HTML' || true
<!-- wp:paragraph -->
<p>Staging fixture for <strong>Hermes conditional writes</strong>. Read the <a href="https://example.com/review?ref=hermes" rel="sponsored nofollow">example product review</a> before you buy.</p>
<!-- /wp:paragraph -->

<!-- wp:shortcode -->
[gallery]
<!-- /wp:shortcode -->

<!-- wp:paragraph {"className":"affiliate-disclosure"} -->
<p class="affiliate-disclosure"><em>Disclosure: this page contains affiliate links. We may earn a commission if you buy through them, at no extra cost to you.</em></p>
<!-- /wp:paragraph -->
HTML

# Creates the fixture of the given type, or resets it to the known content. Prints its ID.
upsert_fixture() {
  local post_type="$1" slug="$2" title="$3" id
  id="$(wp post list --post_type="$post_type" --name="$slug" --post_status=any --format=ids)"
  if [[ -z "$id" ]]; then
    id="$(printf '%s' "$FIXTURE_CONTENT" | wp --user=admin post create - --post_type="$post_type" \
      --post_status=publish --post_name="$slug" --post_title="$title" --porcelain)"
  else
    printf '%s' "$FIXTURE_CONTENT" | wp --user=admin post update "$id" - --post_title="$title" >/dev/null
  fi
  [[ "$id" =~ ^[0-9]+$ ]] || fail "could not create the $post_type fixture"
  printf '%s' "$id"
}
POST_ID="$(upsert_fixture post hermes-cw-fixture-post 'Hermes CW fixture post')"
PAGE_ID="$(upsert_fixture page hermes-cw-fixture-page 'Hermes CW fixture page')"

# The password goes to python on stdin (printf is a builtin), never on a command line.
printf '%s' "$APP_PASSWORD" | STATE_DIR="$STATE_DIR" BASE_URL="$BASE_URL" USERNAME="$EDITOR_USER" \
  POST_ID="$POST_ID" PAGE_ID="$PAGE_ID" python3 -c '
import json, os, sys
path = os.path.join(os.environ["STATE_DIR"], "credentials.json")
doc = {
    "base_url": os.environ["BASE_URL"],
    "username": os.environ["USERNAME"],
    "application_password": sys.stdin.read(),
    "post_id": int(os.environ["POST_ID"]),
    "page_id": int(os.environ["PAGE_ID"]),
}
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
os.replace(tmp, path)
os.chmod(path, 0o600)
'
unset APP_PASSWORD

# Pretty permalinks and the mu-plugin are live when this answers 401 to an anonymous caller.
status="$(python3 -c '
import sys, urllib.error, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    print(opener.open(sys.argv[1], timeout=10).status)
except urllib.error.HTTPError as exc:
    print(exc.code)
' "$BASE_URL/wp-json/hermes-cw/v1/capabilities")"
[[ "$status" == 401 ]] || fail "capabilities route answered $status to an anonymous caller, expected 401"

printf 'Ready: %s (post %s, page %s). Credentials: %s/credentials.json\n' \
  "$BASE_URL" "$POST_ID" "$PAGE_ID" "$STATE_DIR"
