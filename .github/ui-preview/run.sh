#!/bin/sh
# Isolated PR UI preview runner: boots the PR's 7-container scCloud stack on
# 127.0.0.1:18080, warms it up with the built-in single-cell dataset via real
# backend/R endpoints, and optionally records a Playwright walkthrough video.
# Usage: sh run.sh [start|stop|all]
set -eu

MODE="${1:-all}"
case "$MODE" in
  start|stop|all) ;;
  *) echo "Usage: sh run.sh [start|stop|all]" >&2; exit 1 ;;
esac

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
HARNESS_DIR="${HARNESS_DIR:-$SCRIPT_DIR}"
PR_DIR="${PR_DIR:-$(CDPATH='' cd -- "$SCRIPT_DIR/../.." && pwd)}"
OUT_DIR="${OUT_DIR:-$PR_DIR/ui-preview-out}"
PREVIEW_PORT="${PREVIEW_WEB_PORT:-18080}"
PREVIEW_PROJECT="${PREVIEW_COMPOSE_PROJECT:-sccloud_preview}"
BASE_URL="${BASE_URL:-http://127.0.0.1:${PREVIEW_PORT}}"
DIFF_FILE="${DIFF_FILE:-}"
WORK_DIR="${WORK_DIR:-}"

if [ "${GITHUB_ACTIONS:-false}" != "true" ] && [ "${ALLOW_SHARED_HOST:-0}" != "1" ]; then
  if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^sccloud-'; then
    echo "Refusing to run UI preview stack alongside live sccloud-* containers without ALLOW_SHARED_HOST=1." >&2
    exit 1
  fi
fi

cleanup() {
  rc=$?
  if [ "$MODE" = "start" ] && [ "$rc" = "0" ]; then
    exit 0
  fi
  if [ -n "${WORK_DIR:-}" ] && [ -f "$WORK_DIR/.env" ]; then
    COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose \
      --project-directory "$WORK_DIR" \
      --env-file "$WORK_DIR/.env" \
      down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  if [ -n "${WORK_DIR:-}" ]; then
    rm -rf "$WORK_DIR" 2>/dev/null || sudo -n rm -rf "$WORK_DIR" 2>/dev/null || true
  fi
  exit "$rc"
}
trap cleanup EXIT

if [ "$MODE" = "stop" ]; then
  echo "• Tearing down scCloud preview stack (${PREVIEW_PROJECT}) ..."
  exit 0
fi

if [ "${GITHUB_ACTIONS:-false}" = "true" ]; then
  # GitHub ubuntu-latest runners ship large preinstalled toolchains (~20GB) that
  # constrain Docker layer pulls/builds alongside GHCR single-cell images.
  sudo -n rm -rf /usr/share/dotnet /opt/ghc /usr/local/lib/android 2>/dev/null || true
fi

if [ -n "$WORK_DIR" ]; then
  mkdir -p "$WORK_DIR"
else
  WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/sccloud-ui-preview.XXXXXX")
fi
chmod 755 "$WORK_DIR" 2>/dev/null || true

echo "• Copying PR workspace into isolated preview directory ${WORK_DIR} ..."
cp -a "$PR_DIR/." "$WORK_DIR/"
rm -rf "$WORK_DIR/.env" "$WORK_DIR/secrets" "$WORK_DIR/data/projects"
mkdir -p "$OUT_DIR"
cd "$WORK_DIR"

awk -v pname="$PREVIEW_PROJECT" '
  $0 == "name: sccloud" { print "name: " pname; next }
  { print }
' docker-compose.yml > docker-compose.yml.tmp
mv docker-compose.yml.tmp docker-compose.yml

WEB_PORT="$PREVIEW_PORT" WEB_BIND_ADDRESS="127.0.0.1" sh ./scripts/setup-wizard.sh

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

upsert_env R_ENGINE_MEM_LIMIT 6g
upsert_env R_WORKER_MEM_LIMIT 6g
upsert_env WORKER_MEM_CAP_GB 6

FRONTEND_CHANGED=0
BACKEND_CHANGED=0
if [ -n "$DIFF_FILE" ] && [ -s "$DIFF_FILE" ]; then
  if grep -qE '^(\+\+\+|---) [ab]/frontend/' "$DIFF_FILE"; then
    FRONTEND_CHANGED=1
  fi
  if grep -qE '^(\+\+\+|---) [ab]/backend/' "$DIFF_FILE"; then
    BACKEND_CHANGED=1
  fi
fi

echo "• Preparing container images (frontend_changed=${FRONTEND_CHANGED}, backend_changed=${BACKEND_CHANGED}) ..."
COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env pull web db redis r-engine r-engine-worker

if [ "$FRONTEND_CHANGED" = "1" ]; then
  echo "• Building PR frontend image (sccloud-pr-frontend:local) ..."
  docker build --network=host --build-arg BACKEND_URL=http://backend:8000 -t sccloud-pr-frontend:local ./frontend
  upsert_env FRONTEND_IMAGE sccloud-pr-frontend:local
else
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env pull frontend
fi

if [ "$BACKEND_CHANGED" = "1" ]; then
  echo "• Building PR backend image (sccloud-pr-backend:local) ..."
  docker build --network=host -t sccloud-pr-backend:local ./backend
  upsert_env BACKEND_IMAGE sccloud-pr-backend:local
else
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env pull backend
fi

echo "• Starting 7-container scCloud preview stack on ${BASE_URL} (project=${PREVIEW_PROJECT}) ..."
COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" WEB_PORT="$PREVIEW_PORT" WEB_BIND_ADDRESS="127.0.0.1" sh ./start.sh --no-pull

echo "• Verifying HTTP endpoints on ${BASE_URL} ..."
curl --noproxy '*' -fsS --max-time 15 "${BASE_URL}/healthz" >/dev/null
curl --noproxy '*' -fsS --max-time 20 "${BASE_URL}/r-health" >/dev/null
curl --noproxy '*' -fsS --max-time 15 "${BASE_URL}/" >/dev/null

echo "• Waiting for r-engine-worker running and BRPOP ready ..."
worker_ok=0
ws=""
i=0
while [ "$i" -lt 60 ]; do
  ws=$(COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env ps --format '{{.State}}' r-engine-worker 2>/dev/null | head -1 || true)
  if [ "$ws" = "running" ] && COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env logs --no-color r-engine-worker 2>/dev/null | grep -q 'BRPOP scc:heavyqueue'; then
    worker_ok=1
    break
  fi
  sleep 1
  i=$((i + 1))
done
if [ "$worker_ok" != "1" ]; then
  echo "r-engine-worker did not reach running+BRPOP state within 60s (last_state='$ws')" >&2
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env logs --tail=50 r-engine-worker >&2 || true
  exit 1
fi
echo "✓ r-engine-worker ready (${ws}, BRPOP scc:heavyqueue observed)."

SEED_STATE_FILE="$WORK_DIR/seed-state.json"

echo "• Seeding real single-cell demo dataset and running end-to-end pipeline warm-up ..."
BASE_URL="$BASE_URL" \
  WORK_DIR="$WORK_DIR" \
  SEED_STATE_FILE="$SEED_STATE_FILE" \
  node "$HARNESS_DIR/seed.mjs"

if [ "$MODE" = "start" ]; then
  echo "✓ Preview stack warmed up cleanly for record step."
  exit 0
fi

echo "• Recording Playwright UI walkthrough & screenshots into ${OUT_DIR} ..."
BASE_URL="$BASE_URL" \
  SRC_DIR="$WORK_DIR" \
  SEED_STATE_FILE="$SEED_STATE_FILE" \
  DIFF_FILE="$DIFF_FILE" \
  OUT_DIR="$OUT_DIR" \
  node "$HARNESS_DIR/record.mjs"
