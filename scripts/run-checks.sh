#!/bin/sh
# scCloud 统一治理与验证入口（支持 dash/bash，安全探测可选语言运行时）
set -eu

REPO_ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO_ROOT"

echo "=== [1/5] Static contracts & protected-paths gate unit tests ==="
python3 -m unittest discover -s tests -p 'test_*.py' -v

echo "=== [2/5] Deploy scripts POSIX unit tests ==="
sh ./tests/test_start_sh.sh

echo "=== [3/5] Backend pytest ==="
if python3 -c "import pytest, fastapi, bcrypt, sqlalchemy" >/dev/null 2>&1; then
  (cd backend && python3 -m pytest -q)
else
  echo "[SKIP] Not run: local python3 lacks backend test deps (pytest/fastapi/bcrypt); runs in backend CI."
fi

echo "=== [4/5] Frontend TypeScript typecheck ==="
if [ -x frontend/node_modules/.bin/tsc ] && command -v npm >/dev/null 2>&1; then
  (cd frontend && npm run typecheck)
else
  echo "[SKIP] Not run: frontend/node_modules not installed locally; runs in frontend CI."
fi

echo "=== [5/5] R SCENIC output & matrix contract ==="
R_TEST_IMAGE="${R_ENGINE_IMAGE:-ghcr.io/weilabcpu/sccloud-r-engine:latest}"
if command -v Rscript >/dev/null 2>&1 && Rscript -e "quit(status = ifelse(all(vapply(c('SCENIC', 'AUCell', 'Matrix', 'jsonlite'), requireNamespace, logical(1), quietly = TRUE)), 0L, 1L))" >/dev/null 2>&1; then
  Rscript tests/test_scenic_outputs.R
elif command -v docker >/dev/null 2>&1 && docker image inspect "$R_TEST_IMAGE" >/dev/null 2>&1; then
  docker run --rm -v "$REPO_ROOT:/work:ro" -w /work "$R_TEST_IMAGE" Rscript tests/test_scenic_outputs.R
else
  echo "[SKIP] Not run: local Rscript/SCENIC not present on host; run inside ghcr.io/weilabcpu/sccloud-r-engine:latest."
fi

echo "=== run-checks.sh completed ==="
