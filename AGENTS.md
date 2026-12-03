# scCloud — Agent 研发与审查导航

## 子系统设计与审查（Subsystem design and review）
改动任何核心模块前，先阅读 [子系统设计参考](docs/subsystems/README.md) 并核实其链接的真实源码。准备或审查 PR 时，遵循该页规定的文档同步更新、语义变更描述与四步审查规则。

## 代码标准与 PR 验收（Code standards）
编写代码、补充测试、执行 PR 审查及合入前验收时，严格对照 [代码标准与 PR 验收规范](docs/code-standards.md)（含全链路闭环、四级防呆硬化阶梯、`Break it on purpose` 反证法与 PR 审核 SOP）。

## 协作者与外部 PR 初筛（Collaborator & community PRs）
审查任何 PR 前，先阅读 [协作者与 PR 初筛规范](docs/contributors.md)：先执行越界与安全风险初筛（Look for harm first），识别需维护者加签放行的受控文件与直接打回的脏工作区提交。

## 近期踩坑记录（Lessons）
改动任何代码或撰写评审意见前，必读 [LESSONS.md](LESSONS.md)。每晚由定时任务按 `reviewed-through` 游标增量复盘当日主干提交；在不同自然日累计触发满 `Seen 3×` 的教训正式晋升写入 [docs/code-standards.md](docs/code-standards.md)。

---

## 运行时真值速查（Runtime Source of Truth）
- **配置与容器边界真值**：
  - 编排与环境变量以 [`docker-compose.yml`](docker-compose.yml)、[`start.sh`](start.sh)、[`.env.example`](.env.example) 与 [`backend/app/config.py`](backend/app/config.py) 为唯一真值。
  - 后端 `/tmp` 为 `128MB tmpfs`，大临时文件必须写入 `settings.tmp_root`（`/data/projects/_tmp`）；若线上 `r-engine` 挂载了宿主机文件，仅改镜像不会更新运行中进程。
- **状态与服务分层真值**：
  - 前端请求与双层鉴权存储（游客 `sessionStorage` / 正式用户 `localStorage` + 401 刷新锁）唯一收口于 [`frontend/src/app/lib/api.ts`](frontend/src/app/lib/api.ts)，禁止组件层直读鉴权键或新增裸 `fetch("/api/...")`。
  - 后端用户磁盘路径归属唯一收口于 [`backend/app/utils/storage_paths.py`](backend/app/utils/storage_paths.py)；R 计算分发唯一收口于 [`backend/app/utils/r_bridge.py`](backend/app/utils/r_bridge.py)（秒级重绘走 `QUICK_STEPS`，重任务入 `scc:heavyqueue` 由 [`r-engine/worker.R`](r-engine/worker.R) 派生可 kill 子进程）。
- **全量验证命令**：
  - 仓库根目录运行 `sh ./scripts/run-checks.sh`（自动执行静态契约、受控路径门禁与部署脚本单测，并按环境探测运行后端 `pytest`、前端 `typecheck` 与 R SCENIC 校验）。
