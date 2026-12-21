#!/bin/sh
# Isolated 7-container stack smoke verification on an ephemeral port and temp copy.
set -eu

ALLOW_SHARED=0
for arg in "$@"; do
  case "$arg" in
    --allow-shared-host) ALLOW_SHARED=1 ;;
    *) echo "Usage: sh ./scripts/smoke-test-stack.sh [--allow-shared-host]" >&2; exit 1 ;;
  esac
done

REPO_ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
SMOKE_PORT="${SMOKE_WEB_PORT:-18080}"
SMOKE_PROJECT="${SMOKE_COMPOSE_PROJECT:-sccloud_smoke}"

if [ "${GITHUB_ACTIONS:-false}" != "true" ] && [ "$ALLOW_SHARED" != "1" ]; then
  if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^sccloud-'; then
    echo "Refusing to run alongside live sccloud-* containers on shared host without --allow-shared-host." >&2
    exit 1
  fi
fi

SMOKE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/sccloud-smoke.XXXXXX")
chmod 755 "$SMOKE_DIR" 2>/dev/null || true

cleanup() {
  rc=$?
  if [ -n "$SMOKE_DIR" ] && [ -f "$SMOKE_DIR/.env" ]; then
    COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" docker compose \
      --project-directory "$SMOKE_DIR" \
      --env-file "$SMOKE_DIR/.env" \
      down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  rm -rf "$SMOKE_DIR" 2>/dev/null || sudo -n rm -rf "$SMOKE_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

echo "• Archiving HEAD into isolated smoke workspace ${SMOKE_DIR} ..."
git -C "$REPO_ROOT" archive HEAD | tar -x -C "$SMOKE_DIR"
cd "$SMOKE_DIR"

awk -v pname="$SMOKE_PROJECT" '
  $0 == "name: sccloud" { print "name: " pname; next }
  { print }
' docker-compose.yml > docker-compose.yml.tmp
mv docker-compose.yml.tmp docker-compose.yml

WEB_PORT="$SMOKE_PORT" WEB_BIND_ADDRESS="127.0.0.1" sh ./scripts/setup-wizard.sh

upsert_env() {
  k=$1
  v=$2
  (
    umask 077
    if grep -q "^${k}=" .env 2>/dev/null; then
      awk -v key="$k" -v val="$v" '
        index($0, key "=") == 1 { print key "=" val; next }
        { print }
      ' .env > .env.tmp
    else
      cat .env > .env.tmp
      printf '%s=%s\n' "$k" "$v" >> .env.tmp
    fi
    chmod 600 .env.tmp
    mv .env.tmp .env
  )
}

upsert_env R_ENGINE_MEM_LIMIT 4g
upsert_env R_WORKER_MEM_LIMIT 4g
upsert_env WORKER_MEM_CAP_GB 4

echo "• Starting 7-container scCloud stack on 127.0.0.1:${SMOKE_PORT} (project=${SMOKE_PROJECT}) ..."
COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" WEB_PORT="$SMOKE_PORT" WEB_BIND_ADDRESS="127.0.0.1" sh ./start.sh

BASE_URL="http://127.0.0.1:${SMOKE_PORT}"
echo "• Verifying GET ${BASE_URL}/healthz ..."
curl --noproxy '*' -fsS --max-time 10 "${BASE_URL}/healthz" >/dev/null
echo "• Verifying GET ${BASE_URL}/r-health ..."
curl --noproxy '*' -fsS --max-time 15 "${BASE_URL}/r-health" >/dev/null
echo "• Verifying GET ${BASE_URL}/ ..."
curl --noproxy '*' -fsS --max-time 10 "${BASE_URL}/" >/dev/null

echo "• Waiting for r-engine-worker running and BRPOP ready ..."
worker_ok=0
ws=""
i=0
while [ "$i" -lt 45 ]; do
  ws=$(COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" docker compose --env-file .env ps --format '{{.State}}' r-engine-worker 2>/dev/null | head -1 || true)
  if [ "$ws" = "running" ] && COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" docker compose --env-file .env logs --no-color r-engine-worker 2>/dev/null | grep -q 'BRPOP scc:heavyqueue'; then
    worker_ok=1
    break
  fi
  sleep 1
  i=$((i + 1))
done
if [ "$worker_ok" != "1" ]; then
  echo "r-engine-worker did not reach running+BRPOP state within 45s (last_state='$ws')" >&2
  COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" docker compose --env-file .env logs --no-color --tail 60 r-engine-worker 2>&1 | sed 's|redis://:[^@]*@|redis://:***@|g' >&2 || true
  exit 1
fi

echo "• Verifying /app/data/ref is preserved (not shadowed) in r-engine & r-engine-worker ..."
for svc in r-engine r-engine-worker; do
  COMPOSE_PROJECT_NAME="$SMOKE_PROJECT" docker compose --env-file .env exec -T "$svc" \
    sh -c 'test -d /app/data/ref && set -- /app/data/ref/* && test -e "$1"'
done

echo "• Verifying POST /api/auth/login and GET /api/auth/me ..."
ADMIN_PASS=$(tr -d '\r\n' < ./secrets/bootstrap-admin-password)
LOGIN_JSON=$(curl --noproxy '*' -fsS --max-time 15 \
  -X POST "${BASE_URL}/api/auth/login" \
  --data-urlencode "username=admin" \
  --data-urlencode "password=${ADMIN_PASS}")
TOKEN=$(printf '%s' "$LOGIN_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
ME_JSON=$(curl --noproxy '*' -fsS --max-time 10 \
  -H "Authorization: Bearer ${TOKEN}" \
  "${BASE_URL}/api/auth/me")
printf '%s' "$ME_JSON" | python3 -c '
import json, sys
me = json.load(sys.stdin)
assert me.get("username") == "admin", f"unexpected username: {me}"
assert me.get("role") == "admin", f"unexpected role: {me}"
'

echo "[PASS] 7-container stack smoke test passed on 127.0.0.1:${SMOKE_PORT}"
