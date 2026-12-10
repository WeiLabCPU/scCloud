# scCloud PR 界面与端到端实跑预览（UI Preview）

本目录实现与 `yetone/magpie` / `cangiolo/yuejuba-miniprogram` 对齐的三段式隔离 PR 界面实跑与录屏预览系统，使审阅者在审查前端或分析链路 PR 时，能直接看到「PR 真实编译的 7 容器 + 内置单细胞数据集实跑结果 + Playwright 2x 动态走查视频与关键状态截图」。

## 三 Job 物理隔离架构

1. **`detect`（受信任主干，写 PR 占位标记）**
   - 仅检出 `main` 分支的 `.github/ui-preview/`；
   - 命中前端代码（`frontend/src/**`、`frontend/public/**` 等）或 `nginx/`，以及手动打上 **`ui-preview` 标签** / 通过 `workflow_dispatch` 指定 PR 号时触发（仅修改 `.github/ui-preview/` 脚本自身不自动触发）；
   - 在 PR 描述底部写入/更新固定标记块 `<!-- sccloud-ui-preview:begin --> ... <!-- sccloud-ui-preview:end -->` 并上传 `pr-info` 工件。
2. **`record`（隔离沙箱，`permissions: { contents: read }`，零仓库写权限）**
   - `run.sh`、`seed.mjs`、`record.mjs` 与 `cursor.js` 仍从受信任 `main` 检出，防止恶意 Fork PR 篡改防泄密熔断逻辑；同时按稀疏检出加载 `main` 的 `frontend/` 与 `nginx/` 用于前后对比；
   - PR 代码在独立临时目录编译并拉起完整 7 容器栈（`127.0.0.1:18080`）：若 Diff 涉及 `frontend/` 则现场 `docker build` PR 前端镜像，若涉及 `backend/` 则现场 `docker build` PR 后端镜像，若涉及 `r-engine/Dockerfile`、`r-engine/extra_packages.R` 或 `r-engine/reap.c`（且 PR `Dockerfile` 已采用分层构建不依赖 `r-library/`）则现场 `docker build` PR 分层 R 镜像；普通 R 脚本变更通过 Compose bind-mount 即时生效；
   - 拉起容器前，在断网且降权的临时 R 容器（`--network=none --cap-drop=ALL --security-opt no-new-privileges:true`）中运行 [`seed_preview_dbs.R`](./seed_preview_dbs.R)（PR 可通过 `tests/r/seed_preview_dbs.R` 覆盖扩展），为沙箱 `r-engine/data/` 生成几 KB 级合成迷你演示数据库（默认包含 `hg38` SCENIC 迷你 Arrow Feather 文件），并将清单写入 `preview-dbs.json` 透传给 `seed.mjs` / `record.mjs`，便于前端展示依赖外部数据库的选库与参数面板（真实 GB 级大库计算仍以 `r-engine-ci.yml` 迷你假库测试与本地真库实跑为准）；
   - 涉及前端或网关改动时，在同一预热后端旁以零重跑数据集的方式加起 `main` 基准前端与网关（`127.0.0.1:18081`），共享同一个 `backend:8000` / R 引擎实例；
   - [`seed.mjs`](./seed.mjs) 登录 `admin`，创建演示项目并将内置 [`demo_subset.rds`](../../r-engine/data/datasets/demo-test-subset/demo_subset.rds)（1,000 个细胞）按真实分片上传 + R 引擎解析 + 全流程 Phase 1（质控、标准化、PCA/Harmony/UMAP 聚类、细胞注释）与 Phase 2（`markers` 差异基因）完整跑通；遇偶发分析失败时自动新建流程重试一次，连续失败则非零退出阻断后续录制；
   - [`record.mjs`](./record.mjs) 先校验预热未报错，再调用通用 `LLM_BASE_URL` + `LLM_API_KEY`（携带 `x-opencode-session` 路由头）结合 `pr.diff` 与真实页面 DOM 大纲（标注 `[disabled]` 禁用控件并拦截误点、剔除含分数/斜杠的无效 Tailwind 类名、按文字定位时优先选取最内层可点击节点并兼容 `bottom` / 文字滚动）动态编排操作步骤，先在 PR 端（`18080`）录制并在报错时重规划重录一次，再将定稿步骤回放到 `main` 基准端（`18081`，兼容 PR 新增控件软跳过），使用 Chromium 2x + 红色鼠标轨迹/点击波纹 + 顶部标签（`修改前 · 主干` / `修改后 · 当前 PR`）+ 中文步骤字幕合成为单条 `1920x600` 左右分屏对比 MP4、WebP 动图与成对前后对比截图；任意截图前及操作后均执行 `checkLeak()` 屏幕防泄密熔断扫描，若发现密钥或重试后仍存在未恢复错误则清空残留媒体并非零退出。
3. **`publish`（受信任主干，绝不执行 PR 代码）**
   - 仅当 `record` 成功且无密钥泄露或未恢复错误时，才将产物及静态播放器页面以 `--orphan` 孤儿提交方式推送到 `ui-previews` 分支，并自动清理已关闭 PR 的旧目录；
   - 更新 PR 描述底部标记块：正常时展示摘要、网页对比播放器链接、MP4 下载以及左右并排的修改前后高清对比截图；预热或录制失败时拦截无效视频发布，仅保留失败状态与运行记录链接。

## 手动触发与排查

- 为任意 PR（包括非前端/R/后端 PR）触发实跑预览：
  - 给 PR 添加标签 `ui-preview`；或
  - 运行 `gh workflow run ui-preview.yml -R WeiLabCPU/scCloud -f pr=<PR号>`。
- 回归与契约测试：由 [`tests/test_ui_preview.py`](../../tests/test_ui_preview.py) 与 [`tests/test_static_contracts.py`](../../tests/test_static_contracts.py) 覆盖。
