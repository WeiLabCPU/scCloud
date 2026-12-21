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
PREVIEW_BEFORE_PORT="${PREVIEW_BEFORE_PORT:-18081}"
PREVIEW_PROJECT="${PREVIEW_COMPOSE_PROJECT:-sccloud_preview}"
BASE_URL="${BASE_URL:-http://127.0.0.1:${PREVIEW_PORT}}"
BASE_BEFORE_URL="${BASE_BEFORE_URL:-http://127.0.0.1:${PREVIEW_BEFORE_PORT}}"
BASE_SRC_DIR="${BASE_SRC_DIR:-}"
FORCE_BEFORE_STACK="${FORCE_BEFORE_STACK:-0}"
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
    if [ -f "$WORK_DIR/docker-compose.before.yml" ]; then
      COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose \
        --project-directory "$WORK_DIR" \
        --env-file "$WORK_DIR/.env" \
        -f "$WORK_DIR/docker-compose.yml" \
        -f "$WORK_DIR/docker-compose.before.yml" \
        down -v --remove-orphans >/dev/null 2>&1 || true
    else
      COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose \
        --project-directory "$WORK_DIR" \
        --env-file "$WORK_DIR/.env" \
        down -v --remove-orphans >/dev/null 2>&1 || true
    fi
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
# Pin host-executed shell entrypoints and .env.example (used to generate .env
# which start.sh sources) to the trusted base (main) checkout so the runner
# that later receives secrets.LLM_API_KEY never runs untrusted PR shell code.
if [ -n "$BASE_SRC_DIR" ]; then
  for trusted_script in start.sh scripts/setup-wizard.sh scripts/sccloud-ops.sh .env.example; do
    if [ -f "$BASE_SRC_DIR/$trusted_script" ]; then
      mkdir -p "$WORK_DIR/$(dirname "$trusted_script")"
      rm -f "$WORK_DIR/$trusted_script"
      cp "$BASE_SRC_DIR/$trusted_script" "$WORK_DIR/$trusted_script"
    fi
  done
fi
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
NGINX_CHANGED=0
R_IMAGE_CHANGED=0
if [ -n "$DIFF_FILE" ] && [ -s "$DIFF_FILE" ]; then
  if grep -qE '^(\+\+\+|---) [ab]/frontend/' "$DIFF_FILE"; then
    FRONTEND_CHANGED=1
  fi
  if grep -qE '^(\+\+\+|---) [ab]/backend/' "$DIFF_FILE"; then
    BACKEND_CHANGED=1
  fi
  if grep -qE '^(\+\+\+|---) [ab]/nginx/' "$DIFF_FILE"; then
    NGINX_CHANGED=1
  fi
  if grep -qE '^(\+\+\+|---) [ab]/r-engine/(Dockerfile|extra_packages\.R|reap\.c)$' "$DIFF_FILE"; then
    R_IMAGE_CHANGED=1
  fi
fi

BUILD_PR_R_IMAGE=0
if [ "$R_IMAGE_CHANGED" = "1" ] && [ -f "$WORK_DIR/r-engine/Dockerfile" ]; then
  if grep -qE '^[[:space:]]*COPY[[:space:]].*r-library' "$WORK_DIR/r-engine/Dockerfile"; then
    echo "• Notice: PR r-engine/Dockerfile still requires local r-library/; falling back to published r-engine image."
  else
    BUILD_PR_R_IMAGE=1
  fi
fi

START_BEFORE_STACK=0
if [ -n "$BASE_SRC_DIR" ] && [ -d "$BASE_SRC_DIR/frontend" ] && [ -f "$BASE_SRC_DIR/nginx/nginx.bridge.conf" ]; then
  if [ "$FRONTEND_CHANGED" = "1" ] || [ "$NGINX_CHANGED" = "1" ] || [ "$FORCE_BEFORE_STACK" = "1" ]; then
    START_BEFORE_STACK=1
  fi
fi

echo "• Preparing container images (frontend_changed=${FRONTEND_CHANGED}, backend_changed=${BACKEND_CHANGED}, nginx_changed=${NGINX_CHANGED}, r_image_build=${BUILD_PR_R_IMAGE}, before_stack=${START_BEFORE_STACK}) ..."
if [ "$BUILD_PR_R_IMAGE" = "1" ]; then
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env pull web db redis
  echo "• Building PR layered r-engine image (sccloud-pr-r-engine:local) ..."
  docker build --network=host -t sccloud-pr-r-engine:local ./r-engine
  upsert_env R_ENGINE_IMAGE sccloud-pr-r-engine:local
  ACTIVE_R_IMAGE="sccloud-pr-r-engine:local"
else
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose --env-file .env pull web db redis r-engine r-engine-worker
  ACTIVE_R_IMAGE=$(awk -F= '/^R_ENGINE_IMAGE=/{sub(/^[^=]*=/, ""); print; exit}' .env 2>/dev/null || true)
  ACTIVE_R_IMAGE="${ACTIVE_R_IMAGE:-ghcr.io/weilabcpu/sccloud-r-engine:latest}"
fi

BASE_FRONTEND_IMAGE="ghcr.io/weilabcpu/sccloud-frontend:latest"
if [ "$FRONTEND_CHANGED" = "1" ]; then
  echo "• Building PR frontend image (sccloud-pr-frontend:local) ..."
  docker build --network=host --build-arg BACKEND_URL=http://backend:8000 -t sccloud-pr-frontend:local ./frontend
  upsert_env FRONTEND_IMAGE sccloud-pr-frontend:local
  if [ "$START_BEFORE_STACK" = "1" ]; then
    echo "• Building base (main) frontend image (sccloud-base-frontend:local) ..."
    docker build --network=host --build-arg BACKEND_URL=http://backend:8000 -t sccloud-base-frontend:local "$BASE_SRC_DIR/frontend"
    BASE_FRONTEND_IMAGE="sccloud-base-frontend:local"
  fi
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

# Seed synthetic mini preview databases inside a network-isolated, unprivileged
# r-engine container before booting the stack (PR may provide tests/r/seed_preview_dbs.R
# to override the default fixture generator).
PREVIEW_DB_SCRIPT=""
if [ -f "$WORK_DIR/tests/r/seed_preview_dbs.R" ]; then
  PREVIEW_DB_SCRIPT="$WORK_DIR/tests/r/seed_preview_dbs.R"
elif [ -f "$HARNESS_DIR/seed_preview_dbs.R" ]; then
  PREVIEW_DB_SCRIPT="$HARNESS_DIR/seed_preview_dbs.R"
fi
if [ -n "$PREVIEW_DB_SCRIPT" ] && [ -d "$WORK_DIR/r-engine/data" ]; then
  echo "• Seeding mini preview databases via ${PREVIEW_DB_SCRIPT} (network=none, non-root) ..."
  mkdir -p "$WORK_DIR/r-engine/data/cistarget"
  chmod a+rwx "$WORK_DIR/r-engine/data" "$WORK_DIR/r-engine/data/cistarget" 2>/dev/null || true
  docker run --rm \
    --network=none \
    --cap-drop=ALL \
    --security-opt no-new-privileges:true \
    --pids-limit=256 \
    --memory=1g \
    -v "$WORK_DIR/r-engine/data:/preview-data:rw" \
    -v "$PREVIEW_DB_SCRIPT:/seed_preview_dbs.R:ro" \
    -e OMP_NUM_THREADS=2 \
    -e OPENBLAS_NUM_THREADS=2 \
    -e PREVIEW_DATA_DIR=/preview-data \
    -e PREVIEW_MANIFEST_OUT=/preview-data/.preview-dbs.json \
    --entrypoint Rscript \
    "$ACTIVE_R_IMAGE" \
    /seed_preview_dbs.R
  if [ -f "$WORK_DIR/r-engine/data/.preview-dbs.json" ]; then
    mv "$WORK_DIR/r-engine/data/.preview-dbs.json" "$WORK_DIR/preview-dbs.json"
  fi
  chmod -R a+rX,go-w "$WORK_DIR/r-engine/data" 2>/dev/null || true
fi

echo "• Starting 7-container scCloud preview stack on ${BASE_URL} (project=${PREVIEW_PROJECT}) ..."
COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" WEB_PORT="$PREVIEW_PORT" WEB_BIND_ADDRESS="127.0.0.1" sh ./start.sh --no-pull

echo "• Verifying HTTP endpoints on ${BASE_URL} ..."
curl --noproxy '*' -fsS --max-time 15 "${BASE_URL}/healthz" >/dev/null
curl --noproxy '*' -fsS --max-time 20 "${BASE_URL}/r-health" >/dev/null
curl --noproxy '*' -fsS --max-time 15 "${BASE_URL}/" >/dev/null

START_BEFORE_STACK_URL=""
if [ "$START_BEFORE_STACK" = "1" ]; then
  echo "• Starting base (main) frontend gateway on ${BASE_BEFORE_URL} (shared backend) ..."
  sed 's#http://frontend:3000#http://frontend-base:3000#g' "$BASE_SRC_DIR/nginx/nginx.bridge.conf" > "$WORK_DIR/nginx.base.conf"
  chmod 644 "$WORK_DIR/nginx.base.conf"
  cat > "$WORK_DIR/docker-compose.before.yml" <<EOF
services:
  frontend-base:
    image: \${BASE_FRONTEND_IMAGE:-ghcr.io/weilabcpu/sccloud-frontend:latest}
    restart: unless-stopped
    init: true
    security_opt:
      - no-new-privileges:true
    user: "1001:1001"
    read_only: true
    cap_drop:
      - ALL
    environment:
      HOSTNAME: "0.0.0.0"
      PORT: "3000"
      NO_PROXY: "localhost,127.0.0.1,::1,web,web-base,frontend,frontend-base,backend,r-engine,r-engine-worker,db,redis"
      no_proxy: "localhost,127.0.0.1,::1,web,web-base,frontend,frontend-base,backend,r-engine,r-engine-worker,db,redis"
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=64m,mode=1777
    expose:
      - "3000"
    mem_limit: \${FRONTEND_MEM_LIMIT:-512m}
    pids_limit: 256

  web-base:
    image: \${NGINX_IMAGE:-nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913}
    restart: unless-stopped
    init: true
    security_opt:
      - no-new-privileges:true
    user: nginx
    read_only: true
    cap_drop:
      - ALL
    ports:
      - "127.0.0.1:${PREVIEW_BEFORE_PORT}:8080"
    volumes:
      - ./nginx.base.conf:/etc/nginx/conf.d/default.conf:ro
    tmpfs:
      - /var/cache/nginx:rw,noexec,nosuid,size=32m,mode=1777
      - /var/run:rw,noexec,nosuid,size=8m,mode=1777
      - /tmp:rw,noexec,nosuid,size=16m,mode=1777
    depends_on:
      frontend-base:
        condition: service_started
    mem_limit: \${WEB_MEM_LIMIT:-256m}
    pids_limit: 128
EOF
  upsert_env BASE_FRONTEND_IMAGE "$BASE_FRONTEND_IMAGE"
  COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose \
    --project-directory "$WORK_DIR" \
    --env-file "$WORK_DIR/.env" \
    -f "$WORK_DIR/docker-compose.yml" \
    -f "$WORK_DIR/docker-compose.before.yml" \
    up -d --no-deps frontend-base web-base
  before_ok=0
  bi=0
  while [ "$bi" -lt 30 ]; do
    if curl --noproxy '*' -fsS --max-time 5 "${BASE_BEFORE_URL}/healthz" >/dev/null 2>&1 && \
       curl --noproxy '*' -fsS --max-time 5 "${BASE_BEFORE_URL}/" >/dev/null 2>&1; then
      before_ok=1
      break
    fi
    sleep 1
    bi=$((bi + 1))
  done
  if [ "$before_ok" != "1" ]; then
    echo "Base (before) frontend gateway did not become ready on ${BASE_BEFORE_URL}" >&2
    COMPOSE_PROJECT_NAME="$PREVIEW_PROJECT" docker compose \
      --project-directory "$WORK_DIR" \
      --env-file "$WORK_DIR/.env" \
      -f "$WORK_DIR/docker-compose.yml" \
      -f "$WORK_DIR/docker-compose.before.yml" \
      logs --tail=50 frontend-base web-base >&2 || true
    exit 1
  fi
  START_BEFORE_STACK_URL="$BASE_BEFORE_URL"
  echo "✓ Base (main) frontend gateway ready on ${START_BEFORE_STACK_URL}."
fi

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
  BASE_BEFORE_URL="$START_BEFORE_STACK_URL" \
  SRC_DIR="$WORK_DIR" \
  SEED_STATE_FILE="$SEED_STATE_FILE" \
  DIFF_FILE="$DIFF_FILE" \
  OUT_DIR="$OUT_DIR" \
  node "$HARNESS_DIR/record.mjs"
