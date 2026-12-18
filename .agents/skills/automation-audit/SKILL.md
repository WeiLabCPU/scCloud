---
name: automation-audit
description: >
  Audit scCloud's repository automation infrastructure during human review to find both
  reliability gaps worth fixing and over-defensive or over-engineered checks, workflows,
  prompts, and scripts worth simplifying or pruning. Use whenever the user asks to review,
  audit, or check scCloud's CI/CD, GitHub Actions workflows, AI PR review bot, nightly
  lessons review, UI preview pipeline, static contracts, protected-paths gate, deploy/smoke
  scripts, or asks things like "检查自动化设施", "看看 CI/机器人有没有过度防御",
  "自动化体检", "哪些检查该加、哪些该删", "审一下这套自动化是不是太重了", or does a
  periodic human review of repository governance and automation reliability.
---

# scCloud 自动化设施体检（Automation Audit）

在人工审核 scCloud 仓库的自动化设施时，沿着**两条相反的轴线**做实证体检：

1. **提升真实可靠性（补强缺口）**：找出静默失效、权限或安全缝隙、漏测入口、过时说明与断裂的反馈闭环。
2. **消除过度防御与过度工程化（删繁减负）**：找出为了极低概率理论边界（如毫秒级微观竞态、上游已兜底的二次防呆）堆砌的复杂逻辑、重复门禁、制造多轮返工的过严机器人提示词，以及维护成本高于风险的厚重脚本。

目标不是“越严越好”，也不是“一刀切删光”，而是让每一条自动化规则都用**最小复杂度**兜住**真实且高代价的故障**。

---

## 默认运行原则

- **默认只读体检**：本 skill 执行期间**不修改仓库代码、不切分支、不发 PR、不改远端仓库设置**。先拿真实证据输出三栏决策清单，等审核人拍板具体条目编号后，再基于 `origin/main` 另开独立 worktree（绝不改动宿主机生产 checkout）落地并跑 `sh ./scripts/run-checks.sh`。
- **支持全查或单模块抽查**：审核人未指定范围时默认覆盖全部 5 层自动化设施；若指定了某模块（例如“只查 PR 审查机器人”、“只查 UI 预览”、“只查部署和冒烟脚本”），则用对应 `--scope` 聚焦深挖，不凑无关篇幅。
- **证据优先于观感**：每条结论必须落到真实文件路径、行号或客观运行统计（代码行数、近期改动频次、CI 成败率、PR 返工轮次）。拿不出源码或运行证据的猜测，不得写入建议清单。

---

## 四步体检流程

### Step 1：先跑只读采集脚本，拿到客观基线

在仓库根目录执行自带的零依赖采集脚本，先把自动化设施的体量、工作流卫生状态、Shell 覆盖矩阵、近期改动热度和（可选）GitHub Actions / PR 返工统计拉出来：

```bash
python3 .agents/skills/automation-audit/scripts/collect_automation_health.py --scope all
```

可选参数：
- `--scope <all|review|preview|nightly|governance|deploy>`：按需聚焦单层。
- `--days <N>`：统计最近 N 天（默认 `30` 天）自动化文件的 git 改动频次。
- `--no-gh`：在无网、未登录 `gh` 或快速本地体检时跳过 GitHub API 查询。
- `--json`：输出机器可读 JSON。

为什么先跑脚本再读代码：凭印象做审查容易只盯着最近踩过的坑，而 LOC（代码行数）、测试/源码比例、近期改动频次、工作流成败/取消率和 PR 机器人返工轮次，能一眼暴露“哪里在静默坏掉”以及“哪里成了高维护黑洞”。

### Step 2：按范围加载清册与双轴标尺，直读真实源码

按需阅读两份参考文档（避免全量背诵，对照当前源码核验）：
- 设施清册与已知接缝：[references/automation-inventory.md](references/automation-inventory.md)
- 双轴审查标尺与校准红线：[references/audit-rubric.md](references/audit-rubric.md)

接着**直接读取本轮覆盖范围内的真实源码**（workflow YAML、脚本、prompt、关键测试），核实：
- 文档注释与真实 workflow / 脚本行为是否漂移；
- 采集脚本标出的异常点（如缺 `timeout-minutes` / `permissions` / `workflow_dispatch`、Shell 脚本漏检或重复检、高返工或超长脚本）在源码里到底是怎么写的；
- **跨层接缝与直接导入的共享底层**：即便是单模块抽查，也要顺藤摸瓜核查本模块直接 `import` 或复用的共享底层代码（例如 `pr_review_agent.py` 复用 `nightly_lessons_agent.py` 的工具执行与 LLM 调用层），以及“编排配置（`docker-compose*.yml`）↔ 镜像（`Dockerfile`）↔ 冒烟脚本 / 健康探针”之间的跨层接缝，因为参数注入、重复客户端与挂卷遮蔽导致的假绿往往藏在这些接缝处；
- 近期是否有“为了防理论边界而不断叠罗汉”的补丁痕迹（看源码分支密度、重试/回滚套娃层数、测试里大量模拟微观竞态的用例）。

### Step 3：逐项过「成本收益校准门」，归入三栏清单

每条候选发现写入报告前，必须先自问三个校准问题（详见 [references/audit-rubric.md](references/audit-rubric.md)）：
1. **真实概率 × 爆炸半径**：它防的是历史上发生过 / 容易触发且后果严重的事故（如密钥泄露、生产宕机、破坏用户数据、CI 静默假绿），还是几乎不会发生的理论微观竞态？
2. **日常摩擦与维护账单**：保留或加上它，会带来多少代码行数、CI 时长、机器账单或人工返工轮次？
3. **残余风险底线（针对删减项）**：如果按建议简化或删除，最坏情况下会发生什么？是否已有上游/人工兜底？

严守底线：**绝不为了“减负”而建议削弱真正保护安全与数据底线的低成本守卫**（例如 `pull_request_target` 仅检出 trusted base、`protected_paths_gate.py`、`128MB /tmp` 检查、`api.ts` 鉴权收口、`r-engine` 分层构建校验）。这些属于高性价比核心护栏，应归入「暂不动 / 继续观察」并写明保留理由。

将所有通过校准的条目分进三栏，并给每条编上易点名的 ID（`A1`、`B1`、`C1`…）：
- **A. 需要补强或改进的可靠性缺口（Add / Harden）**：按「影响 × 概率」排序。
- **B. 建议删繁减负的过度防御 / 过度工程化（Simplify / Prune）**：按「日常摩擦 / 维护成本」排序。
- **C. 暂不动 / 继续观察（Keep & Watch）**：看起来厚重但目前值得保留的设施，说明原因与未来触发重审的信号。

### Step 4：输出可拍板的体检报告

按以下紧凑结构输出报告（使用通俗中文，避免空洞术语；首次出现的专业词在括号里用大白话解释）：

1. **【结论】**：1–2 句话给出本轮自动化体系的整体健康判断、最优先要补的 1–2 个缺口、最值得先瘦身的 1–2 个负担。
2. **【客观快照】**：简洁表格列出采集脚本拿到的关键事实（覆盖层、脚本/测试行数、近期改动热点、工作流卫生异常、CI 运行/返工数据；若跳过了 `gh` 查询，明确标出 `Not run` 边界）。
3. **【A. 补强缺口清单（提升可靠性）】**：按编号 `A1, A2...` 列出，每条包含：
   - **定位与证据**：文件与行号 + 运行/统计证据
   - **当前风险**：会如何静默失效或漏网
   - **最小改法**：具体、低复杂度的补强方案与预期收益
4. **【B. 删繁减负清单（消除过度防御 / 过度工程化）】**：按编号 `B1, B2...` 列出，每条包含：
   - **定位与证据**：文件与行号 + 体量/返工/耗时证据
   - **为何过度**：它在防什么极低概率假设，或哪里重复建设
   - **瘦身方案与残余风险**：具体怎么简化/删除 + 删后最坏情况和现有兜底
5. **【C. 暂不动 / 继续观察】**：按编号 `C1, C2...` 列出，写清为什么先保留，以及以后出现什么量化信号再重审。
6. **【下一步】**：让审核人直接按编号拍板（例如“先落地 A1 + B1”）；说明拍板后将从 `origin/main` 新建独立 worktree 执行改动并跑通 `sh ./scripts/run-checks.sh`，不会触碰生产目录。

---

## 写报告时的反模式提醒

- **不要为了凑数硬填三栏**：某个模块如果真的没有可靠性缺口，或没有明显过度工程化，直接写“本轮未发现值得动刀的高置信项”即可；硬凑凑数建议本身就是过度工程化。
- **不要只喊口号不给方案**：“脚本太长建议重构”没有可操作性；必须指出具体哪一块防御/流程多余、拆掉或改写后少掉什么负担、保留什么核心保障。
- **不要遗漏 `Not run` 边界**：如果本次没跑 `gh` 远端日志查询，或只抽查了部分模块，必须在报告里如实标明未覆盖范围。
