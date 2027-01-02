#!/bin/sh
# scCloud 一键部署脚本自动化测试（POSIX sh，零外部依赖，兼容 dash / bash）
# 用法：sh ./tests/test_start_sh.sh

set -u
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy NO_PROXY no_proxy SCCLOUD_ASSUME_TTY

REPO_ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
TMP_BASE=$(mktemp -d "${TMPDIR:-/tmp}/sccloud-start-tests.XXXXXX")
SOCK_DIR=""
# shellcheck disable=SC2329
cleanup_tests() {
  rm -rf "$TMP_BASE"
  [ -n "$SOCK_DIR" ] && rm -rf "$SOCK_DIR"
}
trap cleanup_tests EXIT

PASS_COUNT=0
FAIL_COUNT=0

pass() {
  PASS_COUNT=$((PASS_COUNT + 1))
  printf '  [PASS] %s\n' "$1"
}

fail() {
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf '  [FAIL] %s: %s\n' "$1" "$2" >&2
}

assert_contains() {
  name=$1
  haystack=$2
  needle=$3
  if printf '%s\n' "$haystack" | grep -Fq -- "$needle"; then
    return 0
  fi
  fail "$name" "expected output to contain: $needle"
  printf '    --- actual output ---\n%s\n    ---------------------\n' "$haystack" >&2
  return 1
}

assert_not_contains() {
  name=$1
  haystack=$2
  needle=$3
  if printf '%s\n' "$haystack" | grep -Fq -- "$needle"; then
    fail "$name" "expected output NOT to contain: $needle"
    printf '    --- actual output ---\n%s\n    ---------------------\n' "$haystack" >&2
    return 1
  fi
  return 0
}

# 创建隔离测试沙盒（模拟外部用户干净 git clone：无 r-engine/r-library）
setup_sandbox() {
  case_id=$1
  sb="${TMP_BASE}/${case_id}"
  mkdir -p "$sb/scripts" "$sb/nginx" "$sb/r-engine/R" "$sb/r-engine/data" "$sb/fake-bin"
  cp "$REPO_ROOT/start.sh" "$sb/start.sh"
  cp "$REPO_ROOT/scripts/setup-wizard.sh" "$sb/scripts/setup-wizard.sh"
  cp "$REPO_ROOT/scripts/sccloud-ops.sh" "$sb/scripts/sccloud-ops.sh"
  cp "$REPO_ROOT/.env.example" "$sb/.env.example"
  cp "$REPO_ROOT/docker-compose.yml" "$sb/docker-compose.yml"
  cp "$REPO_ROOT/docker-compose.rootless.yml" "$sb/docker-compose.rootless.yml"
  chmod +x "$sb/start.sh" "$sb/scripts/setup-wizard.sh" "$sb/scripts/sccloud-ops.sh"
  cp "$REPO_ROOT/nginx/nginx.main.conf" "$sb/nginx/nginx.main.conf"
  printf 'server {}\n' > "$sb/nginx/nginx.bridge.conf"
  printf '# stub\n' > "$sb/r-engine/plumber.R"
  printf '# stub\n' > "$sb/r-engine/worker.R"
  printf '# stub\n' > "$sb/r-engine/run_job.R"
  chmod -R a+rX "$sb/nginx" "$sb/r-engine"

  # ---- mock docker ----
  cat > "$sb/fake-bin/docker" <<'EOF'
#!/bin/sh
set -u
[ -n "${MOCK_DOCKER_LOG:-}" ] && printf '%s\n' "$*" >> "$MOCK_DOCKER_LOG"

if [ "${1:-}" = "--version" ]; then
  if [ "${MOCK_IS_PODMAN:-0}" = "1" ]; then
    echo "podman version 5.1.1"
  else
    echo "Docker version 27.2.0, build 3ab4256"
  fi
  exit 0
fi

if [ "${1:-}" = "compose" ] && [ "${2:-}" = "version" ]; then
  echo "Docker Compose version v2.29.0"
  exit 0
fi

if [ "${1:-}" = "version" ]; then
  if [ "${MOCK_IS_PODMAN:-0}" = "1" ]; then
    echo "5.1.1"
  else
    echo "27.2.0"
  fi
  exit 0
fi

if [ "${1:-}" = "info" ]; then
  if [ -n "${MOCK_DOCKER_REQUIRE_HOST:-}" ] && [ "${DOCKER_HOST:-}" != "$MOCK_DOCKER_REQUIRE_HOST" ]; then
    echo "Cannot connect to the Docker daemon" >&2
    exit 1
  fi
  if [ "${MOCK_DOCKER_INFO_FAIL:-0}" = "1" ]; then
    echo "permission denied while trying to connect to the Docker daemon socket" >&2
    exit 1
  fi
  fmt=""
  shift
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--format" ]; then
      fmt="${2:-}"
      shift 2
    else
      shift
    fi
  done
  if [ "${MOCK_IS_PODMAN:-0}" = "1" ]; then
    case "$fmt" in
      *"Host.Security.Rootless"*)
        if [ "${MOCK_PODMAN_ROOTLESS:-0}" = "1" ]; then
          echo "true"
        else
          echo "false"
        fi
        ;;
      *"Store.GraphRoot"*)
        echo "${MOCK_PODMAN_GRAPH_ROOT:-/var/lib/containers/storage}"
        ;;
      *"SecurityOptions"*|*"DockerRootDir"*|*"HTTPProxy"*|*"Mirrors"*)
        echo "Error: template: field not supported in Podman" >&2
        exit 1
        ;;
      *)
        echo "podman info"
        ;;
    esac
    exit 0
  fi
  case "$fmt" in
    *"SecurityOptions"*)
      if [ "${MOCK_DOCKER_ROOTLESS:-0}" = "1" ]; then
        echo "[name=seccomp,profile=builtin name=rootless name=cgroupns]"
      else
        echo "[name=seccomp,profile=builtin]"
      fi
      ;;
    *"DockerRootDir"*)
      echo "${MOCK_DOCKER_ROOT_DIR:-/var/lib/docker}"
      ;;
    *"HTTPProxy"*)
      printf '%s|%s\n' "${MOCK_DOCKER_HTTP_PROXY:-}" "${MOCK_DOCKER_HTTPS_PROXY:-}"
      ;;
    *"Mirrors"*)
      echo "${MOCK_DOCKER_MIRRORS:-[]}"
      ;;
    *)
      echo "Server Version: 27.2.0"
      ;;
  esac
  exit 0
fi

if [ "${1:-}" = "inspect" ]; then
  if [ -n "${MOCK_HEALTH_LOG_OUTPUT:-}" ]; then
    echo "[exit=1] ${MOCK_HEALTH_LOG_OUTPUT}"
  fi
  exit 0
fi

if [ "${1:-}" = "image" ] && [ "${2:-}" = "inspect" ]; then
  fmt=""
  shift 2
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--format" ]; then
      fmt="${2:-}"
      shift 2
    else
      ref="$1"
      shift
    fi
  done
  ref="${ref:-}"
  found=0
  if [ "${MOCK_ALL_LOCAL_IMAGES:-0}" = "1" ]; then
    found=1
  elif [ -n "${MOCK_PULL_SUCCEED_ON_PROXY_FILE:-}" ] && [ -f "$MOCK_PULL_SUCCEED_ON_PROXY_FILE" ]; then
    found=1
  elif [ -n "${MOCK_DYNAMIC_IMAGES_FILE:-}" ] && [ -f "$MOCK_DYNAMIC_IMAGES_FILE" ] && grep -Fxq -- "$ref" "$MOCK_DYNAMIC_IMAGES_FILE" 2>/dev/null; then
    found=1
  else
    case " ${MOCK_LOCAL_IMAGES:-} " in
      *" ${ref} "*) found=1 ;;
    esac
  fi
  if [ "$found" = "1" ]; then
    if [ -n "$fmt" ]; then
      printf 'sha256:mock-%s\n' "$(printf '%s' "$ref" | tr '/:@' '___')"
    fi
    exit 0
  fi
  exit 1
fi

if [ "${1:-}" = "pull" ]; then
  ref="${2:-}"
  if [ -n "${MOCK_PULL_OVERLAP_DIR:-}" ]; then
    mkdir -p "$MOCK_PULL_OVERLAP_DIR"
    slot_file="${MOCK_PULL_OVERLAP_DIR}/active.$$"
    : > "$slot_file"
    sleep 1
    active_now=$(find "$MOCK_PULL_OVERLAP_DIR" -maxdepth 1 -name 'active.*' 2>/dev/null | wc -l | tr -d ' ')
    printf '%s\n' "$active_now" >> "${MOCK_PULL_OVERLAP_DIR}/counts.log"
    rm -f "$slot_file"
  fi
  if [ -n "${MOCK_PULL_FAIL_PATTERN:-}" ] && printf '%s' "$ref" | grep -Eq -- "$MOCK_PULL_FAIL_PATTERN"; then
    echo "Error pulling ${ref}: dial tcp 1.2.3.4:443: i/o timeout" >&2
    exit 1
  fi
  if [ "${MOCK_PULL_RC:-0}" != "0" ]; then
    [ -n "${MOCK_PULL_MSG:-}" ] && printf '%s\n' "$MOCK_PULL_MSG" >&2
    exit "${MOCK_PULL_RC}"
  fi
  if [ -n "${MOCK_DYNAMIC_IMAGES_FILE:-}" ] && [ -n "$ref" ]; then
    printf '%s\n' "$ref" >> "$MOCK_DYNAMIC_IMAGES_FILE"
  fi
  echo "Pulled ${ref}"
  exit 0
fi

if [ "${1:-}" = "load" ]; then
  cat >/dev/null
  if [ -n "${MOCK_DYNAMIC_IMAGES_FILE:-}" ]; then
    printf '%s\n' "${MOCK_LOAD_TAG:-ghcr.io/weilabcpu/sccloud-r-engine:latest}" >> "$MOCK_DYNAMIC_IMAGES_FILE"
  fi
  exit 0
fi

if [ "${1:-}" = "images" ]; then
  printf '%s\n' "${MOCK_LOAD_TAG:-ghcr.io/weilabcpu/sccloud-r-engine:latest}"
  exit 0
fi

if [ "${1:-}" = "ps" ]; then
  if [ -n "${MOCK_RUNNING_CONTAINERS:-}" ]; then
    printf '%s\n' "$MOCK_RUNNING_CONTAINERS"
  fi
  exit 0
fi

if [ "${1:-}" = "tag" ]; then
  if [ -n "${MOCK_DYNAMIC_IMAGES_FILE:-}" ] && [ -n "${3:-}" ]; then
    printf '%s\n' "$3" >> "$MOCK_DYNAMIC_IMAGES_FILE"
  fi
  exit 0
fi

if [ "${1:-}" = "volume" ] && [ "${2:-}" = "inspect" ]; then
  if [ "${3:-}" = "sccloud_projects_data" ] && [ "${MOCK_LEGACY_PROJECTS_VOLUME:-0}" = "1" ]; then
    echo '[{"Name":"sccloud_projects_data"}]'
    exit 0
  fi
  exit 1
fi

if [ "${1:-}" = "run" ]; then
  dst_host=""
  prev=""
  for a in "$@"; do
    if [ "$prev" = "-v" ]; then
      case "$a" in
        *:/dst) dst_host="${a%:/dst}" ;;
      esac
    fi
    prev="$a"
  done
  case " $* " in
    *'cp -a "$e" /dst/'*)
      if [ -n "$dst_host" ] && [ -n "${MOCK_LEGACY_VOLUME_SRC:-}" ] && [ -d "$MOCK_LEGACY_VOLUME_SRC" ]; then
        mkdir -p "$dst_host"
        for e in "$MOCK_LEGACY_VOLUME_SRC"/* "$MOCK_LEGACY_VOLUME_SRC"/.[!.]* "$MOCK_LEGACY_VOLUME_SRC"/..?*; do
          if [ -e "$e" ] || [ -L "$e" ]; then
            cp -a "$e" "$dst_host/" || exit 1
          fi
        done
      fi
      exit 0
      ;;
    *)
      if [ "${MOCK_LEGACY_PROJECTS_VOLUME:-0}" = "1" ] && [ "${MOCK_LEGACY_VOLUME_EMPTY:-0}" != "1" ]; then
        exit 0
      fi
      exit 1
      ;;
  esac
fi

if [ "${1:-}" = "compose" ]; then
  shift
  # 跳过 --env-file / -f / -p 等前置参数
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --env-file|-f|-p) shift 2 ;;
      -*) shift ;;
      *) break ;;
    esac
  done
  subcmd="${1:-}"
  [ "$#" -gt 0 ] && shift
  case "$subcmd" in
    port)
      if [ -n "${MOCK_OWN_PORT:-}" ]; then
        echo "0.0.0.0:${MOCK_OWN_PORT}"
        exit 0
      fi
      exit 1
      ;;
    pull)
      if [ -n "${MOCK_PULL_SUCCEED_ON_PROXY_FILE:-}" ] && [ -f "$MOCK_PULL_SUCCEED_ON_PROXY_FILE" ]; then
        echo "Pull complete via synced proxy"
        exit 0
      fi
      [ -n "${MOCK_PULL_MSG:-}" ] && printf '%s\n' "$MOCK_PULL_MSG" >&2
      exit "${MOCK_PULL_RC:-0}"
      ;;
    build)
      exit "${MOCK_BUILD_RC:-0}"
      ;;
    up)
      exit "${MOCK_UP_RC:-0}"
      ;;
    ps)
      case " $* " in
        *" -q "*) echo "mock-cid-1" ;;
        *"Health"*) echo "${MOCK_PS_HEALTH:-healthy}" ;;
        *"Status"*)
          case " $* " in
            *" db "*) echo "${MOCK_DB_PS_STATUS:-${MOCK_PS_STATUS:-Up 5 seconds (healthy)}}" ;;
            *" r-engine-worker "*) echo "${MOCK_WORKER_PS_STATUS:-${MOCK_PS_STATUS:-Up 5 seconds}}" ;;
            *) echo "${MOCK_PS_STATUS:-Up 5 seconds (healthy)}" ;;
          esac
          ;;
        *) echo "sccloud-web-1 ${MOCK_PS_STATUS:-Up 5 seconds (healthy)}" ;;
      esac
      exit 0
      ;;
    logs)
      case " $* " in
        *" r-engine-worker "*)
          if [ "${MOCK_WORKER_LOGS_SET:-0}" = "1" ]; then
            printf '%s\n' "${MOCK_WORKER_LOGS:-}"
          else
            echo "[worker 1] started; BRPOP scc:heavyqueue @ redis://:***@redis:6379/0"
          fi
          ;;
        *)
          echo "${MOCK_SVC_LOGS:-mock container log line}"
          ;;
      esac
      exit 0
      ;;
    exec)
      case " $* " in
        *" mariadb-dump "*)
          if [ "${MOCK_DB_DUMP_RC:-0}" != "0" ]; then
            echo "mariadb-dump: connection lost" >&2
            exit "${MOCK_DB_DUMP_RC}"
          fi
          printf '%s\n' "${MOCK_DB_DUMP_OUTPUT:--- MariaDB dump 10.19\nCREATE TABLE users (id INT);}"
          exit 0
          ;;
        *" mariadb "*)
          if [ "${MOCK_DB_QUERY_RC:-0}" != "0" ]; then
            printf '%s\n' "${MOCK_DB_QUERY_ERR:-ERROR 1045 access denied}" >&2
            exit "${MOCK_DB_QUERY_RC}"
          fi
          if [ -n "${MOCK_ACTIVE_TASKS_SEQ_FILE:-}" ] && [ -s "$MOCK_ACTIVE_TASKS_SEQ_FILE" ]; then
            first_val=$(head -n 1 "$MOCK_ACTIVE_TASKS_SEQ_FILE")
            tail -n +2 "$MOCK_ACTIVE_TASKS_SEQ_FILE" > "${MOCK_ACTIVE_TASKS_SEQ_FILE}.next"
            mv "${MOCK_ACTIVE_TASKS_SEQ_FILE}.next" "$MOCK_ACTIVE_TASKS_SEQ_FILE"
            printf '%s\n' "$first_val"
          else
            printf '%s\n' "${MOCK_ACTIVE_TASKS:-0}"
          fi
          exit 0
          ;;
      esac
      exit 0
      ;;
    *)
      exit 0
      ;;
  esac
fi

exit 0
EOF

  # ---- mock sudo ----
  cat > "$sb/fake-bin/sudo" <<'EOF'
#!/bin/sh
set -u
[ -n "${MOCK_SUDO_LOG:-}" ] && printf '%s\n' "$*" >> "$MOCK_SUDO_LOG"
if [ "${1:-}" != "-n" ]; then
  echo "ERROR: interactive sudo invoked without -n!" >&2
  exit 99
fi
exit "${MOCK_SUDO_RC:-1}"
EOF

  # ---- mock systemctl ----
  cat > "$sb/fake-bin/systemctl" <<'EOF'
#!/bin/sh
set -u
[ -n "${MOCK_SYSTEMCTL_LOG:-}" ] && printf '%s\n' "$*" >> "$MOCK_SYSTEMCTL_LOG"
case " $* " in
  *" is-active "*)
    exit "${MOCK_SYSTEMCTL_ACTIVE_RC:-0}"
    ;;
esac
exit 0
EOF

  # ---- mock ss ----
  cat > "$sb/fake-bin/ss" <<'EOF'
#!/bin/sh
set -u
echo "State  Recv-Q Send-Q Local Address:Port  Peer Address:Port"
for p in ${MOCK_LISTEN_PORTS:-}; do
  printf 'LISTEN 0      4096   0.0.0.0:%s       0.0.0.0:*\n' "$p"
done
EOF

  # ---- mock df ----
  cat > "$sb/fake-bin/df" <<'EOF'
#!/bin/sh
set -u
target="."
for a in "$@"; do
  target="$a"
done
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
if [ -n "${MOCK_DOCKER_ROOT_DIR:-}" ] && [ "$target" = "$MOCK_DOCKER_ROOT_DIR" ]; then
  printf '%s 104857600 52428800 %s 50%% %s\n' "${MOCK_DF_DOCKER_FS:-/dev/docker}" "${MOCK_DF_DOCKER_KB:-52428800}" "$target"
else
  printf '%s 104857600 52428800 %s 50%% %s\n' "${MOCK_DF_PROJ_FS:-/dev/proj}" "${MOCK_DF_PROJ_KB:-52428800}" "$target"
fi
EOF

  # ---- mock uname ----
  cat > "$sb/fake-bin/uname" <<'EOF'
#!/bin/sh
set -u
if [ "${1:-}" = "-m" ]; then
  echo "${MOCK_UNAME_M:-x86_64}"
  exit 0
fi
/usr/bin/uname "$@" 2>/dev/null || echo "Linux"
EOF

  # ---- mock curl ----
  cat > "$sb/fake-bin/curl" <<'EOF'
#!/bin/sh
set -u
url=""
write_code=0
for a in "$@"; do
  case "$a" in
    http://*|https://*) url="$a" ;;
    "%{http_code}") write_code=1 ;;
  esac
done
if [ "$write_code" = "1" ]; then
  case "$url" in
    *ghcr.io*) echo "${MOCK_CURL_GHCR_CODE:-401}" ;;
    *docker.io*) echo "${MOCK_CURL_HUB_CODE:-401}" ;;
    *) echo "200" ;;
  esac
  exit 0
fi
case "$url" in
  */healthz)
    exit "${MOCK_HEALTHZ_RC:-0}"
    ;;
esac
exit 0
EOF

  chmod +x "$sb/fake-bin/"*
  printf '%s' "$sb"
}

ALL_SIX_IMAGES="ghcr.io/weilabcpu/sccloud-frontend:latest ghcr.io/weilabcpu/sccloud-backend:latest ghcr.io/weilabcpu/sccloud-r-engine:latest nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"

echo "Running scCloud start.sh / sccloud-ops.sh unit tests..."

# ---------------- U1: 无 Docker 访问权限（共享机） ----------------
sb=$(setup_sandbox u1)
sudo_log="$sb/sudo.log"
out=$(
  cd "$sb" && \
  env -u DOCKER_HOST -u XDG_RUNTIME_DIR \
    PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_INFO_FAIL=1 MOCK_SUDO_RC=1 MOCK_SUDO_LOG="$sudo_log" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u1=1
[ "$rc" -ne 0 ] || { fail "U1" "expected non-zero exit"; ok_u1=0; }
assert_contains "U1" "$out" "dockerd-rootless-setuptool.sh" || ok_u1=0
assert_not_contains "U1" "$out" "interactive sudo invoked without -n" || ok_u1=0
if [ -f "$sudo_log" ] && grep -vq '^-n ' "$sudo_log"; then
  fail "U1" "sudo was invoked without -n"
  ok_u1=0
fi
[ "$ok_u1" = "1" ] && pass "U1: 无 Docker 权限时不阻塞 sudo，输出 Rootless 引导"

# ---------------- U2: Rootless socket 自动发现 ----------------
if command -v python3 >/dev/null 2>&1; then
  sb=$(setup_sandbox u2)
  # AF_UNIX 路径最长 108 字节，使用短 /tmp 目录避免超长 TMPDIR 报错
  SOCK_DIR=$(mktemp -d "/tmp/sc-sock.XXXXXX")
  sock_path="${SOCK_DIR}/docker.sock"
  python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1])' "$sock_path"
  out=$(
    cd "$sb" && \
    env -u DOCKER_HOST \
      PATH="$sb/fake-bin:$PATH" HOME="$sb/home" XDG_RUNTIME_DIR="$SOCK_DIR" \
      MOCK_DOCKER_REQUIRE_HOST="unix://${sock_path}" MOCK_DOCKER_ROOTLESS=1 \
      MOCK_ALL_LOCAL_IMAGES=1 \
      sh ./start.sh --doctor 2>&1
  )
  rc=$?
  ok_u2=1
  [ "$rc" -eq 0 ] || { fail "U2" "expected exit 0, got $rc"; ok_u2=0; }
  assert_contains "U2" "$out" "自动检测到 rootless Docker socket" || ok_u2=0
  assert_contains "U2" "$out" "模式=rootless" || ok_u2=0
  [ "$ok_u2" = "1" ] && pass "U2: 自动发现 rootless docker.sock 并识别 rootless 模式"
else
  pass "U2: (skipped - python3 not available to create UNIX socket)"
fi

# ---------------- U3: Shell 有代理但 dockerd 无代理 ----------------
sb=$(setup_sandbox u3)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --doctor 2>&1
)
rc=$?
ok_u3=1
[ "$rc" -eq 0 ] || { fail "U3" "expected exit 0, got $rc"; ok_u3=0; }
assert_contains "U3" "$out" "Docker daemon 未配置代理" || ok_u3=0
# shellcheck disable=SC2088
assert_contains "U3" "$out" "~/.config/systemd/user/docker.service.d/sccloud-proxy.conf" || ok_u3=0
[ "$ok_u3" = "1" ] && pass "U3: 识别 Shell 与 rootless dockerd 代理错位并输出 drop-in 配置"

# ---------------- U4: pull 超时不回退 build ----------------
sb=$(setup_sandbox u4)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_DOCKER_ROOTLESS=1 \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='Head "https://registry-1.docker.io/v2/": dial tcp 1.2.3.4:443: i/o timeout' \
    MOCK_LOCAL_IMAGES="" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u4=1
[ "$rc" -ne 0 ] || { fail "U4" "expected non-zero exit"; ok_u4=0; }
assert_contains "U4" "$out" "超时或网络不可达" || ok_u4=0
assert_contains "U4" "$out" "无需 r-engine/r-library" || ok_u4=0
if grep -Eq '^compose .* build' "$dlog" 2>/dev/null; then
  fail "U4" "docker compose build was unexpectedly called after pull timeout"
  ok_u4=0
fi
[ "$ok_u4" = "1" ] && pass "U4: pull 超时绝不回退 docker compose build，精准指出代理/网络原因"

# ---------------- U5: pull DENIED 不回退 build ----------------
sb=$(setup_sandbox u5)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='Error response from daemon: Head "https://ghcr.io/v2/...": denied: requested access to the resource is denied' \
    MOCK_LOCAL_IMAGES="" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u5=1
[ "$rc" -ne 0 ] || { fail "U5" "expected non-zero exit"; ok_u5=0; }
assert_contains "U5" "$out" "拒绝访问或 tag 不存在" || ok_u5=0
if grep -Eq '^compose .* build' "$dlog" 2>/dev/null; then
  fail "U5" "docker compose build was unexpectedly called after pull DENIED"
  ok_u5=0
fi
[ "$ok_u5" = "1" ] && pass "U5: pull 遇 DENIED 绝不回退 build，提示检查镜像命名空间或登录"

# ---------------- U6: pull 失败但本地 6 镜像均就绪 ----------------
sb=$(setup_sandbox u6)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='temporary network error' \
    MOCK_LOCAL_IMAGES="$ALL_SIX_IMAGES" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u6=1
[ "$rc" -eq 0 ] || { fail "U6" "expected exit 0, got $rc"; ok_u6=0; }
assert_contains "U6" "$out" "本地已具备全部 6 个镜像" || ok_u6=0
if grep -Eq '^compose .* build' "$dlog" 2>/dev/null; then
  fail "U6" "build should not run when all 6 local images exist"
  ok_u6=0
fi
[ "$ok_u6" = "1" ] && pass "U6: pull 失败但本地 6 镜像全齐时平滑回退本地缓存启动"

# ---------------- U7: 无 r-library 传 --build 可直接全量分层构建 ----------------
sb=$(setup_sandbox u7)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_LOCAL_IMAGES="" MOCK_BUILD_RC=0 \
    sh ./start.sh --build 2>&1
)
rc=$?
ok_u7=1
[ "$rc" -eq 0 ] || { fail "U7" "expected exit 0, got $rc"; ok_u7=0; }
assert_contains "U7" "$out" "无需 r-engine/r-library" || ok_u7=0
if ! grep -Eq '^compose .* build$' "$dlog" 2>/dev/null; then
  fail "U7" "expected full docker compose build without r-library"
  cat "$dlog" >&2
  ok_u7=0
fi
[ "$ok_u7" = "1" ] && pass "U7: 无 r-library 传 --build 时直接执行分层全量构建"

# ---------------- U8: 无 r-library 传 --build 构建失败（且无本地 R 镜像）输出离线兜底 ----------------
sb=$(setup_sandbox u8)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_LOCAL_IMAGES="" MOCK_BUILD_RC=1 \
    sh ./start.sh --build 2>&1
)
rc=$?
ok_u8=1
[ "$rc" -ne 0 ] || { fail "U8" "expected non-zero exit"; ok_u8=0; }
assert_contains "U8" "$out" "镜像构建失败" || ok_u8=0
assert_contains "U8" "$out" "sccloud-r-engine-image.tar.gz" || ok_u8=0
[ "$ok_u8" = "1" ] && pass "U8: 无 r-library 传 --build 失败且无本地 R 镜像时提示离线包兜底"

# ---------------- U9: 旧 .env 自动迁移 + 600 权限保持 ----------------
sb=$(setup_sandbox u9)
cat > "$sb/.env" <<'EOF'
WEB_PORT=8091
WEB_BIND_ADDRESS=127.0.0.1
FRONTEND_IMAGE=ghcr.io/zyzhou-saffron/sccloud-frontend:latest
BACKEND_IMAGE=ghcr.io/cangiolo/sccloud-backend:latest
R_ENGINE_IMAGE=ghcr.io/cangiolo/sccloud-r-engine:latest
EOF
chmod 600 "$sb/.env"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u9=1
[ "$rc" -eq 0 ] || { fail "U9" "expected exit 0, got $rc"; ok_u9=0; }
grep -q '^FRONTEND_IMAGE=ghcr.io/weilabcpu/sccloud-frontend:latest$' "$sb/.env" || { fail "U9" "FRONTEND_IMAGE not migrated"; ok_u9=0; }
grep -q '^BACKEND_IMAGE=ghcr.io/weilabcpu/sccloud-backend:latest$' "$sb/.env" || { fail "U9" "BACKEND_IMAGE not migrated"; ok_u9=0; }
grep -q '^R_ENGINE_IMAGE=ghcr.io/weilabcpu/sccloud-r-engine:latest$' "$sb/.env" || { fail "U9" "R_ENGINE_IMAGE not migrated"; ok_u9=0; }
# shellcheck disable=SC2012
env_perm=$(ls -l "$sb/.env" | awk '{print $1}')
case "$env_perm" in
  -rw-------*) ;;
  *) fail "U9" ".env perm degraded to $env_perm"; ok_u9=0 ;;
esac
assert_not_contains "U9" "$out" "当前绑定 0.0.0.0" || ok_u9=0
[ "$ok_u9" = "1" ] && pass "U9: 旧 .env（zyzhou-saffron / cangiolo）自动迁移为 ghcr.io/weilabcpu/* 且保持 600 权限"

# ---------------- U10: 二次运行不漂移自家占用端口 ----------------
sb=$(setup_sandbox u10)
cat > "$sb/.env" <<'EOF'
WEB_PORT=8091
WEB_BIND_ADDRESS=0.0.0.0
EOF
chmod 600 "$sb/.env"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_LISTEN_PORTS="8091" MOCK_OWN_PORT="8091" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u10=1
[ "$rc" -eq 0 ] || { fail "U10" "expected exit 0, got $rc"; ok_u10=0; }
assert_contains "U10" "$out" "正由当前 scCloud 服务使用，保持不变" || ok_u10=0
grep -q '^WEB_PORT=8091$' "$sb/.env" || { fail "U10" "WEB_PORT drifted!"; ok_u10=0; }
[ "$ok_u10" = "1" ] && pass "U10: 端口被自家 web 容器占用时不发生 WEB_PORT 漂移"

# ---------------- U11: 外部进程占端口时自动顺延并保 600 权限 ----------------
sb=$(setup_sandbox u11)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_LISTEN_PORTS="8080" MOCK_OWN_PORT="" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u11=1
[ "$rc" -eq 0 ] || { fail "U11" "expected exit 0, got $rc"; ok_u11=0; }
grep -q '^WEB_PORT=8081$' "$sb/.env" || { fail "U11" "expected WEB_PORT=8081"; ok_u11=0; }
# shellcheck disable=SC2012
env_perm=$(ls -l "$sb/.env" | awk '{print $1}')
case "$env_perm" in
  -rw-------*) ;;
  *) fail "U11" ".env perm degraded to $env_perm"; ok_u11=0 ;;
esac
[ "$ok_u11" = "1" ] && pass "U11: 端口被外部占用时顺延到 8081 且 .env 权限保持 600"

# ---------------- U12: 非 amd64 架构与 DockerRootDir 磁盘不足告警 ----------------
sb=$(setup_sandbox u12)
mkdir -p "$sb/docker-data"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_UNAME_M="aarch64" \
    MOCK_DOCKER_ROOT_DIR="$sb/docker-data" \
    MOCK_DF_PROJ_KB=52428800 MOCK_DF_DOCKER_KB=5242880 \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --doctor 2>&1
)
rc=$?
ok_u12=1
[ "$rc" -eq 0 ] || { fail "U12" "expected exit 0, got $rc"; ok_u12=0; }
assert_contains "U12" "$out" "非 amd64 架构（aarch64）" || ok_u12=0
assert_contains "U12" "$out" "Docker 数据目录" || ok_u12=0
assert_contains "U12" "$out" "约 5GB" || ok_u12=0
[ "$ok_u12" = "1" ] && pass "U12: 提前告警非 amd64 架构与 DockerRootDir 空间不足"

# ---------------- U13: --doctor 只读不改任何文件、不 pull/build/up ----------------
sb=$(setup_sandbox u13)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --doctor 2>&1
)
rc=$?
ok_u13=1
[ "$rc" -eq 0 ] || { fail "U13" "expected exit 0, got $rc"; ok_u13=0; }
[ ! -e "$sb/.env" ] || { fail "U13" "--doctor must not create .env"; ok_u13=0; }
[ ! -e "$sb/secrets" ] || { fail "U13" "--doctor must not create secrets/"; ok_u13=0; }
if grep -Eq '^compose .* (pull|build|up)' "$dlog" 2>/dev/null; then
  fail "U13" "--doctor must not call pull/build/up"
  ok_u13=0
fi
[ "$ok_u13" = "1" ] && pass "U13: --doctor 严格只读（不创建 .env/secrets，不执行 pull/build/up）"

# ---------------- U14: sccloud-ops.sh Rootless 兼容与用户名防注入 ----------------
sb=$(setup_sandbox u14)
printf 'WEB_PORT=8080\n' > "$sb/.env"
chmod 600 "$sb/.env"
dlog="$sb/ops-docker.log"
ok_u14=1

(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" MOCK_DOCKER_LOG="$dlog" \
    SCCLOUD_ROOTLESS=1 sh ./scripts/sccloud-ops.sh status >/dev/null 2>&1
)
grep -q -- '-f docker-compose.yml -f docker-compose.rootless.yml ps' "$dlog" || { fail "U14" "SCCLOUD_ROOTLESS=1 overlay missing"; ok_u14=0; }

: > "$dlog"
(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" MOCK_DOCKER_LOG="$dlog" \
    SCLOUD_ROOTLESS=1 sh ./scripts/sccloud-ops.sh status >/dev/null 2>&1
)
grep -q -- '-f docker-compose.yml -f docker-compose.rootless.yml ps' "$dlog" || { fail "U14" "legacy SCLOUD_ROOTLESS=1 overlay missing"; ok_u14=0; }

: > "$dlog"
(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" MOCK_DOCKER_LOG="$dlog" MOCK_DOCKER_ROOTLESS=1 \
    SCCLOUD_ROOTLESS=0 sh ./scripts/sccloud-ops.sh status >/dev/null 2>&1
)
if grep -q 'docker-compose.rootless.yml' "$dlog"; then
  fail "U14" "SCCLOUD_ROOTLESS=0 should disable rootless overlay"
  ok_u14=0
fi

: > "$dlog"
bad_out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" MOCK_DOCKER_LOG="$dlog" \
    sh ./scripts/sccloud-ops.sh promote-admin "bad'; DROP TABLE users;--" 2>&1
)
bad_rc=$?
[ "$bad_rc" -ne 0 ] || { fail "U14" "expected invalid username to be rejected"; ok_u14=0; }
assert_contains "U14" "$bad_out" "非法用户名" || ok_u14=0
if grep -q 'exec' "$dlog"; then
  fail "U14" "invalid username should be rejected before docker compose exec"
  ok_u14=0
fi
[ "$ok_u14" = "1" ] && pass "U14: sccloud-ops.sh 支持 SCCLOUD_ROOTLESS/SCLOUD_ROOTLESS 且拦截非法用户名"

# ---------------- U15: 交互式 pull 超时自动同步代理并重试成功 ----------------
sb=$(setup_sandbox u15)
dlog="$sb/docker.log"
slog="$sb/systemctl.log"
mkdir -p "$sb/home/.config/systemd/user/docker.service.d"
printf '# existing user proxy\n' > "$sb/home/.config/systemd/user/docker.service.d/http-proxy.conf"
conf_file="$sb/home/.config/systemd/user/docker.service.d/sccloud-proxy.conf"
out=$(
  cd "$sb" && \
  printf 'y\n' | env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    SCCLOUD_ASSUME_TTY=1 \
    MOCK_DOCKER_LOG="$dlog" MOCK_SYSTEMCTL_LOG="$slog" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_RUNNING_CONTAINERS="  - other-job-1 (Up 2 hours)" \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='dial tcp 1.2.3.4:443: i/o timeout' \
    MOCK_PULL_SUCCEED_ON_PROXY_FILE="$conf_file" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u15=1
[ "$rc" -eq 0 ] || { fail "U15" "expected exit 0 after retry, got $rc"; ok_u15=0; }
assert_contains "U15" "$out" "有 1 个正在运行的容器" || ok_u15=0
assert_contains "U15" "$out" "other-job-1" || ok_u15=0
assert_contains "U15" "$out" "自动重试镜像拉取" || ok_u15=0
[ -f "$conf_file" ] || { fail "U15" "sccloud-proxy.conf was not written"; ok_u15=0; }
grep -q 'Environment="HTTPS_PROXY=http://127.0.0.1:7890"' "$conf_file" 2>/dev/null || { fail "U15" "HTTPS_PROXY missing in sccloud-proxy.conf"; ok_u15=0; }
grep -q '# existing user proxy' "$sb/home/.config/systemd/user/docker.service.d/http-proxy.conf" || { fail "U15" "existing http-proxy.conf was modified!"; ok_u15=0; }
grep -q -- '--user daemon-reload' "$slog" 2>/dev/null || { fail "U15" "systemctl --user daemon-reload not called"; ok_u15=0; }
grep -q -- '--user restart docker' "$slog" 2>/dev/null || { fail "U15" "systemctl --user restart docker not called"; ok_u15=0; }
[ "$(grep -Ec '^compose .* pull$' "$dlog")" -eq 2 ] || { fail "U15" "expected exactly 2 compose pull attempts"; ok_u15=0; }
[ "$ok_u15" = "1" ] && pass "U15: 交互确认 y 后自动写 sccloud-proxy.conf、重启 dockerd 并自动重试拉取成功"

# ---------------- U16: 交互式 pull 超时选择 N 不修改代理也不 build ----------------
sb=$(setup_sandbox u16)
dlog="$sb/docker.log"
slog="$sb/systemctl.log"
conf_file="$sb/home/.config/systemd/user/docker.service.d/sccloud-proxy.conf"
out=$(
  cd "$sb" && \
  printf 'n\n' | env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    SCCLOUD_ASSUME_TTY=1 \
    MOCK_DOCKER_LOG="$dlog" MOCK_SYSTEMCTL_LOG="$slog" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='dial tcp 1.2.3.4:443: i/o timeout' \
    MOCK_LOCAL_IMAGES="" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u16=1
[ "$rc" -ne 0 ] || { fail "U16" "expected non-zero exit when declining proxy sync"; ok_u16=0; }
[ ! -e "$conf_file" ] || { fail "U16" "sccloud-proxy.conf must not be written when user answers n"; ok_u16=0; }
if grep -q 'restart docker' "$slog" 2>/dev/null; then
  fail "U16" "systemctl restart must not be called when user answers n"
  ok_u16=0
fi
if grep -Eq '^compose .* build' "$dlog" 2>/dev/null; then
  fail "U16" "build must not be called"
  ok_u16=0
fi
[ "$ok_u16" = "1" ] && pass "U16: 交互回答 n 时不改配置、不重启 dockerd、不回退 build"

# ---------------- U17: 非交互终端 pull 超时不阻塞且提示 --sync-proxy ----------------
sb=$(setup_sandbox u17)
conf_file="$sb/home/.config/systemd/user/docker.service.d/sccloud-proxy.conf"
out=$(
  cd "$sb" && \
  env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='dial tcp 1.2.3.4:443: i/o timeout' \
    MOCK_LOCAL_IMAGES="" \
    sh ./start.sh </dev/null 2>&1
)
rc=$?
ok_u17=1
[ "$rc" -ne 0 ] || { fail "U17" "expected non-zero exit"; ok_u17=0; }
[ ! -e "$conf_file" ] || { fail "U17" "non-interactive run must not write sccloud-proxy.conf"; ok_u17=0; }
assert_contains "U17" "$out" "--sync-proxy" || ok_u17=0
[ "$ok_u17" = "1" ] && pass "U17: 非交互终端不阻塞等待输入，明确提示 --sync-proxy"

# ---------------- U18: --sync-proxy 显式同步与 --clear-proxy 对称清理 ----------------
sb=$(setup_sandbox u18)
slog="$sb/systemctl.log"
mkdir -p "$sb/home/.config/systemd/user/docker.service.d"
printf '# keep me\n' > "$sb/home/.config/systemd/user/docker.service.d/http-proxy.conf"
conf_file="$sb/home/.config/systemd/user/docker.service.d/sccloud-proxy.conf"
out_sync=$(
  cd "$sb" && \
  env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" NO_PROXY="10.0.0.0/8" \
    MOCK_SYSTEMCTL_LOG="$slog" MOCK_DOCKER_ROOTLESS=1 \
    MOCK_PULL_SUCCEED_ON_PROXY_FILE="$conf_file" \
    sh ./start.sh --sync-proxy 2>&1
)
rc_sync=$?
ok_u18=1
[ "$rc_sync" -eq 0 ] || { fail "U18" "--sync-proxy failed with rc=$rc_sync"; ok_u18=0; }
[ -f "$conf_file" ] || { fail "U18" "sccloud-proxy.conf missing after --sync-proxy"; ok_u18=0; }
grep -q 'Environment="NO_PROXY=localhost,127.0.0.1,::1,10.0.0.0/8"' "$conf_file" 2>/dev/null || { fail "U18" "NO_PROXY merge failed"; ok_u18=0; }

: > "$slog"
out_clear=$(
  cd "$sb" && \
  env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_SYSTEMCTL_LOG="$slog" MOCK_DOCKER_ROOTLESS=1 \
    sh ./start.sh --clear-proxy 2>&1
)
rc_clear=$?
[ "$rc_clear" -eq 0 ] || { fail "U18" "--clear-proxy failed with rc=$rc_clear"; ok_u18=0; }
[ ! -e "$conf_file" ] || { fail "U18" "sccloud-proxy.conf still exists after --clear-proxy"; ok_u18=0; }
grep -q '# keep me' "$sb/home/.config/systemd/user/docker.service.d/http-proxy.conf" || { fail "U18" "--clear-proxy must preserve existing http-proxy.conf"; ok_u18=0; }
grep -q -- '--user restart docker' "$slog" 2>/dev/null || { fail "U18" "--clear-proxy did not restart docker"; ok_u18=0; }
assert_contains "U18" "$out_sync" "已同步代理" || ok_u18=0
assert_contains "U18" "$out_clear" "恢复 Docker daemon 直连" || ok_u18=0
[ "$ok_u18" = "1" ] && pass "U18: --sync-proxy 合并 NO_PROXY 写入，--clear-proxy 仅清理 sccloud-proxy.conf"

# ---------------- U19: 非法代理 URL 拒绝写入 ----------------
sb=$(setup_sandbox u19)
conf_file="$sb/home/.config/systemd/user/docker.service.d/sccloud-proxy.conf"
out=$(
  cd "$sb" && \
  env -u XDG_CONFIG_HOME PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY='http://127.0.0.1:7890" bad' \
    MOCK_DOCKER_ROOTLESS=1 MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --sync-proxy 2>&1
)
rc=$?
ok_u19=1
[ "$rc" -ne 0 ] || { fail "U19" "expected invalid proxy URL to be rejected"; ok_u19=0; }
[ ! -e "$conf_file" ] || { fail "U19" "invalid proxy URL must not write drop-in file"; ok_u19=0; }
assert_contains "U19" "$out" "终端代理地址格式不合法" || ok_u19=0
[ "$ok_u19" = "1" ] && pass "U19: 含非法字符的代理 URL 被安全拦截，不破坏 systemd drop-in"

# ---------------- U20: 默认初始化创建 ./data/projects 脚手架与 .env PROJECTS_DATA_DIR ----------------
sb=$(setup_sandbox u20)
out=$(
  cd "$sb" && \
  PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u20=1
[ "$rc" -eq 0 ] || { fail "U20" "expected exit 0, got $rc"; ok_u20=0; }
[ -d "$sb/data/projects/users" ] || { fail "U20" "./data/projects/users missing"; ok_u20=0; }
[ -d "$sb/data/projects/_tmp/exports" ] || { fail "U20" "./data/projects/_tmp/exports missing"; ok_u20=0; }
[ -d "$sb/data/projects/_tmp/chunks" ] || { fail "U20" "./data/projects/_tmp/chunks missing"; ok_u20=0; }
[ -d "$sb/data/projects/_tmp/inspect" ] || { fail "U20" "./data/projects/_tmp/inspect missing"; ok_u20=0; }
grep -q '^PROJECTS_DATA_DIR=./data/projects$' "$sb/.env" || { fail "U20" "PROJECTS_DATA_DIR missing in .env"; ok_u20=0; }
assert_contains "U20" "$out" "项目数据目录：${sb}/data/projects" || ok_u20=0
[ "$ok_u20" = "1" ] && pass "U20: 一键启动自动初始化 ./data/projects/{users,_tmp/*} 并写入 PROJECTS_DATA_DIR"

# ---------------- U21: 非交互模式下检测到非空旧卷 sccloud_projects_data 拦截 compose up ----------------
sb=$(setup_sandbox u21)
dlog="$sb/docker.log"
out=$(
  cd "$sb" && \
  PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_LEGACY_PROJECTS_VOLUME=1 \
    sh ./start.sh --no-pull </dev/null 2>&1
)
rc=$?
ok_u21=1
[ "$rc" -ne 0 ] || { fail "U21" "expected non-zero exit when legacy volume not migrated"; ok_u21=0; }
assert_contains "U21" "$out" "sccloud_projects_data" || ok_u21=0
assert_contains "U21" "$out" "migrate-projects-dir" || ok_u21=0
if grep -Eq '^compose .* up -d' "$dlog" 2>/dev/null; then
  fail "U21" "compose up -d must NOT run when legacy volume migration is pending"
  ok_u21=0
fi
[ "$ok_u21" = "1" ] && pass "U21: 非交互模式检测到未迁移旧命名卷时安全拦截，不以空目录覆盖启动"

# ---------------- U22: 交互模式确认 y 自动将旧卷数据无损复制到 ./data/projects 后继续启动 ----------------
sb=$(setup_sandbox u22)
dlog="$sb/docker.log"
legacy_src="$sb/mock_legacy_vol"
mkdir -p "$legacy_src/6/0903"
printf 'legacy-ok\n' > "$legacy_src/6/0903/marker.txt"
out=$(
  cd "$sb" && \
  printf 'y\n' | PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    SCCLOUD_ASSUME_TTY=1 \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_LEGACY_PROJECTS_VOLUME=1 MOCK_LEGACY_VOLUME_SRC="$legacy_src" \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u22=1
[ "$rc" -eq 0 ] || { fail "U22" "expected exit 0 after interactive volume migration, got $rc"; ok_u22=0; }
[ -f "$sb/data/projects/6/0903/marker.txt" ] || { fail "U22" "migrated file missing in ./data/projects/6/0903/marker.txt"; ok_u22=0; }
grep -Eq '^compose .* up -d' "$dlog" || { fail "U22" "compose up -d should run after migration"; ok_u22=0; }
assert_contains "U22" "$out" "旧卷数据已复制到" || ok_u22=0
[ "$ok_u22" = "1" ] && pass "U22: 交互确认 y 后自动无损迁移旧命名卷到 ./data/projects 并启动服务"

# ---------------- U23: sccloud-ops.sh migrate-projects-dir 支持自定义目录且默认不重复覆盖 ----------------
sb=$(setup_sandbox u23)
dlog="$sb/docker.log"
legacy_src="$sb/mock_legacy_vol"
custom_dst="$sb/custom_projects_dir"
mkdir -p "$legacy_src/15/1118"
printf 'v1\n' > "$legacy_src/15/1118/data.txt"
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
out1=$(
  cd "$sb" && \
  PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    PROJECTS_DATA_DIR="$custom_dst" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_ALL_LOCAL_IMAGES=1 MOCK_LEGACY_PROJECTS_VOLUME=1 MOCK_LEGACY_VOLUME_SRC="$legacy_src" \
    sh ./scripts/sccloud-ops.sh migrate-projects-dir 2>&1
)
rc1=$?
printf 'v2\n' > "$legacy_src/15/1118/data.txt"
out2=$(
  cd "$sb" && \
  PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    PROJECTS_DATA_DIR="$custom_dst" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_ALL_LOCAL_IMAGES=1 MOCK_LEGACY_PROJECTS_VOLUME=1 MOCK_LEGACY_VOLUME_SRC="$legacy_src" \
    sh ./scripts/sccloud-ops.sh migrate-projects-dir 2>&1
)
rc2=$?
ok_u23=1
[ "$rc1" -eq 0 ] || { fail "U23" "first migrate failed rc=$rc1"; ok_u23=0; }
[ "$rc2" -eq 0 ] || { fail "U23" "second migrate failed rc=$rc2"; ok_u23=0; }
[ "$(cat "$custom_dst/15/1118/data.txt" 2>/dev/null || true)" = "v1" ] || { fail "U23" "second run without --force should not overwrite"; ok_u23=0; }
if grep -Fq 'cp -a /src/. /dst/' "$dlog" 2>/dev/null; then
  fail "U23" "must copy children instead of /src/. so /dst root ownership is preserved"
  ok_u23=0
fi
assert_contains "U23" "$out1" "迁移完成" || ok_u23=0
assert_contains "U23" "$out2" "已存在项目数据，跳过覆盖" || ok_u23=0
[ "$ok_u23" = "1" ] && pass "U23: sccloud-ops.sh migrate-projects-dir 迁移到自定义目录、保留根属主并幂等防覆盖"

# ---------------- U24: podman-docker Rootless 检测、代理继承与 compose rootless 叠加 ----------------
sb=$(setup_sandbox u24)
dlog="$sb/docker.log"
podman_store="$sb/podman-store"
mkdir -p "$podman_store"
out_doc=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_IS_PODMAN=1 MOCK_PODMAN_ROOTLESS=1 MOCK_PODMAN_GRAPH_ROOT="$podman_store" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --doctor 2>&1
)
rc_doc=$?
ok_u24=1
[ "$rc_doc" -eq 0 ] || { fail "U24" "--doctor failed under podman mock rc=$rc_doc"; ok_u24=0; }
assert_contains "U24" "$out_doc" "Docker(Podman 兼容) 就绪" || ok_u24=0
assert_contains "U24" "$out_doc" "模式=rootless" || ok_u24=0
assert_contains "U24" "$out_doc" "RootDir=${podman_store}" || ok_u24=0
assert_contains "U24" "$out_doc" "Podman 直接继承当前终端代理" || ok_u24=0
assert_not_contains "U24" "$out_doc" "Docker daemon 未配置代理" || ok_u24=0

out_up=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_IS_PODMAN=1 MOCK_PODMAN_ROOTLESS=1 MOCK_PODMAN_GRAPH_ROOT="$podman_store" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc_up=$?
[ "$rc_up" -eq 0 ] || { fail "U24" "start.sh --no-pull failed under podman mock rc=$rc_up"; ok_u24=0; }
assert_contains "U24" "$out_up" "服务已就绪" || ok_u24=0
assert_not_contains "U24" "$out_up" "Docker daemon 未配置代理" || ok_u24=0
grep -q -- '-f docker-compose.yml -f docker-compose.rootless.yml up -d' "$dlog" || { fail "U24" "rootless overlay not applied under rootless podman"; ok_u24=0; }
[ "$ok_u24" = "1" ] && pass "U24: podman-docker 正确识别 rootless/GraphRoot、免报 dockerd 代理错位并叠加 rootless 配置"

# ---------------- U25: Podman 状态仅显示 Up 时仍凭 Health=unhealthy 输出健康日志与容器日志 ----------------
sb=$(setup_sandbox u25)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_IS_PODMAN=1 MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_UP_RC=1 MOCK_PS_STATUS="Up 21 minutes" MOCK_PS_HEALTH="unhealthy" \
    MOCK_HEALTH_LOG_OUTPUT="SyntaxError: invalid syntax" \
    MOCK_SVC_LOGS="uvicorn running on 8000" \
    sh ./start.sh --no-pull 2>&1
)
rc=$?
ok_u25=1
[ "$rc" -ne 0 ] || { fail "U25" "expected non-zero exit when compose up fails"; ok_u25=0; }
assert_contains "U25" "$out" "health=unhealthy" || ok_u25=0
assert_contains "U25" "$out" "[healthcheck]" || ok_u25=0
assert_contains "U25" "$out" "SyntaxError: invalid syntax" || ok_u25=0
assert_contains "U25" "$out" "uvicorn running on 8000" || ok_u25=0
[ "$ok_u25" = "1" ] && pass "U25: diagnose_failure 在 Podman Status 不含 unhealthy 时仍输出探活与服务日志"

# ---------------- U26: docker-compose*.yml 中 CMD 健康检查数组元素不得含空白（防 Podman 切分） ----------------
ok_u26=1
if command -v python3 >/dev/null 2>&1; then
  hc_check=$(python3 - "$REPO_ROOT" <<'PY'
import ast, glob, os, re, sys
root = sys.argv[1]
bad = []
for path in sorted(glob.glob(os.path.join(root, "docker-compose*.yml"))):
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            m = re.match(r'^\s*test:\s*(\[.*\])\s*(?:#.*)?$', line)
            if not m:
                continue
            try:
                arr = ast.literal_eval(m.group(1))
            except Exception as exc:
                bad.append(f"{os.path.basename(path)}:{lineno}: parse error: {exc}")
                continue
            if isinstance(arr, list) and arr and arr[0] == "CMD":
                for item in arr[1:]:
                    if isinstance(item, str) and any(ch.isspace() for ch in item):
                        bad.append(f"{os.path.basename(path)}:{lineno}: CMD arg contains whitespace: {item!r}")
if bad:
    print("\n".join(bad))
    sys.exit(1)
PY
  ) || { fail "U26" "$hc_check"; ok_u26=0; }
else
  for cf in "$REPO_ROOT"/docker-compose*.yml; do
    [ -f "$cf" ] || continue
    if grep -nE '^[[:space:]]*test:[[:space:]]*\["CMD"' "$cf" | grep -qE '"[^"]*[[:space:]][^"]*"'; then
      fail "U26" "CMD healthcheck item contains whitespace in $cf"
      ok_u26=0
    fi
  done
fi
[ "$ok_u26" = "1" ] && pass "U26: docker-compose*.yml 中所有 CMD 健康检查参数均不含空白字符"

# ---------------- U27: pull 前预加载离线 R 镜像包并跳过远端拉取 r-engine ----------------
sb=$(setup_sandbox u27)
dlog="$sb/docker.log"
dyn_imgs="$sb/dyn_images"
mkdir -p "$sb/data"
printf 'dummy-tar' | gzip > "$sb/data/sccloud-r-engine-image.tar.gz"
light_five="ghcr.io/weilabcpu/sccloud-frontend:latest ghcr.io/weilabcpu/sccloud-backend:latest nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_LOCAL_IMAGES="$light_five" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    MOCK_LOAD_TAG="sccloud-r-engine:latest" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u27=1
[ "$rc" -eq 0 ] || { fail "U27" "expected exit 0, got $rc"; ok_u27=0; }
assert_contains "U27" "$out" "从 data/sccloud-r-engine-image.tar.gz 加载 R 镜像" || ok_u27=0
assert_contains "U27" "$out" "跳过远端拉取 r-engine" || ok_u27=0
grep -Eq '^compose .* pull web frontend backend db redis$' "$dlog" 2>/dev/null || { fail "U27" "expected selective pull without r-engine"; ok_u27=0; }
load_line=$(grep -n '^load$' "$dlog" 2>/dev/null | head -n 1 | cut -d: -f1)
pull_line=$(grep -n '^compose .* pull' "$dlog" 2>/dev/null | head -n 1 | cut -d: -f1)
if [ -z "$load_line" ] || [ -z "$pull_line" ] || [ "$load_line" -ge "$pull_line" ]; then
  fail "U27" "expected docker load before compose pull (load=$load_line pull=$pull_line)"
  ok_u27=0
fi
[ "$ok_u27" = "1" ] && pass "U27: 存在离线 R 镜像包时在 pull 前自动加载并跳过远端拉取 r-engine"

# ---------------- U28: 首次全量拉取前输出体积与断点续传提示 ----------------
sb=$(setup_sandbox u28)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_PULL_RC=1 MOCK_LOCAL_IMAGES="" \
    sh ./start.sh 2>&1
)
rc=$?
ok_u28=1
[ "$rc" -ne 0 ] || { fail "U28" "expected non-zero exit on pull failure"; ok_u28=0; }
assert_contains "U28" "$out" "3.6GB" || ok_u28=0
assert_contains "U28" "$out" "3.15GB" || ok_u28=0
assert_contains "U28" "$out" "断点续传" || ok_u28=0
[ "$ok_u28" = "1" ] && pass "U28: 首次全量拉取前明确提示 3.6GB/3.15GB 体积与断点续传说明"

# ---------------- U29: --mirror 走镜像站拉取并 retag，跳过已缓存的固定基础镜像 ----------------
sb=$(setup_sandbox u29)
dlog="$sb/docker.log"
slog="$sb/systemctl.log"
dyn_imgs="$sb/dyn_images"
base_three="nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_SYSTEMCTL_LOG="$slog" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    sh ./start.sh --mirror https://ghcr.nju.edu.cn/ 2>&1
)
rc=$?
ok_u29=1
[ "$rc" -eq 0 ] || { fail "U29" "expected exit 0, got $rc"; ok_u29=0; }
grep -Fxq 'pull ghcr.nju.edu.cn/weilabcpu/sccloud-frontend:latest' "$dlog" || { fail "U29" "frontend mirror pull missing"; ok_u29=0; }
grep -Fxq 'tag ghcr.nju.edu.cn/weilabcpu/sccloud-frontend:latest ghcr.io/weilabcpu/sccloud-frontend:latest' "$dlog" || { fail "U29" "frontend retag missing"; ok_u29=0; }
grep -Fxq 'rmi ghcr.nju.edu.cn/weilabcpu/sccloud-frontend:latest' "$dlog" || { fail "U29" "frontend temporary mirror tag cleanup missing"; ok_u29=0; }
grep -Fxq 'pull ghcr.nju.edu.cn/weilabcpu/sccloud-backend:latest' "$dlog" || { fail "U29" "backend mirror pull missing"; ok_u29=0; }
grep -Fxq 'rmi ghcr.nju.edu.cn/weilabcpu/sccloud-backend:latest' "$dlog" || { fail "U29" "backend temporary mirror tag cleanup missing"; ok_u29=0; }
grep -Fxq 'pull ghcr.nju.edu.cn/weilabcpu/sccloud-r-engine:latest' "$dlog" || { fail "U29" "r-engine mirror pull missing"; ok_u29=0; }
grep -Fxq 'rmi ghcr.nju.edu.cn/weilabcpu/sccloud-r-engine:latest' "$dlog" || { fail "U29" "r-engine temporary mirror tag cleanup missing"; ok_u29=0; }
if grep -Eq '^compose .* pull' "$dlog" 2>/dev/null; then
  fail "U29" "cached pinned base images should not trigger compose pull"
  ok_u29=0
fi
if [ -s "$slog" ]; then
  fail "U29" "--mirror must not restart dockerd via systemctl"
  ok_u29=0
fi
[ "$ok_u29" = "1" ] && pass "U29: --mirror 走镜像站拉取并自动 retag，跳过已缓存基础镜像且不重启 dockerd"

# ---------------- U30: 多镜像站按序故障转移、全失败自动回退直连 ghcr.io，且拒绝非法镜像站字符 ----------------
sb=$(setup_sandbox u30)
dlog="$sb/docker.log"
dyn_imgs="$sb/dyn_images"
base_three="nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"
# 1) 主镜像站失败，自动切换到备用镜像站并 retag，不走直连 ghcr.io
out_failover=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    MOCK_PULL_FAIL_PATTERN='^ghcr\.nju\.edu\.cn/' \
    sh ./start.sh --mirror "https://ghcr.nju.edu.cn/, ghcr.1ms.run" 2>&1
)
rc_failover=$?
ok_u30=1
[ "$rc_failover" -eq 0 ] || { fail "U30" "expected failover to backup mirror to succeed, got $rc_failover"; ok_u30=0; }
assert_contains "U30" "$out_failover" "尝试下一个候选源" || ok_u30=0
grep -Fxq 'pull ghcr.1ms.run/weilabcpu/sccloud-backend:latest' "$dlog" || { fail "U30" "backup mirror pull missing"; ok_u30=0; }
grep -Fxq 'tag ghcr.1ms.run/weilabcpu/sccloud-backend:latest ghcr.io/weilabcpu/sccloud-backend:latest' "$dlog" || { fail "U30" "backup mirror retag missing"; ok_u30=0; }
if grep -Fxq 'pull ghcr.io/weilabcpu/sccloud-backend:latest' "$dlog"; then
  fail "U30" "should not fall back to direct ghcr.io when backup mirror succeeded"
  ok_u30=0
fi

# 2) 全部镜像站均失败时，自动回退直连 ghcr.io
: > "$dlog"
: > "$dyn_imgs"
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    MOCK_PULL_FAIL_PATTERN='^(ghcr\.nju\.edu\.cn|ghcr\.1ms\.run)/' \
    sh ./start.sh --mirror ghcr.nju.edu.cn,ghcr.1ms.run 2>&1
)
rc=$?
[ "$rc" -eq 0 ] || { fail "U30" "expected fallback to direct ghcr.io to succeed, got $rc"; ok_u30=0; }
assert_contains "U30" "$out" "自动回退直连" || ok_u30=0
grep -Fxq 'pull ghcr.io/weilabcpu/sccloud-backend:latest' "$dlog" || { fail "U30" "direct fallback pull missing"; ok_u30=0; }

bad_out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --mirror 'bad mirror;rm -rf /' 2>&1
)
bad_rc=$?
[ "$bad_rc" -ne 0 ] || { fail "U30" "expected invalid mirror host to be rejected"; ok_u30=0; }
assert_contains "U30" "$bad_out" "GHCR_MIRROR 格式不合法" || ok_u30=0
[ "$ok_u30" = "1" ] && pass "U30: 多镜像站按序故障转移、全失败自动回退直连 ghcr.io，且拒绝非法镜像站字符"

# ---------------- U31: --upgrade 活跃任务安全闸门与 --force-upgrade 放行 ----------------
sb=$(setup_sandbox u31)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
dlog="$sb/docker.log"
out_block=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_ACTIVE_TASKS=2 \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_block=$?
ok_u31=1
[ "$rc_block" -eq 75 ] || { fail "U31" "expected --upgrade to exit 75 when active tasks > 0, got $rc_block"; ok_u31=0; }
assert_contains "U31" "$out_block" "检测到 2 个正在运行或排队中的任务" || ok_u31=0
if grep -Eq '^compose .* (pull|up)' "$dlog" 2>/dev/null; then
  fail "U31" "blocked --upgrade must not pull or restart containers"
  ok_u31=0
fi

: > "$dlog"
out_force=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_ACTIVE_TASKS=2 \
    sh ./start.sh --upgrade --force-upgrade --no-git-pull 2>&1
)
rc_force=$?
[ "$rc_force" -eq 0 ] || { fail "U31" "expected --upgrade --force-upgrade to succeed, got $rc_force"; ok_u31=0; }
assert_contains "U31" "$out_force" "已按 --force-upgrade 强制升级" || ok_u31=0
[ "$ok_u31" = "1" ] && pass "U31: --upgrade 在存在活跃任务时安全拦截，显式 --force-upgrade 可放行"

# ---------------- U32: --upgrade 自动热备数据库、保存回滚快照，且备份失败即中止 ----------------
sb=$(setup_sandbox u32)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
dlog="$sb/docker.log"
out_fail=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_DB_DUMP_RC=1 \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_fail=$?
ok_u32=1
[ "$rc_fail" -ne 0 ] || { fail "U32" "expected --upgrade to abort when mariadb-dump fails"; ok_u32=0; }
assert_contains "U32" "$out_fail" "升级前数据库备份失败" || ok_u32=0
if grep -Eq '^compose .* (pull|up)' "$dlog" 2>/dev/null; then
  fail "U32" "must not pull/up after backup failure"
  ok_u32=0
fi

: > "$dlog"
out_ok=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_ok=$?
[ "$rc_ok" -eq 0 ] || { fail "U32" "expected --upgrade with backup to succeed, got $rc_ok"; ok_u32=0; }
backup_sql=$(find "$sb/data/backups" -maxdepth 1 -name 'sccloud-*.sql' 2>/dev/null | head -n 1 || true)
[ -n "$backup_sql" ] && [ -s "$backup_sql" ] || { fail "U32" "expected non-empty SQL backup in ./data/backups/"; ok_u32=0; }
# shellcheck disable=SC2012
bk_perm=$(ls -l "$backup_sql" 2>/dev/null | awk '{print $1}')
case "$bk_perm" in
  -rw-------*) ;;
  *) fail "U32" "SQL backup perm should be 600, got $bk_perm"; ok_u32=0 ;;
esac
snap="$sb/data/backups/last-upgrade-snapshot.env"
[ -f "$snap" ] || { fail "U32" "last-upgrade-snapshot.env missing"; ok_u32=0; }
grep -q '^PREV_BACKEND_IMAGE_ID=sha256:mock-' "$snap" 2>/dev/null || { fail "U32" "PREV_BACKEND_IMAGE_ID missing in snapshot"; ok_u32=0; }
grep -Eq 'mariadb-dump .* -uroot ' "$dlog" 2>/dev/null || { fail "U32" "expected mariadb-dump to use -uroot when db-root-password is present"; ok_u32=0; }
assert_contains "U32" "$out_ok" "升级前数据库备份完成" || ok_u32=0
[ "$ok_u32" = "1" ] && pass "U32: --upgrade 自动导出 600 权限 SQL 备份并记录升级前镜像快照，备库失败即中止"

# ---------------- U33: --upgrade 拦截脏工作区/非 main 分支，干净 main 正常 fast-forward ----------------
if command -v git >/dev/null 2>&1; then
  sb=$(setup_sandbox u33)
  (cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
  origin_repo="$TMP_BASE/u33-origin.git"
  git init --bare "$origin_repo" >/dev/null 2>&1
  (
    cd "$sb" && \
    git init -b main >/dev/null 2>&1 && \
    git config user.email test@example.com && \
    git config user.name Tester && \
    git add .env.example docker-compose.yml start.sh && \
    git commit -m "init" >/dev/null 2>&1 && \
    git remote add origin "$origin_repo" && \
    git push -u origin main >/dev/null 2>&1
  )
  ok_u33=1
  # 1) 脏工作区拦截
  printf '\n# dirty\n' >> "$sb/docker-compose.yml"
  out_dirty=$(
    cd "$sb" && \
    env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
      MOCK_ALL_LOCAL_IMAGES=1 \
      sh ./start.sh --upgrade --skip-backup 2>&1
  )
  rc_dirty=$?
  [ "$rc_dirty" -ne 0 ] || { fail "U33" "expected dirty tree to be rejected"; ok_u33=0; }
  assert_contains "U33" "$out_dirty" "检测到未提交的本地代码改动" || ok_u33=0
  (cd "$sb" && git checkout -- docker-compose.yml >/dev/null 2>&1)

  # 2) 非 main 分支拦截
  (cd "$sb" && git checkout -b feat/other >/dev/null 2>&1)
  out_branch=$(
    cd "$sb" && \
    env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
      MOCK_ALL_LOCAL_IMAGES=1 \
      sh ./start.sh --upgrade --skip-backup 2>&1
  )
  rc_branch=$?
  [ "$rc_branch" -ne 0 ] || { fail "U33" "expected non-main branch to be rejected"; ok_u33=0; }
  assert_contains "U33" "$out_branch" "当前 Git 分支为 'feat/other'" || ok_u33=0

  # 3) 干净 main 正常快进拉取
  (cd "$sb" && git checkout main >/dev/null 2>&1)
  out_clean=$(
    cd "$sb" && \
    env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
      MOCK_ALL_LOCAL_IMAGES=1 \
      sh ./start.sh --upgrade --skip-backup 2>&1
  )
  rc_clean=$?
  [ "$rc_clean" -eq 0 ] || { fail "U33" "expected clean main upgrade to succeed"; ok_u33=0; }
  assert_contains "U33" "$out_clean" "代码已是最新" || ok_u33=0
  [ "$ok_u33" = "1" ] && pass "U33: --upgrade 拒绝脏工作区与非 main 分支，干净 main 正常同步"
else
  pass "U33: (skipped - git not available)"
fi

# ---------------- U34: --upgrade 忽略过期离线 R 包且远端拉取失败时不静默用旧缓存重启 ----------------
sb=$(setup_sandbox u34)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
mkdir -p "$sb/data"
printf 'old-r-tar' | gzip > "$sb/data/sccloud-r-engine-image.tar.gz"
dlog="$sb/docker.log"
out_ok=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --upgrade --skip-backup --no-git-pull 2>&1
)
rc_ok=$?
ok_u34=1
[ "$rc_ok" -eq 0 ] || { fail "U34" "expected upgrade to succeed ignoring tar, got $rc_ok"; ok_u34=0; }
assert_contains "U34" "$out_ok" "升级模式已自动忽略" || ok_u34=0
if grep -q '^load$' "$dlog" 2>/dev/null; then
  fail "U34" "--upgrade must never docker load stale offline tar"
  ok_u34=0
fi
grep -Eq '^compose .* pull$' "$dlog" 2>/dev/null || { fail "U34" "--upgrade must pull all images including r-engine"; ok_u34=0; }

: > "$dlog"
out_fail=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_PULL_RC=1 MOCK_PULL_MSG='dial tcp 1.2.3.4:443: i/o timeout' \
    sh ./start.sh --upgrade --skip-backup --no-git-pull 2>&1
)
rc_fail=$?
[ "$rc_fail" -ne 0 ] || { fail "U34" "expected --upgrade to fail when pull fails even if local cache exists"; ok_u34=0; }
assert_contains "U34" "$out_fail" "升级模式要求远端拉取最新镜像成功" || ok_u34=0
if grep -Eq '^compose .* up' "$dlog" 2>/dev/null; then
  fail "U34" "--upgrade must not restart containers after pull failure"
  ok_u34=0
fi
[ "$ok_u34" = "1" ] && pass "U34: --upgrade 忽略旧离线 R 包，且远端拉取失败时绝不用本地旧镜像假升级"

# ---------------- U35: --upgrade 校验 r-engine-worker 就绪（失败时输出回滚提示） ----------------
sb=$(setup_sandbox u35)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_WORKER_PS_STATUS="Exited (1) 2 seconds ago" \
    MOCK_WORKER_LOGS_SET=1 MOCK_WORKER_LOGS="fatal: redis auth failed" \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc=$?
ok_u35=1
[ "$rc" -ne 0 ] || { fail "U35" "expected --upgrade to fail when r-engine-worker exited"; ok_u35=0; }
assert_contains "U35" "$out" "r-engine-worker 未进入 BRPOP 就绪状态" || ok_u35=0
assert_contains "U35" "$out" "升级回滚参考" || ok_u35=0
assert_contains "U35" "$out" "last-upgrade-snapshot.env" || ok_u35=0
[ "$ok_u35" = "1" ] && pass "U35: --upgrade 捕获 r-engine-worker 异常退出并输出回滚参考"

# ---------------- U36: 首次初始化打印默认密码，存量重启与 --upgrade 不再明文泄露密码 ----------------
sb=$(setup_sandbox u36)
out_fresh=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc_fresh=$?
ok_u36=1
[ "$rc_fresh" -eq 0 ] || { fail "U36" "fresh start failed rc=$rc_fresh"; ok_u36=0; }
assert_contains "U36" "$out_fresh" "密码：admin123" || ok_u36=0

out_existing=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc_existing=$?
[ "$rc_existing" -eq 0 ] || { fail "U36" "existing restart failed rc=$rc_existing"; ok_u36=0; }
assert_not_contains "U36" "$out_existing" "admin123" || ok_u36=0
assert_contains "U36" "$out_existing" "沿用数据库现有账号" || ok_u36=0

out_upgrade=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --upgrade --skip-backup --no-git-pull 2>&1
)
rc_upgrade=$?
[ "$rc_upgrade" -eq 0 ] || { fail "U36" "upgrade failed rc=$rc_upgrade"; ok_u36=0; }
assert_not_contains "U36" "$out_upgrade" "admin123" || ok_u36=0

# 存量部署仅缺少某个非管理员密钥、重新触发 setup-wizard 时也不应泄露管理员密码
rm -f "$sb/secrets/redis-password"
out_repair=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc_repair=$?
[ "$rc_repair" -eq 0 ] || { fail "U36" "repair missing secret failed rc=$rc_repair"; ok_u36=0; }
assert_not_contains "U36" "$out_repair" "admin123" || ok_u36=0
assert_contains "U36" "$out_repair" "沿用数据库现有账号" || ok_u36=0
# 存量部署即使同时缺少 .env 与 bootstrap-admin-password（但保留其他密钥），也不应误判为全新安装
rm -f "$sb/.env" "$sb/secrets/bootstrap-admin-password"
out_repair2=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --no-pull 2>&1
)
rc_repair2=$?
[ "$rc_repair2" -eq 0 ] || { fail "U36" "repair missing .env+admin secret failed rc=$rc_repair2"; ok_u36=0; }
assert_not_contains "U36" "$out_repair2" "admin123" || ok_u36=0
assert_contains "U36" "$out_repair2" "沿用数据库现有账号" || ok_u36=0
[ "$ok_u36" = "1" ] && pass "U36: 仅首次初始化打印默认管理员密码，存量重启、补齐缺失配置/密钥与 --upgrade 均不明文打印"

# ---------------- U37: sccloud-ops.sh upgrade 委托给 start.sh --upgrade ----------------
sb=$(setup_sandbox u37)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
out=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./scripts/sccloud-ops.sh upgrade --skip-backup --no-git-pull 2>&1
)
rc=$?
ok_u37=1
[ "$rc" -eq 0 ] || { fail "U37" "sccloud-ops.sh upgrade failed rc=$rc"; ok_u37=0; }
assert_contains "U37" "$out" "scCloud 一键安全升级" || ok_u37=0
[ "$ok_u37" = "1" ] && pass "U37: sccloud-ops.sh upgrade 正确委托给 start.sh --upgrade"

# ---------------- U38: --upgrade --no-pull 直接拒绝，--upgrade --build 允许本地构建升级 ----------------
sb=$(setup_sandbox u38)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
dlog="$sb/docker.log"
out_nopull=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --upgrade --no-pull --skip-backup --no-git-pull 2>&1
)
rc_nopull=$?
ok_u38=1
[ "$rc_nopull" -ne 0 ] || { fail "U38" "expected --upgrade --no-pull to fail"; ok_u38=0; }
assert_contains "U38" "$out_nopull" "不能与 --no-pull 同时使用" || ok_u38=0
if grep -Eq '^compose .* up' "$dlog" 2>/dev/null; then
  fail "U38" "--upgrade --no-pull must not call compose up"
  ok_u38=0
fi

: > "$dlog"
out_build=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 MOCK_BUILD_RC=0 \
    sh ./start.sh --upgrade --build --skip-backup --no-git-pull 2>&1
)
rc_build=$?
[ "$rc_build" -eq 0 ] || { fail "U38" "expected --upgrade --build to succeed, got $rc_build"; ok_u38=0; }
grep -Eq '^compose .* build$' "$dlog" 2>/dev/null || { fail "U38" "expected compose build in --upgrade --build"; ok_u38=0; }
assert_contains "U38" "$out_build" "服务已就绪" || ok_u38=0
[ "$ok_u38" = "1" ] && pass "U38: --upgrade --no-pull 在重建前明确拒绝，--upgrade --build 正常构建升级"

# ---------------- U39: 数据库容器未运行时 --upgrade 必须拦截（不可静默跳过检查与备库） ----------------
sb=$(setup_sandbox u39)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
dlog="$sb/docker.log"
ok_u39=1

out_db_down=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_DB_PS_STATUS="Exited (0) 3 minutes ago" \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_db_down=$?
[ "$rc_db_down" -eq 1 ] || { fail "U39" "expected --upgrade to exit 1 when db is stopped, got $rc_db_down"; ok_u39=0; }
assert_contains "U39" "$out_db_down" "无法确认是否存在活跃任务" || ok_u39=0
if grep -Eq '^compose .* (pull|up)' "$dlog" 2>/dev/null; then
  fail "U39" "must not pull or compose up when db is stopped"
  ok_u39=0
fi

: > "$dlog"
out_db_nobk=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_DB_PS_STATUS="Exited (0) 3 minutes ago" \
    sh ./start.sh --upgrade --force-upgrade --no-git-pull 2>&1
)
rc_db_nobk=$?
[ "$rc_db_nobk" -ne 0 ] || { fail "U39" "expected --upgrade --force-upgrade without --skip-backup to fail when db is stopped"; ok_u39=0; }
assert_contains "U39" "$out_db_nobk" "无法完成升级前数据库备份" || ok_u39=0
if grep -Eq '^compose .* (pull|up)' "$dlog" 2>/dev/null; then
  fail "U39" "must not pull or compose up when db backup cannot run"
  ok_u39=0
fi

: > "$dlog"
out_db_override=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_DB_PS_STATUS="Exited (0) 3 minutes ago" \
    sh ./start.sh --upgrade --force-upgrade --skip-backup --no-git-pull 2>&1
)
rc_db_override=$?
[ "$rc_db_override" -eq 0 ] || { fail "U39" "expected explicit --force-upgrade --skip-backup to proceed, got $rc_db_override"; ok_u39=0; }
assert_contains "U39" "$out_db_override" "服务已就绪" || ok_u39=0
[ "$ok_u39" = "1" ] && pass "U39: 数据库未运行时 --upgrade 强制拦截，仅同时显式 --force-upgrade --skip-backup 才放行"

# ---------------- U40: 拉取镜像期间新提交任务在重建前被停入口复查捕获，并自动恢复 web ----------------
sb=$(setup_sandbox u40)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
dlog="$sb/docker.log"
seq_file="$sb/active_tasks_seq.txt"
printf '0\n1\n' > "$seq_file"
out_u40=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_ACTIVE_TASKS_SEQ_FILE="$seq_file" \
    sh ./start.sh --upgrade --skip-backup --no-git-pull 2>&1
)
rc_u40=$?
ok_u40=1
[ "$rc_u40" -eq 75 ] || { fail "U40" "expected upgrade to exit 75 when second active-task check sees new task, got $rc_u40"; ok_u40=0; }
assert_contains "U40" "$out_u40" "暂停 web 入口并复查活跃任务" || ok_u40=0
assert_contains "U40" "$out_u40" "已恢复 web 入口并中止升级" || ok_u40=0
grep -Eq '^compose .* stop web$' "$dlog" 2>/dev/null || { fail "U40" "expected compose stop web before recheck"; ok_u40=0; }
grep -Eq '^compose .* start web$' "$dlog" 2>/dev/null || { fail "U40" "expected compose start web to restore ingress on abort"; ok_u40=0; }
if grep -Eq '^compose .* up -d' "$dlog" 2>/dev/null; then
  fail "U40" "must not run compose up -d after post-pull active task check fails"
  ok_u40=0
fi

: > "$dlog"
out_u40_upfail=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_UP_RC=1 \
    sh ./start.sh --upgrade --skip-backup --no-git-pull 2>&1
)
rc_u40_upfail=$?
[ "$rc_u40_upfail" -ne 0 ] || { fail "U40" "expected upgrade to fail when compose up -d fails"; ok_u40=0; }
assert_contains "U40" "$out_u40_upfail" "尝试自动恢复原 web 入口" || ok_u40=0
grep -Eq '^compose .* start web$' "$dlog" 2>/dev/null || { fail "U40" "expected compose start web when compose up -d fails"; ok_u40=0; }
[ "$ok_u40" = "1" ] && pass "U40: 重建前暂停 web 并二次复查任务，遇新任务或 compose up 失败均自动恢复 web"

# ---------------- U41: GHCR 镜像站三业务镜像并行拉取，且任一失败能正确透传失败状态 ----------------
sb=$(setup_sandbox u41)
dlog="$sb/docker.log"
dyn_imgs="$sb/dyn_images"
overlap_dir="$sb/pull-overlap"
base_three="nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"
out_u41=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    MOCK_PULL_OVERLAP_DIR="$overlap_dir" \
    sh ./start.sh --mirror ghcr.nju.edu.cn 2>&1
)
rc_u41=$?
ok_u41=1
[ "$rc_u41" -eq 0 ] || { fail "U41" "expected parallel mirror pull to succeed, got $rc_u41"; ok_u41=0; }
max_conc=$(sort -rn "${overlap_dir}/counts.log" 2>/dev/null | head -n 1 || echo 0)
[ "${max_conc:-0}" -ge 2 ] || { fail "U41" "expected parallel pull concurrency >= 2, observed max=${max_conc:-0}"; ok_u41=0; }
assert_contains "U41" "$out_u41" "并行拉取业务镜像" || ok_u41=0

# 并行拉取中仅 r-engine 失败（且 --upgrade 禁止本地旧缓存兜底），必须返回非零且不重建容器
: > "$dlog"
: > "$dyn_imgs"
out_u41_fail=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_DOCKER_LOG="$dlog" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    MOCK_PULL_FAIL_PATTERN='sccloud-r-engine' \
    sh ./start.sh --upgrade --skip-backup --no-git-pull --mirror ghcr.nju.edu.cn 2>&1
)
rc_u41_fail=$?
[ "$rc_u41_fail" -ne 0 ] || { fail "U41" "expected partial parallel pull failure to abort --upgrade"; ok_u41=0; }
assert_contains "U41" "$out_u41_fail" "升级模式要求远端拉取最新镜像成功" || ok_u41=0
if grep -Eq '^compose .* up' "$dlog" 2>/dev/null; then
  fail "U41" "must not run compose up when one parallel pull failed"
  ok_u41=0
fi
[ "$ok_u41" = "1" ] && pass "U41: GHCR 镜像站三业务镜像真正并行拉取，且任一并行任务失败即中止升级"

# ---------------- U42: --upgrade 数据库备份自动轮转清理（保留快照与无关文件，支持 KEEP=0 禁用） ----------------
sb=$(setup_sandbox u42)
(cd "$sb" && PATH="$sb/fake-bin:$PATH" sh ./scripts/setup-wizard.sh >/dev/null 2>&1)
mkdir -p "$sb/data/backups"
printf 'old1\n' > "$sb/data/backups/sccloud-sccloud_v2-20261201-090000.sql"
printf 'old2\n' > "$sb/data/backups/sccloud-sccloud_v2-20261202-090000.sql"
printf 'old3\n' > "$sb/data/backups/sccloud-sccloud_v2-20261203-090000.sql"
printf 'old4\n' > "$sb/data/backups/sccloud-sccloud_v2-20261204-090000.sql"
printf 'keep me\n' > "$sb/data/backups/manual-note.txt"
out_u42=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    SCCLOUD_DB_BACKUP_KEEP=3 \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_u42=$?
ok_u42=1
[ "$rc_u42" -eq 0 ] || { fail "U42" "expected upgrade with backup pruning to succeed, got $rc_u42"; ok_u42=0; }
assert_contains "U42" "$out_u42" "已清理 2 份旧数据库备份（保留最近 3 份）" || ok_u42=0
sql_cnt=$(find "$sb/data/backups" -maxdepth 1 -type f -name 'sccloud-*.sql' | wc -l | tr -d ' ')
[ "$sql_cnt" -eq 3 ] || { fail "U42" "expected 3 SQL backups remaining, got $sql_cnt"; ok_u42=0; }
[ ! -e "$sb/data/backups/sccloud-sccloud_v2-20261201-090000.sql" ] || { fail "U42" "oldest backup 20261201 should be pruned"; ok_u42=0; }
[ ! -e "$sb/data/backups/sccloud-sccloud_v2-20261202-090000.sql" ] || { fail "U42" "second oldest backup 20261202 should be pruned"; ok_u42=0; }
[ -f "$sb/data/backups/sccloud-sccloud_v2-20261203-090000.sql" ] || { fail "U42" "recent backup 20261203 should be kept"; ok_u42=0; }
[ -f "$sb/data/backups/sccloud-sccloud_v2-20261204-090000.sql" ] || { fail "U42" "recent backup 20261204 should be kept"; ok_u42=0; }
[ -f "$sb/data/backups/last-upgrade-snapshot.env" ] || { fail "U42" "snapshot file must be preserved"; ok_u42=0; }
[ -f "$sb/data/backups/manual-note.txt" ] || { fail "U42" "unrelated file must be preserved"; ok_u42=0; }

# KEEP=0 时禁用清理
printf 'old0\n' > "$sb/data/backups/sccloud-sccloud_v2-20261130-090000.sql"
out_u42_zero=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    SCCLOUD_DB_BACKUP_KEEP=0 \
    sh ./start.sh --upgrade --no-git-pull 2>&1
)
rc_u42_zero=$?
[ "$rc_u42_zero" -eq 0 ] || { fail "U42" "expected upgrade with KEEP=0 to succeed, got $rc_u42_zero"; ok_u42=0; }
[ -f "$sb/data/backups/sccloud-sccloud_v2-20261130-090000.sql" ] || { fail "U42" "KEEP=0 must not prune old backups"; ok_u42=0; }
assert_not_contains "U42" "$out_u42_zero" "已清理" || ok_u42=0
[ "$ok_u42" = "1" ] && pass "U42: --upgrade 按 SCCLOUD_DB_BACKUP_KEEP 轮转清理旧 SQL 备份，保留快照且 KEEP=0 禁用清理"

# ---------------- U43: 配置 GHCR_MIRROR 时降噪代理警告，--doctor 与拉取失败仍输出完整指引 ----------------
sb=$(setup_sandbox u43)
base_three="nginx:alpine@sha256:db35bfc6b2951e7f8a72db5db120288c127ffaeeb4a6d4b95a26fead017d5913 mariadb:11@sha256:2439dcd7d14010ecd1ff7a4e1c5abe8e208c34fe35290744deeeaac3569043c3 redis:7-alpine@sha256:ff02b58f971e7d7d156a1267e283fcbbeee91773b6aa36c49dac28ecfe28eadf"
dyn_imgs="$sb/dyn_images"
ok_u43=1

# 1) 正常走镜像站成功：单行提示，不刷 15 行 sccloud-proxy.conf 指引
out_u43_ok=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_DYNAMIC_IMAGES_FILE="$dyn_imgs" \
    sh ./start.sh --mirror ghcr.nju.edu.cn 2>&1
)
rc_u43_ok=$?
[ "$rc_u43_ok" -eq 0 ] || { fail "U43" "expected mirror run with shell proxy to succeed, got $rc_u43_ok"; ok_u43=0; }
assert_contains "U43" "$out_u43_ok" "跳过代理指引" || ok_u43=0
assert_not_contains "U43" "$out_u43_ok" "sccloud-proxy.conf" || ok_u43=0

# 2) --doctor 体检仍展示完整代理错位告警
out_u43_doc=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_ALL_LOCAL_IMAGES=1 \
    sh ./start.sh --doctor --mirror ghcr.nju.edu.cn 2>&1
)
rc_u43_doc=$?
[ "$rc_u43_doc" -eq 0 ] || { fail "U43" "expected --doctor with mirror to succeed, got $rc_u43_doc"; ok_u43=0; }
assert_contains "U43" "$out_u43_doc" "Docker daemon 未配置代理" || ok_u43=0
assert_contains "U43" "$out_u43_doc" "sccloud-proxy.conf" || ok_u43=0

# 3) 真正拉取超时失败时，诊断仍输出完整 sccloud-proxy.conf 指引
out_u43_fail=$(
  cd "$sb" && \
  env PATH="$sb/fake-bin:$PATH" HOME="$sb/home" \
    HTTPS_PROXY="http://127.0.0.1:7890" \
    MOCK_DOCKER_ROOTLESS=1 MOCK_DOCKER_HTTP_PROXY="" MOCK_DOCKER_HTTPS_PROXY="" \
    MOCK_LOCAL_IMAGES="$base_three" \
    MOCK_PULL_FAIL_PATTERN='.*' \
    sh ./start.sh --mirror ghcr.nju.edu.cn </dev/null 2>&1
)
rc_u43_fail=$?
[ "$rc_u43_fail" -ne 0 ] || { fail "U43" "expected pull failure to exit non-zero"; ok_u43=0; }
assert_contains "U43" "$out_u43_fail" "sccloud-proxy.conf" || ok_u43=0
[ "$ok_u43" = "1" ] && pass "U43: 已配 GHCR_MIRROR 时正常启动降噪为单行提示，--doctor 与拉取失败仍输出完整代理指引"

echo ""
printf 'Summary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
[ "$FAIL_COUNT" -eq 0 ]
