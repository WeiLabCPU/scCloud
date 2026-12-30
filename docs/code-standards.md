# scCloud 代码标准与 PR 验收规范

本规范适用于所有涉及后端（FastAPI/Python）、前端（Next.js/TypeScript）、R 计算引擎（Seurat/SCENIC/Plumber）、部署脚本与 CI 配置的研发与评审工作。

---

## 1. 改动范围与全链路原则

| 原则 | 具体要求 |
|---|---|
| **单一目标原则** | 每个 PR 只聚焦一个明确问题或功能模块；禁止顺手夹带无关重构或把本地临时产物（`.db`、logs、测试缓存）带入提交。 |
| **入口到持久化全链路闭环** | 涉及业务参数或展示字段变更时，必须打通「前端 UI 输入/状态恢复 → FastAPI 参数校验 → `r_bridge` / Redis → R 引擎落盘 → 产物归档回传」全链路。 |
| **全仓兄弟节点同步修齐** | 发现一处同构缺陷（如 `docker-compose.yml` 与 `docker-compose.server.yml`、或多处 `.env` 迁移逻辑），须全仓 `grep` 同类兄弟节点一并修复。 |
| **重算基于旧假设的下游脚本** | 变更镜像仓库名、容器挂载路径或 API 字段时，须同步排查并更新 `scripts/`、`tests/` 与运维脚本。 |
| **禁止吞错伪装成功** | 禁止空 `except: pass` 或无校验返回 `status=success`；R Worker、上传分片与后台清理失败必须保留明确错误上下文并正确置状态。 |
| **宿主/第三方以实测为准** | 容器网络、Docker/Podman 行为、Posit/Bioconductor 镜像源与 GitHub Actions 权限以官方文档和隔离实测为准，不凭记忆假设。 |
| **四级防呆硬化阶梯** | 修复重复出现的问题时，**按从 Level 1 到 Level 4 的优先顺序选用最高可用层级**：<br>1. **Level 1 架构消除**：收口单一数据源（如 `lib/api.ts`、`storage_paths.py`），移除会导致未来 Agent 误抄的双份逻辑或死代码；<br>2. **Level 2 自解释静态门禁**：在 [tests/test_static_contracts.py](../tests/test_static_contracts.py) / [tests/test_promoted_lints.py](../tests/test_promoted_lints.py) 编写秒级静态守卫，**报错文案直接点名应改用的文件、函数或规范条款**；<br>3. **Level 3 行为单测**：编写针对可观测输入输出的行为单测；<br>4. **Level 4 文字规则兜底**：仅用于无法结构化判定的主观要求；当更高层级已杜绝某错误时及时精简冗余文字。 |

---

## 2. 测试规范

| 规范条目 | 具体要求 |
|---|---|
| **`Break it on purpose` 反证有效** | 任何修复缺陷或新增门禁的测试，合入前必须临时撤回核心修复（或构造最小违规样本），亲眼确认新测试**真实变红报错**后恢复，杜绝“永远绿灯”空壳断言。 |
| **零真实外网请求** | 单元测试（含 Python `tests/`、`backend/tests/`、`tests/test_start_sh.sh`、`tests/test_scenic_outputs.R`）严禁发出真实外网 HTTP 请求，统一使用 `tempfile`、`fakeredis`、SQLite 内存库及 Mock PATH 桩。 |
| **静态守卫须读取真实源码** | 静态契约测试必须直接扫描仓库真实源文件（如 `frontend/src/`、`backend/app/`、`.github/workflows/`），禁止仅测手写 mock 字符串自娱。 |
| **行为测试须执行被测路径** | 对 Shell 分支、镜像构建/回退、隔离数据播种及跨阶段数据流等有条件分支的改动，除静态合同外须通过 mock 外部命令或隔离运行真实执行被测脚本，验证触发条件、关键副作用与回退结果；源码字符串包含断言不算行为覆盖。 |
| **提交前跑全量测试** | 提交前在仓库根目录运行 `sh ./scripts/run-checks.sh`；修改了 `backend/`、`frontend/` 或 `r-engine/` 时，必须在对应运行时中完整执行各自套件，不可只挑单个测试文件跑过即算完成。 |
| **`main` 变红立即修或建单** | 主干 CI 出现红色失败时优先排查修复或开单跟进，不带病继续堆叠新功能 PR。 |
| **UI 交互变更验收** | 涉及前端交互与可视化布局变更时，按 [`.claude/skills/frontend-ui-test/SKILL.md`](../.claude/skills/frontend-ui-test/SKILL.md) 执行真实页面点击核验；若环境不允许，须在 PR `Not run` 中说明具体未验证路径，并为状态序列化、返回导航、错误与重复提交等风险补充自动化行为覆盖。路由或服务端测试不等价于 UI 交互验证。 |
| **升级状态机与回滚证据** | 部署升级需将任务检查、数据库备份、入口隔离、重建、就绪确认及失败恢复视为完整状态机；对每个失败阶段验证安全后置条件和入口恢复。命令 Mock 仅证明脚本决策，不证明 MariaDB 权限、备份内容或可恢复性；这些声明须用隔离 MariaDB 实际导出并验证恢复。 |

---

## 3. 合入验收标准

合并任何 PR 到 `main` 前，PR 描述或评审结论须齐备以下证据：
1. **反证记录**：说明新增/改动测试如何通过 `Break it on purpose` 验证有效（给出具体失败断言或错误信息）。
2. **本地验证与分支卫生**：贴出 `sh ./scripts/run-checks.sh`（及对应子系统测试）实际输出，并用 `git diff --stat origin/main...HEAD` 核查无越界改动或脏文件（如 `backend/test.db`）。
3. **CI 全绿门禁**：PR 上 `Governance & Static Contracts`、`Deploy Scripts Tests`、`backend tests`、`frontend ci` 等已触发检查全部 `success`，受控路径无未授权阻断。
4. **显式列出 `Not run` 边界**：因当前环境缺少组件或条件未本地运行的检查项（如未在本机启动浏览器 E2E 或未安装本地 `node_modules`），必须明确写入 `Not run` 列表，严禁隐瞒或虚构结果。
5. **防竞态合入锁定**：合入 `main` 时必须锁定最近一次完整审阅并通过 CI 的提交 SHA（如 GitHub CLI 使用 `gh pr merge --match-head-commit <reviewed_sha>` 或等价 `expectedHeadSha` 参数），防止评审期间新 push 的未审提交溜入主干。

---

## 4. PR 审核规范（SOP）

1. **隔离试合并实跑（`Run it`）**：在独立工作树或隔离克隆执行 `git merge-tree`（或检出合并结果）与 `sh ./scripts/run-checks.sh` 及对应语言测试套件，严禁影响运行中生产目录。
2. **反证核查（`Break it on purpose`）**：对本 PR 新增的边界修复或契约守卫，确认无该改动时测试能明确捕获回归，防止覆盖假绿单测。
3. **核查平台真实语义**：确认 Shell 写法在 `dash`/`sh`（POSIX）和 `bash` 下均无语法或行为偏差；确认 Docker Compose 配置在 Rootless Docker 与 Podman 下均可渲染通过。
4. **穿透全链路与 Grep 盲区**：按 [docs/subsystems/README.md](subsystems/README.md) 第 2 节清单逐项核查跨端契约、存量历史目录兼容、宿主机 bind-mount 与未改动兄弟视图。
5. **仅保留有实证支撑的缺陷（Run-Proven Only）**：阻塞级（Blocker/Major）意见必须附带精确 `file:line`、可复现现象及可执行最小修复建议；拒绝基于猜测的噪音评审。
6. **核对文档与源码链接一致性**：确认 PR 修改的核心路径、镜像名或规则均已同步更新至对应文档且无死链。

---

## 5. 数据、后端与 R 引擎专项约束

1. **用户目录权限与老新共存**：项目路径构造与归属校验必须全部通过 [`backend/app/utils/storage_paths.py`](../backend/app/utils/storage_paths.py)，兼顾新规则 `users/{username}_u{id}`、游客升级前历史目录与旧版 `{id}` 目录。
2. **`128MB /tmp` tmpfs 红线**：后端运行容器 `/tmp` 容量受限于 `128MB tmpfs`。严禁在 `backend/app/` 中调用无显式 `dir=` 的 `tempfile.*`（或硬编码 `dir="/tmp"`），大临时文件统一写入 `get_settings().tmp_root` 下的专用子目录（`export_tmp_dir`、`upload_chunk_dir`、`inspect_tmp_dir`）。
3. **长任务收尾防覆盖与连接失效**：重任务在 `scc:heavyqueue` 等待分钟级后 原 FastAPI 请求持有的 DB 连接可能已超时断开；收尾须使用短寿命新 Session 并传 `_finalize_task(..., skip_if_cancelled=True)`，避免把用户主动停止的 `cancelled` 覆盖回 `completed`/`failed`。
4. **R 稀疏矩阵与子进程回收**：对 `dgCMatrix` 做对数变换时仅作用于 `@x` 非零元素（如 `scenic_logcounts`），避免转稠密触发 OOM 或 S4 派发失败；Worker 保持 `init: true` 与 `reap.so` 僵尸回收，避免在生产环境中绕过该保护。
5. **新增 R 包与外部大数据库分析测试规范**：新增生信 R 包必须声明在 [`r-engine/extra_packages.R`](../r-engine/extra_packages.R) 中（由 `r-engine-ci.yml` 增量打包校验，禁止仅靠宿主机私有挂载目录兜底）；新增依赖 GB 级外部数据库的分析模块时，必须将大数据库目录加入 [`r-engine/.dockerignore`](../r-engine/.dockerignore) 防止误入镜像，并在 `tests/r/test_<module>.R` 中使用现场生成的迷你模拟数据库覆盖“缺库报错、非目标文件忽略、有库正常输出”三类边界（禁止联网下载真实大库）。
6. **Pipeline 单步骤重跑与取消并发语义**：重跑上游步骤后必须重新执行可能失效的下游步骤；同一步任务若属于另一 Pipeline，返回冲突且不得篡改当前 Pipeline 状态。收尾不得覆盖已接受的取消状态。测试应覆盖取消与最终状态写入的交错时序；若保证依赖数据库行锁，需在支持行锁的隔离数据库/集成环境验证，SQLite 测试不具备行锁证明力。前端取消重跑任务时必须终止进度轮询并清除本地任务跟踪。

---

## 6. 前端专项约束

1. **双层鉴权存储唯一收口**：游客凭证必须仅存于 `sessionStorage`、正式用户存于 `localStorage`，并通过 [`frontend/src/app/lib/api.ts`](../frontend/src/app/lib/api.ts) 暴露的 `getAuthItem`、`saveAuthData`、`apiFetch` 等函数读写；禁止在其他前端组件中直接调用 `localStorage`/`sessionStorage` 读写 `access_token`、`refresh_token`、`is_guest`、`role`、`username`。
2. **禁止新增裸 `/api/` 请求**：业务组件的接口调用应统一走 `api.ts`（含 401 单飞 refresh 与游客自动续期）；历史遗留的登录/图片流式下载白名单文件除外，禁止在其他组件新增裸 `fetch("/api/...")`。
3. **离线字体与高帧率渲染**：所有字体必须由本地 `@fontsource/*` 导入，禁止引入 Google Fonts 等外网 CSS；大规模散点图保持 [`DeckScatterPlot.tsx`](../frontend/src/app/components/charts/DeckScatterPlot.tsx) WebGL 渲染路径，避免回退阻塞型 DOM 绘制。

---

## 7. 提交记录与发版规范

- **Conventional Commits**：标题须使用 `feat(scope): ...`、`fix(scope): ...`、`chore(scope): ...`、`docs(scope): ...`、`ci(scope): ...`，清晰说明受影响模块与可观测行为变化；正文建议注明实跑验证命令与 `Break it on purpose` 反证测试名称。
- **发版纪律**：严禁手动修改 [`version.txt`](../version.txt)、[`.release-please-manifest.json`](../.release-please-manifest.json) 或 [`CHANGELOG.md`](../CHANGELOG.md) 与 Release Please 抢跑；正式发版统一通过审阅合并长期 Release PR 完成。

---

## 8. 规则与机器守卫映射表

| 核心规则 | 硬化层级 | 强制执行载体 / 检查项 |
|---|---|---|
| 受控架构/CI/部署/鉴权文件未经 Maintainer 授权禁改 | Level 2 静态门禁 | [`tests/lib/protected_paths_gate.py`](../tests/lib/protected_paths_gate.py) + `.github/workflows/ci.yml`（需 `maintainer-approved` 标签） |
| 治理文档四路导航完整性、行限与全仓相对路径零死链 | Level 2 静态门禁 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_governance_routing_and_links`) |
| `LESSONS.md` `reviewed-through` 游标与 `Seen 3×` 按 Level 2/3/4 自动晋升分流不变量 | Level 2 静态门禁 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_lessons_structure_and_promotion_invariant`) + [`tests/test_promoted_lints.py`](../tests/test_promoted_lints.py) |
| GitHub Actions 每晚增量检测、路径写白名单边界与游标推进契约 | Level 2/3 静态 + 行为单测 | [`scripts/check_lessons_delta.py`](../scripts/check_lessons_delta.py)、[`scripts/nightly_lessons_agent.py`](../scripts/nightly_lessons_agent.py) + [`tests/test_nightly_lessons.py`](../tests/test_nightly_lessons.py) |
| GitHub Actions `pull_request_target` 通用 AI PR 评审（仅检出 `base.sha`、环境变量注参、只读工具与反注入隔离） | Level 2/3 静态 + 行为单测 | [`.github/workflows/pr-review.yml`](../.github/workflows/pr-review.yml)、[`scripts/pr_review_agent.py`](../scripts/pr_review_agent.py) + [`tests/test_pr_review_agent.py`](../tests/test_pr_review_agent.py) |
| GitHub Actions 三阶段隔离 PR 界面实跑与录屏预览（`detect`/`publish` 仅跑主干、`record` 零写权限、真实单细胞流水线预热与防泄密熔断） | Level 2/3 静态 + 行为单测 | [`.github/workflows/ui-preview.yml`](../.github/workflows/ui-preview.yml)、[`.github/ui-preview/README.md`](../.github/ui-preview/README.md) + [`tests/test_ui_preview.py`](../tests/test_ui_preview.py) |
| `pull_request_target` Workflow 严禁检出 PR 头分支或合并引用 | Level 2 静态门禁 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_workflow_pull_request_target_safety`) |
| 前端组件禁越层直读鉴权键或新增裸 `fetch("/api/...")` | Level 2 静态门禁 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_frontend_auth_storage_and_api_layering`) |
| 后端禁止使用默认 `/tmp`（防撑爆 `128MB tmpfs`） | Level 2 静态 + Level 3 单测 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_backend_tmp_storage_ast_guard`) + [`backend/tests/test_tmp_storage.py`](../backend/tests/test_tmp_storage.py) |
| 一键部署 `start.sh` / `sccloud-ops.sh` POSIX 兼容与 Podman / 7 容器端到端冒烟验证 | Level 3 行为单测 + 冒烟 | [`tests/test_start_sh.sh`](../tests/test_start_sh.sh) (`U1`–`U28`, `.github/workflows/deploy-scripts-test.yml`) + [`scripts/smoke-test-stack.sh`](../scripts/smoke-test-stack.sh) |
| 后端目录归属、并发准入、任务取消与格式转换导入隔离 | Level 3 行为单测 | [`backend/tests/test_storage_paths.py`](../backend/tests/test_storage_paths.py)、`test_admission.py`、`test_finalize_cancel.py`、`test_convert_import.py` |
| SCENIC 稀疏矩阵 `dgCMatrix` 保持、参数校验与输出归档契约 | Level 3 行为单测 | [`tests/test_scenic_outputs.R`](../tests/test_scenic_outputs.R) + `tests/r/test_*.R`（由 [`.github/workflows/r-engine-ci.yml`](../.github/workflows/r-engine-ci.yml) 自动执行） |
| R 引擎固定 digest 底座分层构建、增量包校验与容器启动探活（`/health` + `BRPOP`） | Level 2 静态 + Level 3 容器冒烟 | [`tests/test_static_contracts.py`](../tests/test_static_contracts.py) (`test_r_engine_layered_build_contract`) + [`.github/workflows/r-engine-ci.yml`](../.github/workflows/r-engine-ci.yml) |
| 行为修复和条件脚本分支必须由真实执行路径验证触发条件、关键副作用及回退边界，不能以源码字符串断言代替 | Level 3 行为单测 | [`tests/test_ui_preview_run_behavior.py`](../tests/test_ui_preview_run_behavior.py)；PR 验收还须记录 `Break it on purpose` 结果 |
| 跨端数据集/计算资源改动必须核验配置路径、真实资产、失败/并发边界与 UI 数据流，不得以占位资产或后端路由测试替代端到端验证 | Level 4 文字规范 | PR 审查判断；涉及可观测边界时补充行为测试，并记录 UI `Not run` 与 `Break it on purpose` 结果 |
| Pipeline 单步骤重跑必须续跑失效下游、隔离跨 Pipeline 冲突，并在并发取消下保持终态；覆盖重跑生命周期与 UI 取消跟踪 | Level 3 行为单测 | [`backend/tests/test_pipeline_rerun.py`](../backend/tests/test_pipeline_rerun.py) + [`backend/tests/test_rerun_queue_sessions.py`](../backend/tests/test_rerun_queue_sessions.py)（真实队列等待、状态收尾及可选支持 REPEATABLE READ 的隔离 MariaDB 验证）+ ProgressTracker 取消终态行为验证；PR 验收记录 `Not run` 与反证结果 |
| 部署升级状态转换、失败补偿和恢复证据须覆盖关键行为；数据库备份声明另需真实隔离数据库验证 | Level 3 行为 + 隔离集成验证 | [`tests/test_start_sh.sh`](../tests/test_start_sh.sh) 升级失败路径行为用例 + 隔离 MariaDB routines 导出与恢复验证；命令 Mock 不得作为数据库恢复证据 |
| 跨端 JSON/UI 语义完备性、Grep 盲区穿透与 `Break it on purpose` 自觉 | Level 4 文字规范 | PR 审查判断（二次违背时强制升级进 Level 2/3 测试套件） |
| 跨端文件/数据准入与 UI 当前输入状态的真实端到端闭环，涵盖兄弟部署配置、当前所选文件、失败/并发边界与过期响应 | Level 4 文字规范 | PR 审查判断；真实上传到消费端无法运行时明确列入 `Not run`；可观测状态边界用行为单测验证，不以模拟 API 声称真实部署链路已验证 |
