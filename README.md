<img src="assets/brand/goaltree-banner.png" alt="GoalTree">

[![Release](https://img.shields.io/github/v/release/JunyangLian/GoalTree?style=flat-square&label=release)](https://github.com/JunyangLian/GoalTree/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=flat-square)](pyproject.toml)
[![Portable](https://img.shields.io/badge/portable-Windows%2010%2F11-lightgrey?style=flat-square)](https://github.com/JunyangLian/GoalTree/releases/latest)

**简体中文** · [English](#english)

## 简体中文

**GoalTree 是一个本地优先、可验证的 Agent-to-Workflow 编译与安全执行工作台：让强模型 Agent 承担 0→1 探索、零代码编译、动态目标演化与异常兜底；让确定性沙箱代码 + 7B 小模型 + L1–L4 关键过程审计承担 1→N 规模化交付。**

### 为什么需要 Agent，而不是人工写死 Workflow？

对于高频重复工作（售后审核、费用报销、工单流转、材料归档），线上执行期本身就应该跑确定性代码与廉价小模型；**Agent 的真正价值在三个写死 Workflow 无法覆盖的节点**：

| 三大工程支柱 | 核心模块 | 解决的痛点与机制 |
| --- | --- | --- |
| **1. 0→1 零硬编码自主编译** | [`workflow_compiler.py`](pico/workflow_compiler.py)<br>[`workflow_sandbox.py`](pico/workflow_sandbox.py) | 面对全新业务族，仅凭政策文本 + 1–2 个示范，Teacher Agent 自主合成 AST 白名单审计的 `pipeline.py` + `extract_contract` + `audit_policy`；冻结前强制用**真实小模型**跑通回放准入（禁用假抽取器）。 |
| **2. 中途换 Goal 与三层权责升级** | [`goal_orchestrator.py`](pico/goal_orchestrator.py)<br>[`goals.py`](pico/goals.py) | 严格隔离 **`User ↔ Teacher Only`**：用户仅与 Teacher 对话，小模型在后台连续跑增量且**永不直接打扰用户**（`student_direct_user_contacts = 0`）；明确需求变更由 Teacher 热升级 `v1 → v2` 并过“旧规则回归 + 新规”双准入，仅在规则歧义或有限轮自愈失败时升级问用户。 |
| **3. 运行期静默错拦截与安全宿主** | [`compiled_runner.py`](pico/compiled_runner.py)<br>[`agent_loop.py`](pico/agent_loop.py)<br>[`web.py`](pico/web.py) | 落地 **L1（Schema/重键门禁）→ L2（确定性不变量）→ L3（高风险语义复核 + `audit_context` 透传）→ L4（抽检）** 四层门禁与 `pinned_digests` 漂移停机；底层具备 Append-Only KV-Cache 前缀稳定、TOCTOU 写前审批与 SQLite WAL 日志。 |

![GoalTree 工作台：目标、任务树、验收条件与对话](assets/screenshots/goaltree-workbench-20261211.png)

<details>
<summary>展开完整任务树关系图与本地安全宿主架构</summary>

![GoalTree 完整任务树：目标到阶段与任务的关系](assets/screenshots/goaltree-task-map-20261211.png)

```mermaid
flowchart LR
  subgraph Local["本地界面"]
    UI["网页 / 桌面窗口"]
  end
  subgraph Service["本地服务 · 仅 127.0.0.1"]
    API["HTTP · CSRF 与 Origin 校验"]
    RUN["单任务执行器"]
  end
  subgraph Runtime["Agent 运行时"]
    COORD["目标协调会话"]
    TASK["任务独立上下文"]
    CTX["Append-Only KV-Cache 与预算"]
    TOOLS["工具注册 · TOCTOU 审批"]
  end
  subgraph State["本地状态 .pico/"]
    GOALS[("GoalStore · SQLite WAL")]
    RUNS[("运行记录与证据")]
  end
  MODEL["模型服务"]
  PRIV["四档隐私策略与审计"]
  UI --> API --> RUN --> COORD
  COORD -->|"run_task"| TASK
  TASK --> CTX
  CTX --> PRIV
  PRIV -->|"放行"| MODEL
  TASK --> TOOLS
  TOOLS --> GOALS
  TOOLS --> RUNS
  COORD --> GOALS
```

</details>

---

### 核心架构图：从 0→1 编译到三层权责演化

```mermaid
flowchart LR
  U["User (仅与 Teacher 对话)"] <-->|"自然语言提目标 / 澄清歧义"| T["Teacher Agent (探索 · 编译 · 审计 · 热升级)"]
  T -->|"合成 AST 安全 pipeline.py + extract_contract + audit_policy"| G{"真实 Student 回放准入"}
  G -->|"未通过 (内部修复回环)"| T
  G -->|"通过后冻结 v1..vN"| S["Student Worker + 隔离 Python 沙箱 (1→N 连续增量)"]
  S -->|"低风险常规批"| D["原子落盘交付 + 审计证据 (0 打扰)"]
  S -->|"L1 报错 / L2 不变量 / L3 高风险 / 漂移"| T
  T -.->|"仅业务歧义或耗尽重试"| U
```

---

### 真实双模型全量盲测与实弹证据（0 行人写业务代码）

以下所有核心实验均由 **Teacher = Volcengine Ark `deepseek-v4-1-flash-261017`** 与 **Student = SiliconFlow `Qwen/Qwen2.5-7B-Instruct`** 在**零人类编写业务逻辑**的严格盲测条件下实弹跑出：

#### 1. `retail_after_sales_v2` 全量 N = 50 盲测五臂消融对照（vs 常规多 Agent & Skill 复用）

数据集严格隔离 **2 题 `teach` + 8 题 `dev` + 50 题全新盲测 `holdout`**（与历史 v1 订单号零重叠，覆盖 8 类难度分层，含负样本无请求留言）。Phase A 中，Teacher 仅读取 `policy.txt` 与 2 个 `teach` 示范自动编译沙箱 `pipeline.py`；第 1 轮在 `dev` 真小模型回放中被拦（1/8），Teacher 内部自愈至 v2 后 **8/8 通过 `Qwen/Qwen2.5-7B-Instruct` 准入**（编译+准入总开销 `37,831` Token，冻结哈希 `d5c9141b…`）；Arm E 的 `SKILL.md`（6,251 字符）同样严格基于相同 `teach` + `dev` 合成（`13,366` Token，0 接触盲测）。

在严禁调参接触的 **50 题盲测 `holdout`** 上，所有基线均配置**隔离 Python REPL、5× 退避重试、无预算截断上限（`max_steps=15`）**，全程 **0 API 报错**：

| 实验组（N = 50 盲测，0 行人写售后逻辑） | 架构与验证目的 | 严格通过 | 95% Wilson CI | 平均分 | 误批 | 总 Token | P50 延迟 | 配对检验（McNemar） |
| --- | --- | :---: | :---: | ---: | ---: | ---: | ---: | --- |
| **Arm A：小模型 ReAct** | `Qwen2.5-7B` + Python 裸基线 | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,151,113 | 363.9 s | 37 题耗尽 15 步 |
| **Arm E：Teacher `SKILL.md` + 小模型** | 剥离自然语言 SOP 复用价值 | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,939,025 | 582.1 s | 40 题耗尽 15 步（[Skill](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-synthesized-retail-v2-skill.md)） |
| **Arm B：强模型 ReAct** | `deepseek-v4-1-flash` 单兵上限 | **47 / 50 (94.0%)** | `[83.8%, 97.9%]` | **98.75** | **0** | 677,244 | 17.5 s | 0 撞上限（vs A `p < 1e-13`） |
| **Arm C：Supervisor + Worker 多 Agent** | 强模型监督 + 7B Worker（无编译） | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | 96.00 | **0** | 1,665,029 | 196.1 s | 463 次调用（255 监督 + 208 工人） |
| **Arm F（G2）：GoalTree 编译流** | 一次编译 + 7B 窄抽取（**核心对比**） | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | **99.25** | **0** | **35,845** | **1.7 s** | vs E/A：`48:0` (**`p < 1e-14`**)<br>vs B：`3:2` (`p=1.00`) · vs C：`2:2` (`p=1.00`) |
| **Arm F（G3）：GoalTree + L2/L3 审计** | 叠加确定性不变量 + 语义复核 | **45 / 50 (90.0%)** | `[78.6%, 95.7%]` | **94.75** | 3 | **53,053** | **4.0 s** | vs E/A：`45:0` (**`p < 1e-13`**)<br>vs C：`2:5` (`p=0.453`) |
| **S1-G2 / S1-G3：注入 25% 静默错** | 验证合法格式语义错抗性 | 37 / 36 | `[60.5%, 84.1%]` | 85.0 / 84.2 | 5 / 7 | 35.9k / 56.4k | 1.8 s / 4.6 s | — |

- **核心科学发现**：
  - **剥离代码编译的独立价值（Arm E `0%` → Arm F `96%`, `p < 1e-14`）**：哪怕给 `Qwen2.5-7B` 注入 Teacher 提炼的 6,251 字符详尽 `SKILL.md` 与 Python 辅助片段（Arm E），小模型在多步开放式 ReAct 中仍因上下文膨胀与工具参数控制失稳而 `0/50` 失败（P50 飙升至 `582.1 s`）。只有把确定性逻辑**编译成 AST 沙箱代码**、把小模型压缩到**单步结构化抽取（Arm F）**，才能彻底解锁小模型 `96.0%` 的可用性。
  - **对比常规 Supervisor-Worker 多 Agent（Arm C vs Arm F）**：强模型 Supervisor + 小模型 Worker 每题现场协调（Arm C）确实能拿到相同的 `48/50 (96.0%)`，但**每道题都要支付 33,301 Token 与 196.1 秒的运行时多 Agent 协调税（总计 463 次模型调用，且边际成本永不下降）**；GoalTree（Arm F-G2）在同等 **96.0%** 准确率下 **运行时 Token 降低 97.8%（46.5× 压缩）**、**P50 延迟加快 99.1%（113× 加速）**，即使摊入 Phase A 全部 `37,831` 编译+准入开销，**第 2 道题（1.16 题）即已回本**（对比 Arm B 单强模型为 **2.95 题**回本）。
- **诚实短板剖析与框架反哺**：Arm 4 在 `v2_hold_noisy_01` 与 S1 中纠回了真实及注入错误，但在 4 道客户未明写数量（按政策取整行数量）的 `highval` 题上发生了 **False Override**（轻量审计器只见 `source_text` 未见订单行 `line.quantity`）。我们原样保留盲测首轮报告不做针对性刷分，同时在框架层为 `compiled_runner.py` / `workflow_compiler.py` 补充了通用结构化参考上下文透传 `audit_context` 与 `audit_policy.context_files`。

#### 2. 跨领域零代码编译（`corporate_expense_audit`）与 4 阶段中途换 Goal 实弹

GoalTree 源码中不含任何企业报销逻辑，以下两项均从 0 实弹验证：

- **全新业务族实时编译与 L3 拦截**：Teacher 从 1 个示范编译出 `4,169` 字符 AST 安全沙箱脚本，经 `Qwen/Qwen2.5-7B-Instruct` **3/3 通过准入**；注入 `950 → 600` 合法格式静默低报后，G2 误批准 `approve 600`，**G3 实时 L3 审计当场纠偏回 `950` 并重算为 `reject / exceeds_cap`**。
- **中途换 Goal + 严格三层权责升级（`GoalOrchestrator`，总开销 Teacher `13` 次 `24,701` Token + Student `15` 次 `4,846` Token，`student_direct_user_contacts = 0`）**：

| 阶段 | 触发事件与策略演化 | 路由层级 & 实弹结果 | User 被打扰 |
| --- | --- | --- | :---: |
| **Phase 1（`v1` + 批 1–2）** | 初始类目限额（meal 300 / hotel 800 / rail 1200）；Round 1 准入 `0/2` 后由内部修复至 Round 2 `2/2` | `batch_1` & `batch_2` 均走 `student_autonomous`（100% 精准） | **0** |
| **Phase 2（`v1 → v2` + 批 3）** | 增量中途新增 `risk_tier`、`cost_center` 抽取及 `>500` 缺省 `hold` 规则，要求旧规则 0 退化 | 1 轮热演化 + **3/3 旧规则回归与新规双准入**，`batch_3` 走 `student_autonomous` | **0** |
| **Phase 3（批 4 静默错）** | 在 `Hotel stay 950 CNY, CC-300` 注入合法格式 `950 → 600` 低报 | L3 触发 `student_to_teacher` 并 `OVERRIDE` 回 `950 / reject / exceeds_cap` | **0** |
| **Phase 4（模糊规则 → `v3`）** | 发送未定阈值与识别信号的“VIP 放宽酒店限额”；用户澄清 `VIP=1200` 后再切流 | Teacher 拒猜保持 `v2` 在线并触发 `teacher_to_user`（3 条澄清问题）；`v3` **3/3 准入**，批 5 通过 VIP `1100` / 拒绝非 VIP `920` | **1** |

- **历史回归分离声明**：早期 v1 12 题集修复（`12 → 0` 升级、Token `8,718 → 3,561`）已归类为输出协议归一化排障案例（[售后排障案例](docs/case-study-retail-after-sales.md)），不与盲测混算。
- **全套原始逐题证据（GoalTree-Benchmark）**：[live-v2-teacher-compiled-50cases.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json) · [teacher-compiled-retail-v2-spec.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json) · [live-unseen-family-compilation.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json) · [live-goal-change-3tier.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json)

---

### 快速开始与零 Key 一键演示

#### 方式一：Windows 便携版
从 [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) 下载 `GoalTree-windows-x64.zip`（[直接下载](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip)，约 55 MB），解压后双击 `GoalTree.exe`（内嵌 WebView2，无需安装 Python）。密钥保存在 `%LOCALAPPDATA%\GoalTree\models.json`。

#### 方式二：从源码运行（Python 3.10+，核心零第三方依赖）
```sh
git clone https://github.com/JunyangLian/GoalTree.git
cd GoalTree
python -X utf8 -m goaltree.web --cwd path/to/workspace --port 8765 --open
```

模型环境变量模板见 [`.env.example`](.env.example) 与 [工作台文档](docs/local-web-workbench.md)，支持标准 OpenAI `chat_completions`、Anthropic 兼容端点及本地 Ollama。

#### 离线交互演示（无需 API Key）
```sh
# 1. 目标任务树规划、逐项审批与真实验证门禁
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# 2. 售后示范 -> 规则准入拦截与发布 -> 小模型复用
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open

# 3. 零硬编码 compiled_workflow_v1 自动编译 + 真实工作台 L3 静默错纠偏（支持 --check 一键自检）
python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open
python -X utf8 scripts/run_compiled_workflow_demo.py --check
```

*注：以上离线演示使用脚本化夹具驱动真实工具与审批边界，不代表模型自身智能。*

---

### 核心工程细节

| 能力维度 | 实现要点 |
| --- | --- |
| **通用原生底座与 KV-Cache** | 标准 `chat_completions` 原生 Tool Calling（不绑定特定厂商）；消息前缀严格 Append-Only、运行时状态与步数倒计时置尾以保障 KV-Cache 命中；UTF-8 无转义字节计数；滑动窗口拦截 `A→B→A→B` 交替死循环。 |
| **写前日志与 TOCTOU 审批** | 高风险写文件/Shell 逐项审批写入 SQLite WAL `OperationJournal`，校验 `arguments_hash` 与 `before_hash` 防止审批后篡改；`--verify-command` 要求最后一次修改后真实退出码为 0。 |
| **目标树与断点恢复** | 协调器只维护任务树与 `spec_version`，写改全部落入独立任务上下文；重启后结合进程存活检测清理失效审批，绝不自动重放副作用。 |
| **数据分级与扩展边界** | `public` / `general` / `sensitive` / `core` 四档发送前拦截与 SSRF IP-Pinned 传输；技能按需加载并校验冻结哈希，远程 MCP 默认关闭且严格只读。 |

设计文档：[多目标规划与执行架构](docs/goaltree.md) · [上下文分层](docs/context-layers.md) · [隐私边界](docs/privacy-boundary.md) · [扩展说明](docs/extensions.md)

---

### 项目结构与全量测试

```text
GoalTree/
├── pico/                    # Agent 运行时、编译工作流引擎与本地工作台
│   ├── agent_loop.py        # 原生工具循环、预算与交替循环拦截
│   ├── native_context.py    # Append-Only 前缀 + 置尾动态状态（KV-Cache 稳定）
│   ├── workflow_sandbox.py  # AST 白名单静态校验 + 隔离 Python 子进程沙箱
│   ├── workflow_compiler.py # 领域无关 Teacher 编译器、真实小模型准入与漂移修复
│   ├── compiled_runner.py   # L1–L4 语义审计执行器（含 audit_context 透传）
│   ├── goal_orchestrator.py # User↔Teacher↔Student 三层编排与 v1→v2→v3 热演化
│   ├── goals.py / runtime.py / workbench.py / web.py
│   └── *_flow.py            # 10 个既有确定性对照流程（Legacy Reference）
├── goaltree/                # CLI / Web / 桌面入口
├── scripts/                 # 离线演示与验收脚本
├── docs/                    # 架构设计、工程排障记录与重塑方案
└── tests/                   # 128 个 pytest 文件 + 8 个前端行为测试文件
```

```sh
python -X utf8 -m pytest -q
node --test "tests/*.test.cjs"
```

仓库包含 **128 个 pytest 文件**和 **8 个前端测试文件（71 项测试）**；便携版打包与验收记录见 [portable-acceptance.json](docs/portable-acceptance.json)。

### 已知边界、参与贡献与来源声明

- **已知边界**：定位为本地单用户工作台（无多用户队列）；通用 host 路径无容器级隔离（生产多租户可将 [`workflow_sandbox.py`](pico/workflow_sandbox.py) 替换为 Firecracker/Docker + seccomp）；单工作区上限 32 目标 / 500 任务 / 50 层；隐私模块为策略门禁而非通用语义审计；便携版不捆绑 Python。
- **参与贡献**：提交前请运行 `pytest` 与 `node --test "tests/*.test.cjs"`，切勿提交 `.env`、API Key 或 `.pico/` 状态，问题反馈请走 [Issues](https://github.com/JunyangLian/GoalTree/issues)。
- **许可与来源**：仓库当前**无根目录 LICENSE 文件**，Agent Harness 基础底座源自 [Pico](https://gitee.com/htxoffical/pico)（未附带独立开源协议，见 [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)）；内置技能包含对 [Superpowers](https://github.com/obra/superpowers)（MIT）的精简中文适配；评测集见 [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)。

---

## English

[简体中文](#简体中文) · **English**

**GoalTree is a local-first, verifiable Agent-to-Workflow compilation and safe execution workbench: a general Agent handles 0→1 exploration, zero-hardcode compilation, mid-flight goal evolution, and exception escalation, while deterministic sandboxed code + a small model + L1–L4 risk-gated semantic audits handle 1→N execution.**

### Why an Agent Instead of Hand-Coded Workflows?

| Engineering Pillar | Core Modules | What It Solves |
| --- | --- | --- |
| **1. 0→1 Zero-Code Compilation** | [`workflow_compiler.py`](pico/workflow_compiler.py), [`workflow_sandbox.py`](pico/workflow_sandbox.py) | Given a policy + 1–2 demos on an unseen family, the Teacher Agent compiles an AST-allowlisted `pipeline.py` + `extract_contract` + `audit_policy` and must pass **real small-model replay admission** before freezing. |
| **2. Mid-Flight Goal Evolution & 3-Tier Escalation** | [`goal_orchestrator.py`](pico/goal_orchestrator.py), [`goals.py`](pico/goals.py) | Enforces **User ↔ Teacher Only**: the Student runs incremental batches autonomously (`student_direct_user_contacts = 0`); concrete mid-flight schema/policy changes evolve `v1 → v2` through dual regression+new admission inside `Student → Teacher`, escalating `Teacher → User` only on genuine business ambiguity or bounded retry exhaustion. |
| **3. Silent-Error Defense & Safe Host Boundary** | [`compiled_runner.py`](pico/compiled_runner.py), [`agent_loop.py`](pico/agent_loop.py), [`web.py`](pico/web.py) | L1 protocol/duplicate-key gate → L2 deterministic invariants → L3 high-risk semantic verification (with `audit_context` reference facts) → L4 sampled drift checks + `pinned_digests` halt, backed by KV-cache prefix-stable native tool calling, TOCTOU approvals, and SQLite WAL `OperationJournal`. |

### Live Dual-Model Evidence (Zero Human Business Code)

Evaluated with **Teacher = Volcengine Ark `deepseek-v4-1-flash-261017`** and **Student = SiliconFlow `Qwen/Qwen2.5-7B-Instruct`**:

1. **`retail_after_sales_v2` Full N = 50 Blind Holdout 5-Arm Ablation (vs. Multi-Agent & Skill Reuse)** (2 `teach` + 8 `dev` + 50 isolated blind `holdout`, zero order-ID overlap with v1; Phase A compiled & auto-repaired to **8/8 real `Qwen2.5-7B` dev admission** in `37,831` total tokens; Arm E's 6,251-char [`SKILL.md`](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-synthesized-retail-v2-skill.md) was distilled from the exact same `teach + dev` examples in `13,366` tokens with zero holdout visibility; all arms used isolated Python REPL, 5× retry, uncapped `max_steps=15`, zero API errors):

| Arm (N = 50 blind holdout, 0 human business code) | Architecture & Purpose | Strict Pass | 95% Wilson CI | Mean Grade | False Approvals | Total Tokens | P50 Latency | Paired McNemar |
| --- | --- | :---: | :---: | ---: | ---: | ---: | ---: | --- |
| **Arm A: Student ReAct** | `Qwen2.5-7B` + Python floor | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,151,113 | 363.9 s | 37 hit 15-step cap |
| **Arm E: Teacher `SKILL.md` + Student** | Natural-language SOP baseline | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,939,025 | 582.1 s | 40 hit 15-step cap |
| **Arm B: Teacher ReAct** | `deepseek-v4-1-flash` ceiling | **47 / 50 (94.0%)** | `[83.8%, 97.9%]` | **98.75** | **0** | 677,244 | 17.5 s | 0 cap hits (vs A `p < 1e-13`) |
| **Arm C: Supervisor + Worker Multi-Agent** | Strong Supervisor + 7B Worker (no compile) | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | 96.00 | **0** | 1,665,029 | 196.1 s | 463 calls (255 sup + 208 wrk) |
| **Arm F (`G2`): GoalTree Compiled** | Compile-once + narrow 7B extraction | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | **99.25** | **0** | **35,845** | **1.7 s** | vs E/A: `48:0` (**`p < 1e-14`**)<br>vs B: `3:2` (`p=1.00`) · vs C: `2:2` (`p=1.00`) |
| **Arm F (`G3`): GoalTree + L2/L3 Audit** | Compiled + invariant & semantic audit | **45 / 50 (90.0%)** | `[78.6%, 95.7%]` | **94.75** | 3 | **53,053** | **4.0 s** | vs E/A: `45:0` (**`p < 1e-13`**)<br>vs C: `2:5` (`p=0.453`) |
| **S1-G2 / S1-G3: 25% Injected Silent Errors** | Schema-valid corruption stress test | 37 / 36 | `[60.5%, 84.1%]` | 85.0 / 84.2 | 5 / 7 | 35.9k / 56.4k | 1.8 s / 4.6 s | — |

- **Takeaways**:
  - **Why compiling to code beats `SKILL.md` alone (`E → F: 0% → 96%`, `p < 1e-14`)**: Even with a 6,251-char Teacher-written `SKILL.md` containing exact rules and Python snippets (Arm E), `Qwen2.5-7B` remained bottlenecked at open-ended multi-turn ReAct execution (`0/50`, P50 `582.1 s`). Compiling deterministic logic into an AST-sandboxed script and restricting the Student to single-turn slot extraction (`Arm F`) solves the reliability bottleneck completely.
  - **Compiled Reuse vs. Conventional Multi-Agent (`Arm C vs. Arm F`)**: Supervisor+Worker orchestration (Arm C) matches GoalTree's **96.0%** (`48/50`) accuracy, but pays **33,301 tokens and 196.1 s of unamortized multi-agent coordination per case forever**. GoalTree (`Arm F-G2`) achieves the exact same accuracy with **97.8% fewer runtime tokens (46.5×)**, **99.1% lower P50 latency (113× faster)**, and breaks even at **1.16 cases vs. Arm C** (and **2.95 cases vs. Arm B**), even including all `37,831` Phase A compilation + dev admission tokens.
- **Honest Failure Analysis & Framework Fix**: Arm 4 caught live and injected silent corruptions, while producing 4 false overrides on `highval` cases with implicit full-line quantities because the lightweight auditor saw only `source_text` without matched `line.quantity`. We preserved the untouched 50-case blind report and upgraded `compiled_runner.py` / `workflow_compiler.py` with generic `audit_context` and `context_files` pass-through.

2. **Cross-Domain Zero-Code Compilation (`corporate_expense_audit`) & 4-Phase Live Goal Evolution (`v1 → v2 → v3`)**:
   - Unseen `corporate_expense_audit` compilation passed **3/3 real `Qwen2.5-7B` admission** and live L3 audit overrode an injected `950 → 600` silent under-report (`approve 600 → reject 950 / exceeds_cap`).
   - Full 4-phase live run via `GoalOrchestrator` (`13` Teacher calls / `24,701` tokens + `15` Student calls / `4,846` tokens, **`student_direct_user_contacts = 0`**): Phase 1 self-repaired `v1` Round 2 `2/2` and ran Batch 1–2 as `student_autonomous`; Phase 2 evolved `v1 → v2` (`risk_tier` + `cost_center`) passing `3/3` regression+new admission with `0` user interrupts; Phase 3 caught an injected `950 → 600` error in Batch 4 via `student_to_teacher` (`0` user interrupts); Phase 4 paused an underspecified VIP prompt via `teacher_to_user` (the single `user_interrupts = 1`), kept `v2` intact, and activated `v3` (`3/3` admitted) after clarification.
   - Evidence JSONs: [live-v2-teacher-compiled-50cases.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json) · [teacher-compiled-retail-v2-spec.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json) · [live-unseen-family-compilation.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json) · [live-goal-change-3tier.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json) · [v1 debugging case study](docs/case-study-retail-after-sales.md).

### Quick Start & Tests

- **Portable Windows build**: download `GoalTree-windows-x64.zip` from [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) ([direct link](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip), ~55 MB) and launch `GoalTree.exe`.
- **From source (Python 3.10+, zero third-party runtime dependencies)**: `python -X utf8 -m goaltree.web --cwd path/to/workspace --port 8765 --open` (model config via [`.env.example`](.env.example), see [workbench guide](docs/local-web-workbench.md)).
- **Offline interactive demos (no API key)**:
  - `python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open` — goal tree, per-action approval, real verify command.
  - `python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open` — demonstration, admission block, publication, batch reuse.
  - `python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open` (or `--check` headless) — unseen `corporate_expense_audit` `compiled_workflow_v1` compilation + Workbench L3 silent-error override.
- **Verification**: `python -X utf8 -m pytest -q` (**128** pytest files) and `node --test "tests/*.test.cjs"` (**8** frontend test files, **71** tests). Portable acceptance: [portable-acceptance.json](docs/portable-acceptance.json).

### Known Limits, License & Provenance

- **Known limits**: local single-user workbench (no multi-tenant queue); host paths without AppContainer have no OS container sandbox (production deployments should back `workflow_sandbox.py` with Docker/Firecracker + seccomp); 32 goals / 500 tasks / 50 levels per workspace; portable build relies on system `PATH` for custom Python verify commands.
- **License & provenance**: **no root LICENSE file** is added; the core harness originates from [Pico](https://gitee.com/htxoffical/pico) (see [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)), bundled skills include a trimmed adaptation of [Superpowers](https://github.com/obra/superpowers) (MIT), and benchmarks live in [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark).
