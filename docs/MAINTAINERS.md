# 维护者文档

面向改代码、发版、编镜像、管机器的人。最终用户请看仓库根目录 [README.md](../README.md)。

## 架构端口对照

桥接 compose（`start.sh` 默认）对外一般只有 `WEB_PORT`（容器内 nginx 听 8080）。下表是 **host 网络 / 容器内**常见取值，方便对照 `docker-compose.server.yml`。

```
┌─────────────────────────────────────────────────────────────┐
│                     Nginx (:9000 host 网络入口)              │
├──────────────────┬──────────────────┬───────────────────────┤
│  Frontend (:3001)│  Backend (:8000) │   WebSocket (/ws/)    │
├──────────────────┴──────────────────┴───────────────────────┤
│            R-Engine (:8787)  Plumber + worker               │
├──────────────────┬──────────────────────────────────────────┤
│ MariaDB (:3307)  │              Redis (:6380)               │
└──────────────────┴──────────────────────────────────────────┘
```

| 组件 | 技术 | 作用 |
|------|------|------|
| 前端 | Next.js 16, deck.gl, Plotly | UI |
| 后端 | FastAPI, SQLAlchemy 2, Redis | REST、鉴权、编排、WS |
| R 引擎 | R 4.3.2, Seurat 5, Plumber | HTTP 计算 |
| Worker | 同镜像 `worker.R` | 队列重任务 |
| DB | MariaDB 11 | 用户 / 项目 / 任务 |
| 缓存 | Redis 7 | 队列、进度 |

## 预构建镜像（GHCR）

| 镜像 | 说明 |
|------|------|
| `ghcr.io/weilabcpu/sccloud-frontend` | CI 推送，**只打 linux/amd64**（arm64 在 QEMU 里 Next 静态生成会 SIGILL） |
| `ghcr.io/weilabcpu/sccloud-backend` | CI 推送，**amd64 + arm64** |
| `ghcr.io/weilabcpu/sccloud-r-engine` | CI 推送，**只打 linux/amd64**（基于不可变 digest 底座镜像分层构建，支持增量装包与代码更新） |

| 何时 | tag |
|------|-----|
| `main` 改 `frontend/**`、`backend/**` 或 `r-engine/**` | `latest` + 短 SHA（只建改动的组件） |
| GitHub Release（Release Please 合并后） | 再加 `vX.Y.Z`、`X.Y.Z` |
| Actions 手动 `workflow_dispatch` | FE/BE/R 三个镜像都建 `latest` + SHA |

默认拉取与 CI 自动发布均使用组织命名空间 `ghcr.io/weilabcpu/...`（`sccloud-frontend`、`sccloud-backend`、`sccloud-r-engine` 均已设为 Public 并关联 `WeiLabCPU/scCloud`，支持匿名拉取）。`start.sh` 与 `scripts/setup-wizard.sh` 会将旧 `.env` 中的 `ghcr.io/zyzhou-saffron/*` 或 `ghcr.io/cangiolo/*` 自动迁移至 `ghcr.io/weilabcpu/*`。

国内节点直连 GHCR 较慢时，可在 `.env` 中配置 `GHCR_MIRROR`（支持逗号分隔主备多个镜像站，如 `GHCR_MIRROR=ghcr.nju.edu.cn,ghcr.1ms.run,ghcr.dockerproxy.net`）或传参 `sh ./start.sh --mirror <hosts>`（三套业务镜像并行拉取并在 `docker tag` 回 `ghcr.io/weilabcpu/*` 后自动清理临时镜像站 tag，无需重启 `dockerd`，前序镜像站异常时按序切换并在全失败后自动回退直连）。

日常线上升级请运行 `sh ./start.sh --upgrade`（或 `sh ./scripts/sccloud-ops.sh upgrade`）：脚本会依次检查当前无 `pending/running` 任务（存在活跃任务安全中止并返回独立退出码 `75`，以区分真实故障退出码 `1`）、将数据库热备到 `./data/backups/` 并按 `SCCLOUD_DB_BACKUP_KEEP`（默认保留最近 14 份，`0` 禁用）自动轮转清理、快进同步 `main` 代码、忽略旧离线 R 包并拉取最新镜像、记录升级前镜像快照、重启并校验 `r-engine-worker` 的 `BRPOP scc:heavyqueue` 就绪状态。后端容器启动阶段统一在 `backend/app/main.py` 单次执行 Alembic 迁移，失败直接中止启动（不再静默吞错）。`r-engine` 在 CI 发布阶段使用 GHCR `:buildcache` 镜像缓存复用未变动的依赖与数据层。

包建议 Public。可选 ACR：Variables/Secrets 配 `ALIYUN_ACR_*`，CI 用 `buildx imagetools` mirror（backend 多架构，frontend 仅 amd64）。

推 R 镜像时加 OCI label，才会出现在仓库 Packages 页：

```dockerfile
LABEL org.opencontainers.image.source="https://github.com/WeiLabCPU/scCloud"
```

## 发版（Release Please）

[release-please](https://github.com/googleapis/release-please) 在 `main` 上根据 `feat:` / `fix:` 维护 Release PR（`CHANGELOG.md`、`version.txt`、`.release-please-manifest.json`）。`ci:` / `chore:` 默认不进 CHANGELOG。

1. 日常 conventional commits  
2. 审未合并的 Release PR，确认 CHANGELOG 后合并  
3. 自动打 `vX.Y.Z` + GitHub Release  
4. `release` 事件触发 docker-publish，FE/BE 推 semver tag  

不要在 main 上手改 `version.txt` 与 release-please 抢跑。未合 Release PR 就不算发过版。

## WGCNA 结果验收

使用 [WGCNA 流程测试](../tests/r/test_wgcna.R) 覆盖样本数和模块数的四种组合，并运行 [评分测试](../tests/r/test_wgcna_scores.R) 核对 Seurat 和 UCell 结果。有效模块按实际分配的模块名去重，排除缺失值、空名和 `grey`。只有一个模块时仍按所选方法评分并导出，仅跳过模块间相关性热图。没有有效模块时，该细胞类型分析失败。单样本时，跳过 Harmony 批次校正，使用并导出 MEs，不生成 hMEs 文件。

批量任务至少有一种细胞类型成功时保留可用结果。部分成功时，结果 JSON 的 `status` 为 `partial`，`failures` 按细胞类型给出原因，前端在结果页显示提示。任务执行状态仍为已完成，便于查看和下载结果。全部失败时，R 接口报错，任务标记为失败。

## R 引擎镜像

默认 [`r-engine/Dockerfile`](../r-engine/Dockerfile) 采用**基于不可变 digest 底座的分层构建**，无需宿主机 `r-library/`，支持本地与 GitHub Actions（`r-engine-ci.yml`、`docker-publish.yml`）直接构建和发布：

- **只改 R 源码（`plumber.R` / `worker.R` / `run_job.R` / `R/` / `reap.c`）或内置小数据**：提交 PR 时 `r-engine-ci.yml` 自动构建镜像并运行 `tests/test_scenic_outputs.R`；合入 `main` 后 `docker-publish.yml` 自动推送 `ghcr.io/weilabcpu/sccloud-r-engine:latest` 与短 SHA。
- **新增生信 R 包**：在 [`r-engine/extra_packages.R`](../r-engine/extra_packages.R) 中声明 CRAN / Bioconductor / GitHub 包（需要额外 apt 系统库时同步写入 `r-engine/Dockerfile` 对应层），PR 阶段会自动增量构建并验证所有包在非 root `rengine` 用户下可加载。
- **重建底层 R 基础环境（如升级 R 主版本或替换 572 个预编译基线库）**：在带 `r-library/` 的机器上使用 [`r-engine/Dockerfile.base`](../r-engine/Dockerfile.base) 构建推送新底座，再把返回的不可变 `@sha256:...` 更新到 `r-engine/Dockerfile` 的 `R_BASE_IMAGE`：

```bash
cp -r /path/to/R/library r-engine/r-library
docker build -f r-engine/Dockerfile.base -t ghcr.io/weilabcpu/sccloud-r-engine:base-r4.3.2 ./r-engine
docker push ghcr.io/weilabcpu/sccloud-r-engine:base-r4.3.2
```

从零不借助 `r-library/` 装包约两小时：可参考 `r-engine/install_packages.R`。

注意：若 compose bind-mount 了 `plumber.R` / `R/`，运行中容器读的是宿主机挂载文件；若新增了 R 包依赖，则必须拉取/重建新镜像并重建 `r-engine` 与 `r-engine-worker` 容器。Dockerfile 始终 `COPY plumber.R worker.R run_job.R`，无挂载时 worker 也能正常启动。

## Host 网络部署

`docker-compose.server.yml`：绑核、大内存 worker 等场景。

```bash
cp .env.example .env.server
# 配置 DB / JWT 等；生产勿用默认管理员口令

docker compose --env-file .env.server -f docker-compose.server.yml up -d --build
# 或 pull 预构建镜像后 up -d（按 .env 中 IMAGE 变量）
```

访问 `http://<server-ip>:9000`。

## 环境变量与 secrets

完整列表见 [`.env.example`](../.env.example)。一键部署由 `scripts/setup-wizard.sh` 写 `.env` 与 `./secrets/`。

要点：

- DB / JWT / Redis / bootstrap 管理员密码在 **`./secrets/`**，compose secrets 挂载  
- `R_REDIS_URL` 由向导/start 按 redis 密码生成  
- `PROJECTS_DATA_DIR` 默认 `./data/projects`（宿主机项目数据落盘目录，收口在仓库目录内，避免占满普通服务器 `/var/lib/docker` 根盘；可按需改为绝对路径）；`PROJECTS_ROOT` 默认 `/data/projects`（容器内固定挂载点）  
- `SCCLOUD_ROOTLESS=1|0`（兼容旧名 `SCLOUD_ROOTLESS`）控制是否叠加 `docker-compose.rootless.yml`（默认在 rootless Docker 下自动叠加；监听地址统一由 `.env` 的 `WEB_BIND_ADDRESS` 控制）  
- 基础镜像支持通过 `.env` 覆盖：`NGINX_IMAGE`、`MARIADB_IMAGE`、`REDIS_IMAGE`（默认钉 digest）  
- 安全：`no-new-privileges`、`cap_drop`；部分服务 `read_only`；基础镜像钉 digest  

## 项目数据路径

```text
./data/projects/                                  # 容器内固定挂为 /data/projects
├── users/
│   └── {username}_u{user_id}/
│       ├── {project_name}/                       # 方案 A：最末级保持项目名，R 引擎产物前缀不变
│       │   ├── _uploaded/                        # 上传数据
│       │   └── ...                               # 分析结果
│       ├── _uploads/                             # 未绑定项目时的分片上传
│       └── _convert/                             # 格式转换临时目录
└── _tmp/
    ├── exports/                                  # 导出 ZIP 临时目录
    ├── chunks/                                   # 分片上传暂存目录
    └── inspect/                                  # R inspect 临时合并目录
```

- 游客：`guest_<uuid8>`，目录为 `users/guest_<uuid8>_u{user_id}/`；默认短保留（见 `ROLE_DEFAULTS`）  
- **老新共存**：历史项目 DB 中已记录的 `/data/projects/{user_id}/{project_name}` 继续按 `storage_path` 正常访问；`storage_paths.py` 的归属校验同时兼容新目录、游客升级前历史目录与旧版数字目录  
- **旧卷迁移**：老部署从命名卷 `sccloud_projects_data` 升级时，`start.sh` 会拦截空目录覆盖并引导运行 `sh ./scripts/sccloud-ops.sh migrate-projects-dir` 无损复制到 `PROJECTS_DATA_DIR`  
- **注意**：`storage_path` 存的是容器内路径（`/data/projects/...`），因此只要保持 `PROJECTS_ROOT=/data/projects` 不变，宿主机迁移 `PROJECTS_DATA_DIR` 无需改库；但 server 栈与一键栈仍**不要混用同一套 DB 却不迁文件**  

## 不用 start.sh

```bash
sh ./scripts/setup-wizard.sh
docker compose --env-file .env pull
docker compose --env-file .env up -d
curl -fsS "http://127.0.0.1:${WEB_PORT:-8080}/healthz"
```

桥接栈 R 探活：`http://127.0.0.1:${WEB_PORT}/r-health`（8787 默认不映射到宿主）。

SQL 可放 `data/initdb.d/`，仅空 MariaDB volume 首次导入。库中已有 users 不会再次 bootstrap 管理员。

## 本地开发

```bash
docker compose -f docker-compose.dev.yml up -d   # Redis + MariaDB

cd backend && python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8000

cd frontend && npm install && npm run dev

docker run -p 8787:8787 \
  -v "$(pwd)/r-engine/plumber.R:/app/plumber.R:ro" \
  -v "$(pwd)/r-engine/R:/app/R:ro" \
  sccloud-r-engine
```

## 部署后 UI 回归

[`.claude/skills/frontend-ui-test/SKILL.md`](../.claude/skills/frontend-ui-test/SKILL.md) — 浏览器真点击回归（非 Playwright CI）。带上环境 `BASE_URL`。

## 项目结构（摘）

```
sccloud/
├── frontend/          # Next.js；CI 仅 amd64
├── backend/           # FastAPI
├── r-engine/          # plumber + worker + Dockerfile
├── nginx/
├── start.sh
├── docker-compose.yml
├── docker-compose.rootless.yml
├── docker-compose.server.yml
├── secrets/           # gitignore
├── scripts/
└── docs/
```

## API 索引

认证 `/api/auth`：register、login、refresh、me、change-password；另有 guest / upgrade-guest。  
项目 `/api/projects`：CRUD。  
任务 `/api/tasks`：提交、查询、取消、marker。  
上传 `/api/upload`：分片 init/chunk/complete。  
转换 `/api/convert`。  
系统：`GET /api/health`，`WS /ws/tasks/{id}`。

入口健康：桥接 `GET /healthz`（经 nginx）。

## SCENIC 与本地构建

SCENIC 的依赖安装已固化在 R 底座镜像及 [`r-engine/Dockerfile.base`](../r-engine/Dockerfile.base) 中，包括 SCENIC、RcisTarget、GENIE3、AUCell、Arrow 和人/鼠注释包；分层构建 [`r-engine/Dockerfile`](../r-engine/Dockerfile) 通过 [`r-engine/extra_packages.R`](../r-engine/extra_packages.R) 校验基线包与增量包均可加载，缺包即失败。`SCENIC_REF` / `RCISTARGET_REF` 构建参数固定官方源码版本，升级时需验证 motif 注释与 feather 格式兼容性。

R 镜像现已纳入 `.github/workflows/r-engine-ci.yml`（PR 阶段自动构建与 R 契约测试）与 `.github/workflows/docker-publish.yml`（合入 `main` 与发版时自动发布）。线上部署节点在镜像更新后仍须执行 `docker compose pull r-engine r-engine-worker && docker compose up -d` 重建容器；仅重启旧容器不会生效新依赖。

cisTarget 数据库需提前下载到 `r-engine/data/cistarget/`，步骤见[数据库说明](../r-engine/data/cistarget/README.md)。该目录在 compose 中同时挂载给 R API、worker 和后端；数据库不进入 Git 和镜像。小型内置 RDS 与各自 README 则纳入 Git，部署时由后端只读挂载分发。

SCENIC 默认用最多 5,000 个细胞推断网络，参数页可调整；AUCell 仍对全部细胞评分，因此抽样不能保证大样本不会耗尽内存。核数按宿主可检测 CPU 数封顶，容器 CPU 配额和内存仍需管理员合理设置。

前后端支持可选镜像源参数：

```bash
docker build --build-arg PIP_INDEX_URL=https://mirrors.ustc.edu.cn/pypi/simple -t sccloud-backend:local backend
docker build --build-arg NPM_REGISTRY=https://registry.npmmirror.com -t sccloud-frontend:local frontend
```

`backend/Dockerfile.local` 仅用于基于已有后端镜像更新应用与 Alembic 迁移。Python 依赖变化时请使用标准 `backend/Dockerfile` 重建。

标准 compose 保持 `init: true`，用于回收 R 子进程。rootless Podman 若报告缺少 `catatonit`，应由宿主机管理员安装它。确有需要时，可在个人 override 文件中为受影响服务设置 `init: false`，并在本机验证进程回收；不要修改公共 compose 的默认值。
