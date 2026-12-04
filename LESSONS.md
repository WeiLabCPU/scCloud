<!-- reviewed-through: 89c1c73 (2026-12-05 06:43 +0800) -->
# 经验教训与防复发记录（Lessons Learned）

每次改动代码或审核 PR 前请先阅读本文件；同时每晚由定时复盘 Agent 基于首行 `reviewed-through` 游标增量审查当日新增提交与 PR 评审记录，排查**二次返工**、**带病合入**与**验证过薄**问题。

- **`Seen N×` 计数规则**：按**不同自然日**累计复盘或审核命中该模式的次数（如 `- Seen 1× (YYYY-MM-DD)`).
- **满 3 次晋升规范**：当某条活跃教训在 3 个不同自然日累计达到 **`Seen 3×`** 时，按四级硬化阶梯补充静态/单测守卫，将其核心约束写入 [docs/code-standards.md](docs/code-standards.md)（同步更新末尾「规则与机器守卫映射表」），原条目移入本文件底部的「已晋升至代码标准」归档区。

---

## 活跃观察教训（Active Lessons）

1. **R 稀疏矩阵 `+ 1` 触发稠密化导致 S4 方法派发崩溃**
   - 现象：在 [r-engine/R/scenic.R](r-engine/R/scenic.R) 中对 `dgCMatrix` 稀疏计数矩阵直接执行 `log2(exprMat + 1)` 会隐式生成稠密 `dgeMatrix`，导致下游 `AUCell::AUCell_buildRankings` S4 方法找不到签名而崩溃。
   - 约束：必须保持 `dgCMatrix` 稀疏类型，仅对 `@x` 非零槽位执行 `log2(result@x + 1)` 变换（已在 [tests/test_scenic_outputs.R](tests/test_scenic_outputs.R) 覆盖行为断言）。
   - Seen 1× (2026-11-30)

2. **叠栈 PR 基线分支合入自动删除会连带关闭下游 Fork PR**
   - 现象：下游协作 PR 以某特性分支（如 `feat/my-changes`）而非 `main` 为 `base` 时，一旦上游 PR 合入并触发 GitHub 自动删除源分支，GitHub 会连带将下游 PR 自动标为 `Closed`，且在源分支缺失期间拒绝直接在 UI `Reopen`。
   - 约束：合并上游 PR 前须先核查是否存在以该分支为基线的开放下游 PR，提前将其 `base` retarget 到 `main` 后再合入。
   - Seen 1× (2026-11-30)

3. **线上宿主机 bind-mount 覆盖容器镜像层与单文件 inode 陷阱**
   - 现象：[docker-compose.yml](docker-compose.yml) 将宿主机 `./r-engine/plumber.R` 与 `./r-engine/R/` 挂载进运行中的 `r-engine` / `r-engine-worker` 容器；在生产目录直接切换分支会实时覆盖旧容器代码，而缺少对应 R 包的新代码会让运行中进程直接异常。
   - 约束：涉及评审、迁移或构建新分支时必须使用独立 `git worktree`，严禁在生产部署目录切换分支或触碰 bind-mount 源文件。
   - Seen 1× (2026-11-30)

4. **CI 侧 LLM 集成按单一供应商硬编码且漏传协议字段，导致同日三连返工**
   - 现象：夜间复盘 Agent 首次合入（`e598c03` / PR #115）时把模型接入写成特定网关的专属变量并靠 `base_url` 现场猜协议，多轮工具调用循环也只在 `content`/`tool_calls` 上回填历史消息：出站请求既未带 `x-session-id` / `x-opencode-session` 会话路由头，也丢弃了 provider 返回的 `reasoning_content`，于是同一天又连开两个 PR 返工（`e8c2450` 统一为通用 `LLM_BASE_URL` / `LLM_API_KEY`，`5a8e325` 补会话头与推理字段回填）。原单测只 mock `urlopen` 断言「请求能发出、配置能解析」，对出站 payload 的必需字段与历史消息完整性零断言，属验证过薄。
   - 约束：外部 LLM/HTTP 集成交付时，① 配置一律走通用变量 + 单一 `resolve_llm_config` 收口，禁止在脚本里写死供应商专属变量或模型名；② 多轮工具调用必须原样回填 `reasoning_content`、`tool_calls`、会话路由头等协议字段；③ [tests/test_nightly_lessons.py](tests/test_nightly_lessons.py) 须对出站请求头与回填消息做字段级断言，并按 `Break it on purpose` 反证（删掉某个字段后测试必须真实变红）。
   - Seen 1× (2026-11-30)

5. **7 容器冒烟仅检查 HTTP 端点会漏掉 R Worker 未就绪**
   - 现象：新增隔离 7 容器冒烟验证后，后续修正才补上 `r-engine-worker` 必须处于 `running` 且日志已进入 `BRPOP scc:heavyqueue` 的就绪判定；仅验证 `/healthz`、`/r-health` 和首页不能证明后台任务消费者已可用。
   - 约束：完整栈冒烟测试在报告成功前，必须同时验证关键后台 Worker 的运行状态与实际消费循环就绪信号，不能用 HTTP 健康端点代替异步处理链路验证。
   - Seen 1× (2026-11-30)

6. **AI PR 行内评论不得将差异外坐标吸附到附近代码行**
   - 现象：PR #139 的评审已指出，`scripts/pr_review_agent.py` 的 `DiffLineIndex.resolve_inline_anchor()` 会把不在 diff hunk 内的目标行吸附到两行范围内的有效行；例如请求行 54 会被映射到第 52 行。这样可能把评审意见错误地挂到另一段代码，而不是使用 diff 外展开评论回退。尽管评审指出该风险，合并后的实现和测试仍保留吸附行为，属于带病合入及验证与评审结论未闭环。
   - 约束：仅当模型给出的目标行确实存在于对应文件、对应 side 的 diff hunk 行映射中，才允许创建行内锚点；不得将无效坐标吸附到邻近行，应回退为展开评论。行为测试须覆盖“紧邻 hunk 但不在 hunk 中”的坐标，断言不生成错误锚点。
   - Seen 1× (2026-12-02)

7. **行为修复的验证必须覆盖关键语义边界，不能以构建或狭窄测试代替**
   - 现象：PR #112 的首次不展示历史结果、按当前页面会话恢复结果等交互变更缺少对应行为测试；PR #141 解决大样本图例滚动与长名称溢出，但评审指出预览只有两个样本，未验证滚动、标题固定和长名称场景。PR #121 的 GENIE3 分片参数虽有目标集合切分测试和真实端到端冒烟，但评审仍明确指出缺少对实际分片执行的行为测试；PR #123 的原子 JSON 写入经容器/NFS 手工验证，评审仍建议补充自动化覆盖目标替换与并发写入。此次 PR #147 的评审又指出，流式 token 用量测试没有端到端验证 record 将 `tokenUsage` 写入 manifest、publish 读取并追加步骤摘要的生命周期，尽管该验证缺口未在合入前补齐；PR #148 则经评审才补上无预览引用时清理目录和按合并时间排序的边界及生命周期断言。合并记录显示，构建成功、狭窄单元测试或一次性手工实测都不能自动证明未覆盖的关键行为边界已受到可重复回归保护。
   - 约束：测试必须对应修复声明的触发条件和关键边界（如 UI 会话恢复、多项列表/长内容、真实分片执行、目标文件替换/并发写入及跨作业数据生命周期）；按风险采用真实交互核验、自动化行为测试或隔离集成测试。构建成功或不具代表性的截图仅证明构建/渲染；若评审指出目标边界未覆盖，合入前须补充可复核证据或记录负责人的明确风险接受，并避免将已完成的手工验证误述为自动化回归覆盖。
   - Seen 2× (2026-12-05)

---

## 已晋升至代码标准（Moved to the code standards）

- **`pull_request_target` 工作流严禁检出未信任 PR 代码**：审计发现原 `.github/workflows/mimo-pr-review.yml` 在带写权限的 `pull_request_target` 下直接 checkout `refs/pull/<num>/merge`，存在任意 PR 执行高权限代码风险；已修复为仅检出受信任 `base.sha` 并收口环境变量传参，由 [tests/test_static_contracts.py](tests/test_static_contracts.py) 强制守卫。
- **前端双层鉴权存储与 API 封装唯一收口**：游客 `sessionStorage` 与正式用户 `localStorage` 键读写、401 刷新锁统一收口于 [frontend/src/app/lib/api.ts](frontend/src/app/lib/api.ts)，由 [tests/test_static_contracts.py](tests/test_static_contracts.py) 扫描拦截组件层越界直读与新增裸 `/api/` 请求。
- **后端大临时文件严禁写入 `128MB /tmp` tmpfs**：所有上传分片、导出 ZIP 与格式转换临时目录必须落在 `get_settings().tmp_root`（`/data/projects/_tmp`），由 [tests/test_static_contracts.py](tests/test_static_contracts.py) AST 静态检查与 [backend/tests/test_tmp_storage.py](backend/tests/test_tmp_storage.py) 双重拦截。
- **Podman 兼容健康检查 `CMD` 禁含空白字符**：`docker-compose*.yml` 健康检查参数禁止出现空格以免被 `podman.socket` 二次切分破坏，由 [tests/test_start_sh.sh](tests/test_start_sh.sh) `U26` 持续守卫。
