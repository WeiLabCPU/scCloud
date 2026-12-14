<!-- reviewed-through: b22a6e5 (2026-12-14 13:52 +0800) -->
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

7. **跨端数据集与计算资源改动在评审中逐轮暴露部署和失败语义遗漏**
   - 现象：PR #150 的多个评审轮次依次发现 cisTarget 使用作者机器绝对路径、目录登记的数据集缺少真实非空 RDS、SCENIC 数据库匹配过宽、复制失败后的项目/额度及半文件清理、并发额度回滚、事件循环阻塞和物种映射错误；这些问题主要在后续提交中逐项补齐，显示跨端预检和首轮验证不足，造成同一 PR 多轮返工。
   - 约束：涉及数据目录、容器挂载、后端导入和 R 消费端的功能，在送审前须全仓核对所有消费者使用同一可配置路径，并以真实部署资产而非占位文件验证可用性；同时覆盖成功导入、缺失/空资产、复制失败清理、并发额度更新、异步大文件复制及物种传递等声明边界。前端新增直接分析/追加数据集交互须另行核验 UI 状态传递；若无法运行，明确列入 `Not run`，不得以路由测试替代。
   - Seen 1× (2026-12-10)

---

## 已晋升至代码标准（Moved to the code standards）

- **行为修复的验证必须覆盖关键语义边界，不能以构建、源码字符串断言或狭窄测试代替**：PR #112 的首次不展示历史结果、按当前页面会话恢复结果等交互变更缺少对应行为测试；PR #141 解决大样本图例滚动与长名称溢出，但预览只有两个样本；PR #121 的 GENIE3 分片参数虽有目标集合切分测试和真实端到端冒烟，但缺少实际分片执行的行为测试；PR #123 的原子 JSON 写入经容器/NFS 手工验证，仍缺少自动化覆盖目标替换与并发写入；PR #147 未端到端验证 record 写入 manifest、publish 读取并追加摘要的生命周期；PR #148 经评审才补边界与生命周期断言。PR #153 的评审指出 UI-preview `run.sh` 新增分支仅有源码字符串断言，未实际覆盖 R 镜像构建与回退行为，仍带着该验证缺口合入；虽随后补充了 `tests/test_ui_preview_run_behavior.py` 对真实 shell runner 的 mock 命令行为验证，覆盖命中 R 镜像变更时构建并选择新镜像，以及旧 Dockerfile 回退到发布镜像，仍需按具体改动边界做反证。PR #150 的评审又明确指出前端直接分析/数据集导入交互缺少可重复行为验证；后端路由测试虽覆盖鉴权、归属、复制内容和多种失败边界，未证明 UI 到分析页的会话状态传递，PR 验收正文也未列出 `Break it on purpose` 或 `Not run` 边界，最终仍合入。PR #155 再次扩展 QC 与聚类图表布局、图例及 R 绘图行为，但验证记录仅列 `npm run build`、容器健康和单样本界面核验；审查还明确指出 QC 相关性图按样本着色缺少测试，作者以 Seurat 函数签名及手工结果回应，未提供可重复的多样本行为断言。PR 正文未记录 `Break it on purpose` 或具体 `Not run` 边界。该次评审讨论有技术依据且未证实实现错误，但声明的多样本配色、响应式布局与稀疏矩阵内存行为仍缺少对应的自动化回归验证。约束：测试必须对应修复声明的触发条件和关键边界，按风险采用行为测试、真实交互核验或隔离集成测试；构建成功、狭窄测试和手工实测不能替代可重复回归保护。合入验收须记录 `Break it on purpose` 与 `Not run` 边界；见 [docs/code-standards.md](docs/code-standards.md) 第 2、3 节与第 8 节映射表。
