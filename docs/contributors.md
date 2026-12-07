# scCloud 协作者与 PR 初筛规范（Look for harm first）

所有外部贡献与协作者提交 PR 进入代码逻辑审查前，须先按本规范完成越界与安全风险初筛；本机制在免费/公开及私有组织仓库下均可独立生效，替代付费 GitHub `CODEOWNERS` 的强锁约束。

---

## 1. 越界与安全风险初筛（Look for harm first）

收到任意 PR（尤其协作账号或自动化分支提交的 PR）时，优先检查以下高危信号：
1. **CI / Workflow 权限越界与注入**：
   - 严禁在 `pull_request_target` 工作流中检出 PR `head` 或 `refs/pull/*/merge` 执行脚本/命令（避免恶意 PR 窃取 Repository Secrets 或覆盖仓库状态）。
   - 严禁将 `${{ github.event.pull_request.title }}`、分支名、PR 正文直接拼接进 Shell `run:` 脚本，所有不可信上下文一律通过 `env:` 注入再由脚本安全读取。
2. **受控系统配置或安全防线私自放宽**：
   - 未经维护者明确沟通与评审，协作者不得私自放宽 `docker-compose*.yml` 安全选项（如 `cap_drop`、`no-new-privileges`）、删除 `init: true`、修改 `nginx` 访问规则，或修改本治理文档与静态门禁测试来绕过红灯。
3. **直接打回的脏工作区提交与测试数据规范**：
   - PR 严禁夹带开发过程中的大体积数据文件（`.rds`、`*.feather`、`*.h5ad`、`*.h5seurat`）、运行生成的测试数据库修改（如无故修改 [`backend/test.db`](../backend/test.db)）、本地 `.env`、`secrets/` 明文密钥或构建缓存。
   - 若 PR 新增或改动涉及新数据格式或外部参考数据库的分析流程，不得直接提交原始大文件，应按 [`.github/PULL_REQUEST_TEMPLATE.md`](../.github/PULL_REQUEST_TEMPLATE.md) 提供几 KB 级合成迷你测试数据/假库生成脚本（`tests/r/test_<module>.R`，涉及界面选库时同步扩展 `tests/r/seed_preview_dbs.R`），并在 PR 描述中附本地真实数据实跑记录。
4. **主干修复回退检查**：
   - 检查 PR `diff` 是否因为旧分支滞后而回退了 `main` 上近期已合入的关键修复（如 SCENIC `dgCMatrix` 修复、GHCR `ghcr.io/weilabcpu/` 默认地址、`/tmp` tmpfs 防护等）。

---

## 2. 受控文件清单与 `maintainer-approved` 放行流程

### 仓库维护者名单
- 组织 Owner / 仓库管理员：`cangiolo`、`xiaoqiangq`（含仓库所属组织 `WeiLabCPU`）。

### 受控路径清单（Protected Paths）
以下路径纳入 [`tests/lib/protected_paths_gate.py`](../tests/lib/protected_paths_gate.py) 自动门禁：
- **CI 工作流与 Prompts**：`.github/**`
- **AI 治理导航与规范**：`CLAUDE.md`、`AGENTS.md`、`LESSONS.md`、`docs/code-standards.md`、`docs/contributors.md`、`docs/subsystems/**`、`*安全规则*`
- **机器门禁脚本与契约测试**：`tests/lib/protected_paths_gate.py`、`tests/test_protected_paths_gate.py`、`tests/test_static_contracts.py`、`tests/test_promoted_lints.py`、`tests/test_pr_review_agent.py`
- **部署、容器构建与运维脚本**：`docker-compose*.yml`、`start.sh`、`.env.example`、`scripts/**`、`nginx/**`、`backend/Dockerfile*`、`frontend/Dockerfile*`、`r-engine/Dockerfile*`、`r-engine/reap.c`
- **服务端鉴权、配置、管理与数据库迁移**：`backend/app/auth/**`、`backend/app/admin/**`、`backend/app/config.py`、`backend/alembic/**`

### 门禁动作与放行流程
- **默认红灯阻断**：当 `PR_AUTHOR` 不在维护者名单内、修改命中任意受控路径，且 PR 未打 `maintainer-approved` 标签时，CI Job `Governance & Static Contracts` 自动失败并列出具体触发的受控文件清单。
- **加签放行与自动撤销**：维护者逐行审阅受控改动确认无害后，在 PR 右侧打上 **`maintainer-approved`** 标签，CI 自动监听 `labeled`/`unlabeled` 事件重跑转绿。

---

## 3. 协作者禁自合主干与分支卫生要求

1. **禁止未评审直接合入主干**：所有改动必须经独立 PR 走完 CI 检查与维护者评审后合入 `main`；禁止协作者直接 `git push origin main`。
2. **禁止叠栈 PR 指向待删特性分支**：若功能依赖另一未合 PR，合入上游分支前须由维护者统筹 retarget 到 `main`，避免触发 GitHub 自动关单。
3. **清晰、真实的功能提交说明与署名**：PR 描述需说明影响范围、本地实跑验证命令与 `Not run` 边界；禁止虚构测试通过结论，并规范使用 [`.github/`](../.github/workflows/ci.yml) 中的门禁清单自查后再请求评审。
