# scCloud 自动化设施清册（Automation Inventory）

本清册按 5 层整理 scCloud 仓库当前的自动化设施。**每次体检仍须直读最新源码核实**，因为文件和工作流会随 PR 持续演进。

---

## Layer 1：AI PR 审查体系（`--scope review`）

- **核心文件**：
  - `.github/workflows/pr-review.yml` — `pull_request_target` + `workflow_dispatch` 触发，检出 trusted base，运行审查脚本。
  - `.github/prompts/pr-review.md` — PR 审查系统提示词与 JSON 输出 schema。
  - `scripts/pr_review_agent.py` — 拉取 PR diff、执行受限只读工具调用（`read_file` / `read_pr_file` / `search_code`）、发布 inline review comments（及旧 bot 线程管理）。
  - `tests/test_pr_review_agent.py` — 审查机器人单元测试。
- **已知接缝与重点观察项**：
  - `pull_request_target` 安全边界（绝不能检出 PR head 执行代码）。
  - 跨脚本共享底层：`scripts/pr_review_agent.py` 直接复用 `scripts/nightly_lessons_agent.py` 的只读工具执行器与 LLM 调用层，单查 `review` 层时须一并核验被导入的共享函数（如命令行参数拼接、超时重试、与 `record.mjs` 之间的重复客户端）。
  - 提示词信噪比与收敛性：是否容易陷入多轮微观边界/理论竞态拉扯（例如针对极小概率竞态反复发 `Major` 意见导致 PR 返工 4–5 轮）。
  - 脚本复杂度与测试体量：对比“真正拦下的生产事故”与“维护/调试机器人本身花掉的成本”。

---

## Layer 2：UI 预览录制与发布（`--scope preview`）

- **核心文件**：
  - `.github/workflows/ui-preview.yml` — 三段式 `detect`（受控触发）→ `record`（沙箱启动 7 容器 PR 栈 + Playwright 录屏）→ `publish`（受控推送媒体并更新 PR 正文）。
  - `.github/ui-preview/publish.mjs`、`record.mjs`、`seed.mjs`、`run.sh` — 路径过滤、真实数据预热、AI 规划交互录制、分支发布与清理。
  - `tests/test_ui_preview.py`、`tests/test_ui_preview_run_behavior.py` — 预览流水线单测与行为测试。
- **已知接缝与重点观察项**：
  - 体量巨大（脚本 + 单测常超数千行）且改动频繁，是典型的“高复杂度/高维护成本”重点审查对象。
  - 触发范围是否过宽（例如无关改动或内部脚本改动触发 20–35 分钟全栈录屏）、Deployment 环境噪音、`continue-on-error` 后是否静默丢故障。
  - `record` 沙箱与 `publish` 权限隔离属于核心安全底线，不可削弱。

---

## Layer 3：每晚教训自演化（`--scope nightly`）

- **核心文件**：
  - `.github/workflows/nightly-lessons-review.yml` — 每日定时（UTC 15:30 / 北京时间 23:30）+ 手动触发，分 Stage 1 增量检测与 Stage 2 复盘演化。
  - `scripts/check_lessons_delta.py` — 根据 `LESSONS.md` 首行 `reviewed-through` 游标判断主干是否有实质提交。
  - `scripts/nightly_lessons_agent.py` — 复盘主干提交、更新 `LESSONS.md` 并在 `Seen 3×` 时晋升至 `docs/code-standards.md` 与 lint。
  - `LESSONS.md`、`tests/test_nightly_lessons.py`。
- **已知接缝与重点观察项**：
  - 写回方式是直接 push `main` 还是走 Rolling PR（直推 `main` 是否存在绕过人工审阅或污染主干风险）。
  - Stage 2 环境开销：仅修改文档/教训时是否无条件全量安装 `backend[dev]` 和 `frontend npm ci`。
  - LLM 渠道/模型故障时的可观测性与静默跳过风险。

---

## Layer 4：静态契约、受控路径与多端 CI（`--scope governance`）

- **核心文件**：
  - `.github/workflows/ci.yml` — `governance`（受控路径门禁）与 `static-contracts`（ShellCheck + 全量 `tests/test_*.py`）拆分并行。
  - `.github/workflows/backend-tests.yml` — 后端 `pytest`。
  - `.github/workflows/frontend-ci.yml` — 前端 `next typegen`、`tsc --noEmit`、`npm run build`。
  - `.github/workflows/r-engine-ci.yml` — `r-engine` 镜像构建、R 契约测试、Plumber `/health` 与 Redis worker 冒烟。
  - `tests/lib/protected_paths_gate.py`、`tests/test_protected_paths_gate.py`、`tests/test_static_contracts.py`、`tests/test_promoted_lints.py`、`scripts/run-checks.sh`。
  - 治理文档：`AGENTS.md`、`docs/code-standards.md`、`docs/contributors.md`、`docs/subsystems/README.md`。
- **已知接缝与重点观察项**：
  - 门禁职责是否清晰：各 workflow 是否有最小权限 `permissions:`、合理 `timeout-minutes:`、`workflow_dispatch:` 手动补跑能力。
  - 静态契约是否有死规则、误报率过高、或反过来漏掉关键入口脚本（如 `scripts/*.sh` 未纳入 `dash -n` / `shellcheck`）。
  - `ci.yml` 与 `deploy-scripts-test.yml` 是否对同一批脚本做无增量收益的重复检查。

---

## Layer 5：镜像发布、发版与部署冒烟（`--scope deploy`）

- **核心文件**：
  - `.github/workflows/docker-publish.yml` — 按组件路径构建并推送 GHCR（可选阿里云 ACR）镜像。
  - `.github/workflows/release-please.yml` — 基于 conventional commits 自动维护 Release PR 与打 tag。
  - `.github/workflows/deploy-scripts-test.yml` — 部署脚本 `dash`/`bash` 单测、Compose 渲染矩阵与 7 容器隔离冒烟。
  - `start.sh`、`scripts/setup-wizard.sh`、`scripts/sccloud-ops.sh`、`scripts/smoke-test-stack.sh`、`scripts/publish-r-engine-version.sh`、`scripts/r_mem_monitor.py`、`scripts/query_mem.sh`、`backend/scripts/docker-entrypoint.sh`、`tests/test_start_sh.sh`、`tests/test_api.sh`。
  - 跨层接缝配置文件：`docker-compose.yml`、`docker-compose.rootless.yml`、`docker-compose.server.yml`、`backend/Dockerfile`、`r-engine/Dockerfile`。
- **已知接缝与重点观察项**：
  - `release-please.yml` 与 `docker-publish.yml` 之间的发版联动（token 权限、注释与实际实现是否一致）。
  - **编排 ↔ 镜像 ↔ 冒烟跨层接缝**：检查 `docker-compose*.yml` 的 bind-mount 是否遮蔽镜像内置目录（如 `/app/data/ref`）、容器健康检查与冒烟脚本是否只验 HTTP 200 而放过降级/依赖断开状态、以及 `backend/scripts/docker-entrypoint.sh` 等容器入口脚本是否纳入 ShellCheck 与受控路径门禁。
  - 运维辅助脚本（如 `publish-r-engine-version.sh`、`query_mem.sh`、`r_mem_monitor.py`、`tests/test_api.sh`）是否有人在用、是否有语法/契约检查覆盖，还是已成无人维护的孤儿脚本。
  - 7 容器冒烟脚本与 `ui-preview/run.sh` 是否存在大量重复编排逻辑或脆弱超时。
