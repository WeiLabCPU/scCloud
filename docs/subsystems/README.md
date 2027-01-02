# scCloud 子系统设计与审查参考（Subsystems）

改动任何模块前，先定位对应子系统与**真实源码真值**；提交或审查 PR 时遵循文末「同 PR 文档同步规范」与「四步语义审查法」。

---

## 1. 六大子系统边界与真值源码

### 子系统 A：前端工作台、API 客户端与可视化渲染
- **职责**：Next.js 16 交互工作台、游客/正式用户登录升级、分步与一键流水线参数配置、WebSocket/轮询进度追踪，以及 WebGL (`deck.gl`) / Plotly 高性能单细胞散点、富集气泡与 SCENIC 调控图展示。
- **真值源码**：
  - 请求封装与双层 Token 存储（唯一收口）：[`frontend/src/app/lib/api.ts`](../../frontend/src/app/lib/api.ts)
  - 流水线与内置数据集 API：[`frontend/src/app/lib/pipeline-api.ts`](../../frontend/src/app/lib/pipeline-api.ts)、[`frontend/src/app/lib/datasets-api.ts`](../../frontend/src/app/lib/datasets-api.ts)
  - 同源路由代理配置：[`frontend/next.config.ts`](../../frontend/next.config.ts)
  - 主分析与结果视图：[`frontend/src/app/dashboard/analysis/page.tsx`](../../frontend/src/app/dashboard/analysis/page.tsx)、[`frontend/src/app/components/ResultViewer.tsx`](../../frontend/src/app/components/ResultViewer.tsx)、[`frontend/src/app/components/AnnotateResult.tsx`](../../frontend/src/app/components/AnnotateResult.tsx)、[`frontend/src/app/components/charts/DeckScatterPlot.tsx`](../../frontend/src/app/components/charts/DeckScatterPlot.tsx)
  - 上传表单的提交状态由 [`upload-submission.ts`](../../frontend/src/app/lib/upload-submission.ts) 管理：换文件或项目时清除旧错误并使旧请求失效。纯状态测试与样本分组测试通过 `npm run test:upload` 纳入前端 CI，浏览器回归保留为手工验证。
- **关键约束**：禁止绕开 `api.ts` 在组件层直接读写 `access_token` 等鉴权键；禁止依赖外网字体 CDN，须使用本地 `@fontsource/*`。

### 子系统 B：后端鉴权、配置与多租户磁盘隔离
- **职责**：FastAPI 入口生命周期（单次强失败 Alembic 迁移、首启管理员初始化、卡死任务清理）、JWT 鉴权、管理员配额治理、用户目录规范化与过期数据回收。
- **真值源码**：
  - 入口与配置：[`backend/app/main.py`](../../backend/app/main.py)、[`backend/app/config.py`](../../backend/app/config.py)、[`backend/alembic/env.py`](../../backend/alembic/env.py)
  - 鉴权与管理路由：[`backend/app/auth/deps.py`](../../backend/app/auth/deps.py)、[`backend/app/auth/router.py`](../../backend/app/auth/router.py)、[`backend/app/admin/router.py`](../../backend/app/admin/router.py)、[`backend/app/projects/router.py`](../../backend/app/projects/router.py)
  - 路径与清理（唯一收口）：[`backend/app/utils/storage_paths.py`](../../backend/app/utils/storage_paths.py)、[`backend/app/utils/data_cleanup.py`](../../backend/app/utils/data_cleanup.py)
- **关键约束**：目录归属校验须兼顾新目录 `users/{username}_u{id}`、游客升级前历史目录与旧版 `{id}` 目录；大文件禁止写 `/tmp`（仅 `128MB tmpfs`）；数据库迁移仅在 `main.py` 单次执行且失败即中止启动，不得用 `|| true` 或吞异常掩盖，且 `alembic/env.py` 须保留宿主日志器。

### 子系统 C：分片上传、格式转换与内置数据集分发
- **职责**：大体积单细胞数据分片上传、H5AD/10x 等格式转换与 Seurat `.rds` 校验，以及内置公开示例数据集目录检索与向用户项目导入。
- **真值源码**：
  - 上传、转换与数据集路由：[`backend/app/upload/router.py`](../../backend/app/upload/router.py)、[`backend/app/convert/router.py`](../../backend/app/convert/router.py)、[`backend/app/datasets/router.py`](../../backend/app/datasets/router.py)
  - 数据集目录与内置资产：[`backend/app/datasets/catalog.json`](../../backend/app/datasets/catalog.json)、[`r-engine/data/datasets`](../../r-engine/data/datasets)
  - 文件确认与解析由 [上传弹窗](../../frontend/src/app/components/FileUploadModal.tsx)、[R 读取器](../../r-engine/plumber.R) 和 [AnnData 读取脚本](../../r-engine/R/read_anndata.py) 共同处理。H5AD、RDS 保留原文件，10X H5、H5Seurat、RData 和 Loom 转为 RDS。上传时显示原文件大小，从项目重新选择时显示磁盘文件大小。解析成功后才能确认，解析失败可按路径重试。
  - [R 引擎镜像](../../r-engine/Dockerfile) 和 Worker 共用 [Python 依赖](../../r-engine/requirements-upload.txt)，并检查 hdf5r 和 SeuratDisk 能否加载。修改依赖需重建两个服务，使用 [六格式回归测试](../../tests/r/test_upload_formats.R) 验证矩阵方向及数据。
  - 多文件中仅含一个样本的文件按文件名区分，同名时追加序号，文件内已有多个样本时保留原始分组。[前端样本计划](../../frontend/src/app/lib/upload-info.ts) 的名称随 QC 参数 `single_sample_names` 传给 R，添加或移除文件时同步迁移用户分组，保证显示和计算一致。
  - [增量包脚本](../../r-engine/extra_packages.R) 在独立 R 进程中探测及验证依赖，安装进程不保留被替换包的加载缓存。对应行为测试见 [包加载测试](../../tests/r/test_package_loading.R) 与 [多文件质控测试](../../tests/r/test_qc_samples.R)。
- **关键约束**：分片暂存与 inspect 合并目录必须落在 `settings.upload_chunk_dir` / `settings.inspect_tmp_dir`；内置小型 `.rds` 须确保 Dockerfile 纳入镜像并保留只读挂载分发路径。

### 子系统 D：任务编排、内存准入与 R 双通道桥接
- **职责**：单步/Pipeline 异步编排、基于动态预算的内存准入预约与超时释放、Redis Pub/Sub → DB 进度同步，以及快速查询与重任务双通道分发。
- **真值源码**：
  - 编排与 WS：[`backend/app/tasks/router.py`](../../backend/app/tasks/router.py)、[`backend/app/pipeline/executor.py`](../../backend/app/pipeline/executor.py)、[`backend/app/ws/router.py`](../../backend/app/ws/router.py)
  - R 桥接、准入与进度同步：[`backend/app/utils/r_bridge.py`](../../backend/app/utils/r_bridge.py)、[`backend/app/utils/admission.py`](../../backend/app/utils/admission.py)、[`backend/app/utils/progress_syncer.py`](../../backend/app/utils/progress_syncer.py)
- 重任务等待资源或队列结果前须释放数据库事务，并缓存任务 ID，避免旧快照遮蔽独立 Session 写入的终态；重跑收尾保留已接受的取消，流程同步仅执行一次，防止同步异常后重复派发已启动的下游任务；同步失败且没有活动任务时将流程置为失败，保留已运行的下游和已接受的取消状态。真实队列路径回归及可选隔离 MariaDB 验证见 [`test_rerun_queue_sessions.py`](../../backend/tests/test_rerun_queue_sessions.py)。
- 全流程预检和 QC 入队按本次选择的输入文件估算，忽略历史结果及未选择的上传文件。解析计数按文件大小和修改时间校验版本，换文件即重新判定；未更换输入的后续步骤继续使用已完成 QC 的统计。
- **关键约束**：秒级只读重绘必须归入 `QUICK_STEPS`（走 `r_engine_quick_url`）；重任务队列长等待后更新 DB 须新建短寿命 Session（`_finalize_task(..., skip_if_cancelled=True)`），防止覆盖用户主动 `cancelled` 状态。

### 子系统 E：R 单细胞计算引擎与可中止 Worker
- **职责**：Plumber HTTP API（含 `r-engine` 主实例与独立 `r-engine-quick`）、Redis `scc:heavyqueue` 消费、独立 `run_job.R` 子进程隔离与僵尸进程回收（`reap.so`）、SCENIC 转录调控推断。
- **真值源码**：
  - API 与队列执行器：[`r-engine/plumber.R`](../../r-engine/plumber.R)、[`r-engine/worker.R`](../../r-engine/worker.R)、[`r-engine/run_job.R`](../../r-engine/run_job.R)、[`r-engine/reap.c`](../../r-engine/reap.c)
  - 核心算法模块：[`r-engine/R/scenic.R`](../../r-engine/R/scenic.R)、[`r-engine/R/data_summary.R`](../../r-engine/R/data_summary.R)、[`r-engine/R/data_plot.R`](../../r-engine/R/data_plot.R)、[`r-engine/R/utils.R`](../../r-engine/R/utils.R)
  - Monocle 2 在拟时序入口通过 `ensure_monocle_vgam_compat()` 兼容 VGAM 的多模型家族标识，拟合与预测中的家族判断归约为单个布尔值；真实模型和热图回归见 [`tests/r/test_monocle.R`](../../tests/r/test_monocle.R)。
  - 镜像构建定义：[`r-engine/Dockerfile`](../../r-engine/Dockerfile)（digest 底座分层构建）、[`r-engine/extra_packages.R`](../../r-engine/extra_packages.R)（增量 R 包声明与校验）、[`r-engine/Dockerfile.base`](../../r-engine/Dockerfile.base)（全量底座重建）、[`r-engine/install_packages.R`](../../r-engine/install_packages.R)
- **关键约束**：`docker-compose.yml` 默认将 `plumber.R` 与 `R/` bind-mount 至运行中容器，而新 R 包依赖只存在于镜像中；新增 R 包须写入 `r-engine/extra_packages.R`，由 `r-engine-ci.yml` 在 PR 阶段构建实测并由 `docker-publish.yml` 在合入 `main` 后自动发布 `ghcr.io/weilabcpu/sccloud-r-engine`。

### 子系统 F：一键部署、容器编排与 CI/CD 流水线
- **职责**：Rootless Docker / Podman 兼容引导、交互/非交互代理诊断同步、旧部署目录无损迁移、GHCR 镜像构建发布与工程防呆门禁。
- **真值源码**：
  - 启动与运维脚本：[`start.sh`](../../start.sh)、[`scripts/setup-wizard.sh`](../../scripts/setup-wizard.sh)、[`scripts/sccloud-ops.sh`](../../scripts/sccloud-ops.sh)、[`scripts/publish-r-engine-version.sh`](../../scripts/publish-r-engine-version.sh)、[`scripts/smoke-test-stack.sh`](../../scripts/smoke-test-stack.sh)、[`scripts/run-checks.sh`](../../scripts/run-checks.sh)
  - 容器与反代配置：[`docker-compose.yml`](../../docker-compose.yml)、[`docker-compose.rootless.yml`](../../docker-compose.rootless.yml)、[`docker-compose.server.yml`](../../docker-compose.server.yml)、[`nginx/nginx.main.conf`](../../nginx/nginx.main.conf)、[`nginx/nginx.bridge.conf`](../../nginx/nginx.bridge.conf)
  - 关键运维约束：Nginx 通过 `nginx/nginx.main.conf` 固定少量 `worker_processes`（4）并配合 `stop_grace_period: 5s`，防止高核主机触碰 `pids_limit: 128` 及升级停机超时；`docker-publish.yml` 对 `r-engine` 启用 GHCR `:buildcache` 并将 `COPY data/` 置于 `COPY R/` 之前；`start.sh --upgrade` 并行拉取镜像并清理临时镜像站 tag、按 `SCCLOUD_DB_BACKUP_KEEP`（默认 14）轮转热备 SQL，遇活跃任务安全跳过时返回退出码 `75`（故障返回 `1`）。
  - CI 与治理守卫：[`tests/lib/protected_paths_gate.py`](../../tests/lib/protected_paths_gate.py)、[`tests/test_static_contracts.py`](../../tests/test_static_contracts.py)、[`tests/test_promoted_lints.py`](../../tests/test_promoted_lints.py)、[`scripts/nightly_lessons_agent.py`](../../scripts/nightly_lessons_agent.py)、[`scripts/pr_review_agent.py`](../../scripts/pr_review_agent.py)、[`.github/workflows/r-engine-ci.yml`](../../.github/workflows/r-engine-ci.yml)、[`.github/workflows/docker-publish.yml`](../../.github/workflows/docker-publish.yml)、[`.github/workflows/pr-review.yml`](../../.github/workflows/pr-review.yml)、[`.github/workflows/ui-preview.yml`](../../.github/workflows/ui-preview.yml)、[`.github/ui-preview/README.md`](../../.github/ui-preview/README.md)、[`tests/test_ui_preview.py`](../../tests/test_ui_preview.py)、[`.agents/skills/automation-audit/SKILL.md`](../../.agents/skills/automation-audit/SKILL.md)、[`docs/MAINTAINERS.md`](../MAINTAINERS.md)

---

## 2. 跨子系统 Grep 盲区清单

修改任意一处前，务必主动核查以下 `grep` 搜不到的隐式爆炸半径：
1. **Python ↔ R ↔ Redis JSON/矩阵契约**：FastAPI `r_bridge.py`、Plumber `plumber.R`、`worker.R`/`run_job.R` 与前端 `ResultViewer.tsx` 对字段名、相对/绝对 `plot_paths` 和稀疏矩阵格式（`dgCMatrix` vs `dgeMatrix`）存在跨语言强耦合。
2. **宿主机 bind-mount 与镜像层割裂**：只改 `r-engine/Dockerfile` 不重新 build/push 镜像，或只更新镜像但未更新 `r-engine/` 源码与持久化 `cistarget` 挂载卷，都会在生产出现「本地测试过、线上缺包/缺文件」。
3. **存量项目目录与数据库历史记录**：修改 `storage_paths.py` 时，不能只测试新生成的 `users/{user}_u{id}`，必须验证历史 `{user_id}` 与游客升级前目录兼容（见 `backend/tests/test_storage_paths.py`）。
4. **前端全局壳层、鉴权状态恢复与离线资产**：登录弹窗/游客升级改动须同时检查 `lib/api.ts` 刷新锁与结果页大图下载 Authorization 头；样式或图标改动须确认无外部 CDN 依赖（内网/无网可用）。
5. **Shell 脚本 `sh`/`dash` 与 Podman 差异**：`start.sh`、`scripts/*.sh` 使用 `/bin/sh`，在 Ubuntu GitHub Actions 中实为 `dash`；`podman-docker` 对 `healthcheck` `test:` 字符串/空白有额外切分行为。

---

## 3. 同 PR 文档同步规则

- 同一 PR 若新增/删除**后端路由、R 分析步骤、`docker-compose` 服务、部署脚本子命令或核心约束**，必须在同一 PR 内同步更新本文档或 [`docs/MAINTAINERS.md`](../MAINTAINERS.md)（若命中核心边界变化，同步更新 [`AGENTS.md`](../../AGENTS.md) 真值速查，但必须保持 `AGENTS.md` 总行数在 `25～35` 行）。

---

## 4. 四步语义审查法（Four-Step Semantic Review）

1. **边界定位与上下文加载**：确认改动命中的子系统（A–F），通读对应真值源码与调用链上下游，不孤立只看 diff 片段。
2. **语义与跨端不变量核验**：检查鉴权存储隔离、`/tmp` tmpfs 容量边界、长任务并发取消不覆盖、稀疏矩阵类型、Shell `dash`/Podman 兼容性及 Grep 盲区。
3. **反证与真实运行检验（`Break it on purpose` & `Run it`）**：核对新增测试是否真正读源码或真实业务逻辑；确认无该改动时测试会失败，改动恢复后全量检查通过。
4. **实证缺陷与同步收敛**：仅报告有明确代码/命令输出支撑的隐患；确认相关治理文档、CI 触发范围与受控文件标签流程均已闭环。
