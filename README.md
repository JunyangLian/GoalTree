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
| **1. 0→1 零硬编码自主编译** | [`workflow_compiler.py`](kernel/workflow_compiler.py)<br>[`workflow_sandbox.py`](kernel/workflow_sandbox.py) | 面对全新业务族，仅凭政策文本 + 1–2 个示范，Teacher Agent 自主合成 AST 白名单审计的 `pipeline.py` + `extract_contract` + `audit_policy`；冻结前强制用**真实小模型**跑通回放准入（禁用假抽取器）。 |
| **2. 中途换 Goal 与三层权责升级** | [`goal_orchestrator.py`](kernel/goal_orchestrator.py)<br>[`goals.py`](kernel/goals.py) | 严格隔离 **`User ↔ Teacher Only`**：用户仅与 Teacher 对话，小模型在后台连续跑增量且**永不直接打扰用户**（`student_direct_user_contacts = 0`）；明确需求变更由 Teacher 热升级 `v1 → v2` 并过“旧规则回归 + 新规”双准入，仅在规则歧义或有限轮自愈失败时升级问用户。 |
| **3. 运行期静默错拦截与安全宿主** | [`compiled_runner.py`](kernel/compiled_runner.py)<br>[`agent_loop.py`](kernel/agent_loop.py)<br>[`web.py`](kernel/web.py) | 落地 **L1（Schema/重键门禁）→ L2（确定性不变量）→ L3（高风险语义复核 + `audit_context` 透传）→ L4（抽检）** 四层门禁与 `pinned_digests` 漂移停机；底层具备 Append-Only KV-Cache 前缀稳定、TOCTOU 写前审批与 SQLite WAL 日志。 |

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
  subgraph State["本地状态 .kernel/"]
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

#### 1. `retail_after_sales_v2` 全量 N = 50 盲测七臂消融对照（vs 纯代码、单步 7B、多 Agent & Skill 复用）

数据集严格隔离 **2 题 `teach` + 8 题 `dev` + 50 题全新盲测 `holdout`**（与历史 v1 订单号零重叠，覆盖 8 类难度分层）。Phase A 中，所有基线与 GoalTree 严格只能使用同源 `2 teach + 8 dev`（对 50 题盲测零可见），全程 **0 API 报错**：

| 实验组（N = 50 盲测，0 行人写售后逻辑） | 架构与验证目的 | 严格通过 | 95% Wilson CI | 平均分 | 误批 | 总 Token | P50 延迟 | 配对检验（McNemar） / 关键诊断 |
| --- | --- | :---: | :---: | ---: | ---: | ---: | ---: | --- |
| **Arm A：小模型 ReAct** | `Qwen2.5-7B` + Python 裸基线 | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,151,113 | 363.9 s | 37 题耗尽 15 步 |
| **Arm E：Teacher `SKILL.md` + 小模型** | 剥离自然语言 SOP 复用价值 | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,939,025 | 582.1 s | 40 题耗尽 15 步（[Skill](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-synthesized-retail-v2-skill.md)） |
| **Arm H：7B 单次结构化决策** | 无 ReAct、无沙箱，纯比计算卸载 | 4 / 50 (8.0%) | `[3.2%, 18.8%]` | 14.75 | 0 | 142,606 | 3.4 s | 35 例深层 JSON 语法错；12 例有效非空仅过 **1/12** |
| **Arm D：纯确定性编译代码** | 0 运行期 LLM，验证小模型语义抽取必要性 | 26 / 50 (52.0%) | `[38.5%, 65.2%]` | 59.65 | 4 | **0**（运行期） | **0.15 s** | 简单层 83–100%，**3 个语义歧义层 0/19 (0.0%)** |
| **Arm B：强模型 ReAct** | `deepseek-v4-1-flash` 单兵上限 | **47 / 50 (94.0%)** | `[83.8%, 97.9%]` | **98.75** | **0** | 677,244 | 17.5 s | 0 撞上限 |
| **Arm C：Supervisor + Worker 多 Agent** | 强模型监督 + 7B Worker（无编译） | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | 96.00 | **0** | 1,665,029 | 196.1 s | 463 次调用（255 监督 + 208 工人） |
| **Arm F（G2）：GoalTree 编译流** | 一次编译 + 7B 窄抽取（**核心对比**） | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | **99.25** | **0** | **35,845** | **1.7 s** | vs A/E：`48:0` (`p<1e-14`) · vs H：`44:0` (`p<1e-13`)<br>vs D：`22:0` (**`p<1e-6`**) · vs B/C：`p=1.00` |
| **Arm F（G3）：GoalTree + L2/L3 审计** | 叠加确定性不变量 + 语义复核 | **45 / 50 (90.0%)** | `[78.6%, 95.7%]` | **94.75** | 3 | **53,053** | **4.0 s** | vs E/A：`45:0` (`p<1e-13`) · vs C：`2:5` (`p=0.453`) |
| **S1-G2 / S1-G3：注入 25% 静默错** | 验证合法格式语义错抗性 | 37 / 36 | `[60.5%, 84.1%]` | 85.0 / 84.2 | 5 / 7 | 35.9k / 56.4k | 1.8 s / 4.6 s | — |

- **核心科学发现**：
  - **为什么需要运行期小模型，不能全改成确定性代码（Arm D `52%` → Arm F `96%`, `p < 1e-6`）**：Arm D（Teacher 编译纯 Python，0 LLM 调用，71.9k 编译开销）在规范单意图层表现优秀（`standard 9/10`, `boundary 5/6`, `highval 5/6`, `negative 3/3`），但在需要代词消解、同形 SKU 区分与混合意图剥离的三大分层（`sibling_sku_partial 0/8`、`multi_item_mixed 0/8`、`noisy_distractor_thread 0/3`）**全线归零至 `0/19`**；而 Arm F-G2 靠小模型单步窄抽取在这 19 题拿到 **`18/19 (94.7%)`**。
  - **拆解小模型从 `0% → 96%` 的收益来源（E → H → F）**：去掉 ReAct 改成单轮直接 JSON（Arm H）只把 7B 拉到 `8.0%`（35 例深层嵌套丢括号，且 12 例语法合格的非空单据也仅对 `1/12`）；真正把 7B 推至 `96.0%`（`44:0, p < 1e-13`）的是**神经-符号解耦（确定性规则与算账全进沙箱，7B 只输出窄 JSON）**。
  - **对比常规 Supervisor-Worker 多 Agent（Arm C vs Arm F）**：Arm C 同达 `96.0%`，但每题永远消耗 **33,301 Token / 196.1 s**；GoalTree **运行时 Token 降 97.8%（46.5×）、P50 快 113×，含全部 `37,831` 编译+准入开销后 1.16 题即回本**（vs Arm B 为 **2.95 题**回本）。
- **独立留出审计闭环与宿主权限约束（`G2` 默认 vs 实验性 `G3+ Guarded`）**：针对初测中 G3 缺 `line.quantity` 导致 4 例 `highval` 误覆写的问题，更新 [`workflow_compiler.py`](kernel/workflow_compiler.py) 推荐生成 `audit_context` + `context_files`，并在零重叠 `v3_audit` 28 题独立留出集验证（Spec B 仅从 `v2` `2 teach + 8 dev` 编译 `23,915` Token、Round 1 `8/8` 准入）：原目标 `implicit` 与 `multi_item` 误改 **9 → 0 清零**（S1 `18/28 → 22/28`），同时暴露出对显式 `invalid_quantity` 的 4 处过度钳位误改（`Clean 23/28, FA 4`，[v3 上下文报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v3-audit-context-ablation.json)）。据此在 [`compiled_runner.py`](kernel/compiled_runner.py) 增设 **5 条宿主权限边界**（明示事实禁改、违规请求交规则引擎持留、仅允许默认值补全/冲突纠正/无关剔除、金额决策全由沙箱重算、越权覆写由宿主拦截 `OVERRIDE_BLOCKED_BY_HOST`），定位为 **`G2` 默认执行、`G3+ Guarded` 保留为实验性审计能力**：`v3` 回归 Clean **`27/28 (96.4%, FA 0, 0 误改)`**、S1 **`24/28 (85.7%, FA 2)`**；全新 20 题盲测 `v4_guardrail` 下 Clean `19/20 vs 19/20`（`0` 退化）、S1 **`11/20 (55.0%, FA 6) → 19/20 (95.0%, FA 0, 8/8 纠回, p = 0.0078)`**（[v4 约束验证报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v4-audit-guardrail-validation.json)）。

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

#### 方式一：Windows 便携版（Windows 10/11 x64 + Microsoft Edge WebView2 Runtime）
从 [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) 下载 `GoalTree-windows-x64.zip`（[直接下载](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip)，大小见 Release 说明），完整解压到普通文件夹（不要在 ZIP 预览里直接运行），双击 `GoalTree.exe`。无需安装 Python；WebView2 Runtime 为 Windows 11 自带，旧版 Windows 可从微软官方安装。密钥只保存在本机 `%LOCALAPPDATA%\GoalTree\models.json`（或沿用 `.env` 环境变量引用），不写入仓库。

**桌面版「重复任务」入口（无需 API Key）**：双击 `GoalTree.exe` 后，点击左侧「重复任务」→「离线体验」。离线体验使用 `RetailDemoClient` 与内置 `DEMO_INPUTS` / `NEW_INPUTS` 创建独立临时工作区和独立模型池，仅发送公开样例并生成本地审核草案（模拟回复 · 仅生成本地审核草案），不会读取私人订单、覆盖真实工作区或发起外部请求；可切换订单 `700001` 的「蓝杯未指定行号 / 补上 order_line_no=2」两种条件、重新开始（只清理本次演示创建的文件）或退出演示。也可用 `GoalTree.exe --retail-demo` 直接进入离线体验。

**真实 Teacher / Student 切换**：在「模型设置」的模型池中添加/编辑兼容模型（OpenAI-compatible / Anthropic-compatible / Ollama；端点、协议、模型 ID、允许角色、数据范围、上下文、单价、密钥或 `key_ref` 环境变量引用），分别绑定 Teacher 与 Student；「重复任务 → 我的工作区」可查看部署/指纹/能力状态，生成候选、查看基线与候选差异、手动发布、选择已发布版本与工作区内的输入目录并审批写入。只切换 Student 时旧教学/守卫资产按新部署复验，不误用；切回或回滚后恢复匹配部署的有效资产；运行中的任务保持启动快照。当前离线体验与桌面测试使用本地模拟/模拟服务，不连接真实退款或支付系统。

![重复任务：教师规则导致同 SKU 误暂缓，发布被拦截](assets/screenshots/m5-repeat-hub-blocked-20261218.png)

![重复任务：合规候选手动发布并可选择新版本](assets/screenshots/m5-repeat-hub-published-20261218.png)

![重复任务：离线体验查看公开订单的逐条决定与证据](assets/screenshots/m5-repeat-hub-result-explicit-20261218.png)

**版本变更（2026-12-18 · M5 桌面版）**
- 桌面主入口新增可见的「重复任务」对话框：离线体验与我的工作区双模式，展示当前模式、工作区、模型来源和下一步；在 960×640 最小窗口仍可操作。
- 修复真实工作区教学入口受模拟模式限制的问题：真实教学/候选验收/手动发布/版本选择/工作区输入目录/审批写入/运行详情（实际请求与返回模型、版本与哈希、Student 调用、Teacher 是否介入及原因、耗时、Token、逐条业务决定与证据）均可从界面完成。
- 复用并加固 M4.2/M5 模型池：Teacher/Student 独立绑定与部署来源显示、资产复验与回滚恢复、响应身份/能力/隐私拒绝、密钥引用。
- 验证范围说明：桌面离线验收使用本地模拟服务与公开样例；历史真实样例来自 `docs/M5_CLOSEOUT.md`（题族 `retail_after_sales`，2026-12-18 批次：GLM `glm-5-4-261123` 一轮教学 3 阶段、Flash `deepseek-v4-1-flash-261017` 对公开新订单 `700001` 的两种条件各 1 次首稿、无 Teacher 接管、逐字段核验通过，调用耗时 1,000 / 952 ms）。两者分开报告，不据此宣称普遍教学提升、独立订单成功率或同质量降本。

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
├── kernel/                    # Agent 运行时、编译工作流引擎与本地工作台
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

仓库包含 **145 个 pytest 文件**和 **9 个前端测试文件（74 项测试）**；便携版打包与验收记录见 [portable-acceptance.json](docs/portable-acceptance.json) 与桌面版截图。

### 已知边界、参与贡献与来源声明

- **已知边界**：定位为本地单用户工作台（无多用户队列）；通用 host 路径无容器级隔离（生产多租户可将 [`workflow_sandbox.py`](kernel/workflow_sandbox.py) 替换为 Firecracker/Docker + seccomp）；单工作区上限 32 目标 / 500 任务 / 50 层；隐私模块为策略门禁而非通用语义审计；便携版不捆绑 Python。
- **参与贡献**：提交前请运行 `pytest` 与 `node --test "tests/*.test.cjs"`，切勿提交 `.env`、API Key 或 `.kernel/` 状态，问题反馈请走 [Issues](https://github.com/JunyangLian/GoalTree/issues)。
- **许可与来源**：仓库当前**无根目录 LICENSE 文件**，Agent Harness 基础底座源自 [Pico](https://gitee.com/htxoffical/pico)（未附带独立开源协议，见 [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)）；内置技能包含对 [Superpowers](https://github.com/obra/superpowers)（MIT）的精简中文适配；评测集见 [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)。

---

## English

[简体中文](#简体中文) · **English**

**GoalTree is a local-first, verifiable Agent-to-Workflow compilation and safe execution workbench: a general Agent handles 0→1 exploration, zero-hardcode compilation, mid-flight goal evolution, and exception escalation, while deterministic sandboxed code + a small model + L1–L4 risk-gated semantic audits handle 1→N execution.**

### Why an Agent Instead of Hand-Coded Workflows?

| Engineering Pillar | Core Modules | What It Solves |
| --- | --- | --- |
| **1. 0→1 Zero-Code Compilation** | [`workflow_compiler.py`](kernel/workflow_compiler.py), [`workflow_sandbox.py`](kernel/workflow_sandbox.py) | Given a policy + 1–2 demos on an unseen family, the Teacher Agent compiles an AST-allowlisted `pipeline.py` + `extract_contract` + `audit_policy` and must pass **real small-model replay admission** before freezing. |
| **2. Mid-Flight Goal Evolution & 3-Tier Escalation** | [`goal_orchestrator.py`](kernel/goal_orchestrator.py), [`goals.py`](kernel/goals.py) | Enforces **User ↔ Teacher Only**: the Student runs incremental batches autonomously (`student_direct_user_contacts = 0`); concrete mid-flight schema/policy changes evolve `v1 → v2` through dual regression+new admission inside `Student → Teacher`, escalating `Teacher → User` only on genuine business ambiguity or bounded retry exhaustion. |
| **3. Silent-Error Defense & Safe Host Boundary** | [`compiled_runner.py`](kernel/compiled_runner.py), [`agent_loop.py`](kernel/agent_loop.py), [`web.py`](kernel/web.py) | L1 protocol/duplicate-key gate → L2 deterministic invariants → L3 high-risk semantic verification (with `audit_context` reference facts) → L4 sampled drift checks + `pinned_digests` halt, backed by KV-cache prefix-stable native tool calling, TOCTOU approvals, and SQLite WAL `OperationJournal`. |

### Live Dual-Model Evidence (Zero Human Business Code)

Evaluated with **Teacher = Volcengine Ark `deepseek-v4-1-flash-261017`** and **Student = SiliconFlow `Qwen/Qwen2.5-7B-Instruct`**:

1. **`retail_after_sales_v2` Full N = 50 Blind Holdout 7-Arm Ablation (Mechanism Attribution)** (2 `teach` + 8 `dev` + 50 isolated blind `holdout`, zero order-ID overlap with v1; ALL baselines share identical `2 teach + 8 dev` source visibility, isolated Python REPL where applicable, 5× retry, uncapped `max_steps=15`, zero API errors):

| Arm (N = 50 blind holdout, 0 human business code) | Architecture & Purpose | Strict Pass | 95% Wilson CI | Mean Grade | False Approvals | Total Tokens | P50 Latency | Paired McNemar / Diagnostic |
| --- | --- | :---: | :---: | ---: | ---: | ---: | ---: | --- |
| **Arm A: Student ReAct** | `Qwen2.5-7B` + Python floor | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,151,113 | 363.9 s | 37 hit 15-step cap |
| **Arm E: Teacher `SKILL.md` + Student** | Natural-language SOP baseline | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,939,025 | 582.1 s | 40 hit 15-step cap |
| **Arm H: 7B Single-Shot Structured** | 1 call/case, no ReAct, no Python | 4 / 50 (8.0%) | `[3.2%, 18.8%]` | 14.75 | 0 | 142,606 | 3.4 s | 35 syntax drops; **1/12** valid non-empty JSONs passed |
| **Arm D: Pure Deterministic Compiled** | 0 runtime LLM calls, isolates 7B value | 26 / 50 (52.0%) | `[38.5%, 65.2%]` | 59.65 | 4 | **0** (runtime) | **0.15 s** | 83–100% simple; **0/19 (0.0%)** on 3 ambiguous strata |
| **Arm B: Teacher ReAct** | `deepseek-v4-1-flash` ceiling | **47 / 50 (94.0%)** | `[83.8%, 97.9%]` | **98.75** | **0** | 677,244 | 17.5 s | 0 cap hits |
| **Arm C: Supervisor + Worker Multi-Agent** | Strong Supervisor + 7B Worker | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | 96.00 | **0** | 1,665,029 | 196.1 s | 463 calls (255 sup + 208 wrk) |
| **Arm F (`G2`): GoalTree Compiled** | Compile-once + narrow 7B extraction | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | **99.25** | **0** | **35,845** | **1.7 s** | vs A/E: `48:0` (`p<1e-14`) · vs H: `44:0` (`p<1e-13`)<br>vs D: `22:0` (**`p<1e-6`**) · vs B/C: `p=1.00` |
| **Arm F (`G3`): GoalTree + L2/L3 Audit** | Compiled + invariant & semantic audit | **45 / 50 (90.0%)** | `[78.6%, 95.7%]` | **94.75** | 3 | **53,053** | **4.0 s** | vs E/A: `45:0` (`p<1e-13`) · vs C: `2:5` (`p=0.453`) |
| **S1-G2 / S1-G3: 25% Injected Silent Errors** | Schema-valid corruption stress test | 37 / 36 | `[60.5%, 84.1%]` | 85.0 / 84.2 | 5 / 7 | 35.9k / 56.4k | 1.8 s / 4.6 s | — |

- **Takeaways**:
  - **Why Keep a Small Model at Runtime (`Arm D 52% → Arm F 96%`, `p < 1e-6`)**: Arm D (`0` runtime calls, `71.9k` compile+dev tokens across 4 rounds, `6/8` dev) handles clean single-intent orders (`standard 9/10`, `boundary 5/6`, `highval 5/6`, `negative 3/3`), **but collapses to `0/19 (0.0%)` across all 3 linguistically ambiguous strata (`sibling_sku_partial 0/8`, `multi_item_mixed 0/8`, `noisy_distractor_thread 0/3`)**, where narrow 7B extraction (`Arm F-G2`) scores **`18/19 (94.7%)`**.
  - **Decomposing the `0% → 96%` Gain (`E → H → F`)**: Removing multi-step ReAct (`E → H`) only raises 7B to `8.0%` (`35` brace-drop syntax errors on nested output; only `1/12` valid non-empty JSONs passed). Offloading deterministic lookups/arithmetic to sandboxed Python while narrowing 7B to extraction (`H → F`, `44:0`, `p < 1e-13`) accounts for the leap.
  - **Compiled Reuse vs. Conventional Multi-Agent (`Arm C vs. Arm F`)**: Arm C matches `48/50 (96.0%)`, but pays **33,301 tokens & 196.1 s per case forever**. GoalTree (`Arm F-G2`) achieves identical accuracy with **97.8% fewer runtime tokens (46.5×)**, **113× lower P50 latency**, and breaks even at **1.16 cases vs. Arm C** (**2.95 cases vs. Arm B**), including all `37,831` Phase A tokens.
- **Post-Fix Live Audit Closure & Host Guardrail (`G2` Default vs. Experimental `G3+ Guarded`)**: Addressing the 50-case `G3` implicit-quantity false overrides, `workflow_compiler.py` was updated to emit `audit_context` and `context_files`, eliminating all **9 → 0** false overrides on target `v3_audit` (`28` cases) strata while exposing 4 over-helpful clamps on `invalid_quantity` holds (`Clean 23/28`, [v3 report](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v3-audit-context-ablation.json)). Adding the 5-rule host audit-authority guardrail in [`compiled_runner.py`](kernel/compiled_runner.py) (preserving user-explicit facts and policy violations while restricting overrides to omitted-field defaults, source conflicts, and benign drops; keeping **`G2` default** and **`G3+ Guarded` experimental**) recovered `v3` regression to Clean **`27/28 (96.4%, FA 0, 0 broken)`** and S1 **`24/28 (85.7%, FA 2)`**, and on a brand-new 20-case blind holdout (`v4_guardrail`) achieved Clean **`19/20 vs. 19/20`** (`0` regression) and lifted S1 from **`11/20 (55.0%, FA 6)`** to **`19/20 (95.0%, FA 0, 8/8 [100%] recovery, p = 0.0078)`** ([v4 report](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v4-audit-guardrail-validation.json)).

2. **Cross-Domain Zero-Code Compilation (`corporate_expense_audit`) & 4-Phase Live Goal Evolution (`v1 → v2 → v3`)**:
   - Unseen `corporate_expense_audit` compilation passed **3/3 real `Qwen2.5-7B` admission** and live L3 audit overrode an injected `950 → 600` silent under-report (`approve 600 → reject 950 / exceeds_cap`).
   - Full 4-phase live run via `GoalOrchestrator` (`13` Teacher calls / `24,701` tokens + `15` Student calls / `4,846` tokens, **`student_direct_user_contacts = 0`**): Phase 1 self-repaired `v1` Round 2 `2/2` and ran Batch 1–2 as `student_autonomous`; Phase 2 evolved `v1 → v2` (`risk_tier` + `cost_center`) passing `3/3` regression+new admission with `0` user interrupts; Phase 3 caught an injected `950 → 600` error in Batch 4 via `student_to_teacher` (`0` user interrupts); Phase 4 paused an underspecified VIP prompt via `teacher_to_user` (the single `user_interrupts = 1`), kept `v2` intact, and activated `v3` (`3/3` admitted) after clarification.
   - Evidence JSONs: [live-v2-teacher-compiled-50cases.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json) · [teacher-compiled-retail-v2-spec.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json) · [live-unseen-family-compilation.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json) · [live-goal-change-3tier.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json) · [v1 debugging case study](docs/case-study-retail-after-sales.md).

### Quick Start & Tests

- **Portable Windows build** (Windows 10/11 x64 + WebView2 Runtime): download `GoalTree-windows-x64.zip` from [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) ([direct link](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip)), extract completely into a normal folder, and launch `GoalTree.exe`. No Python required. Open **重复任务 → 离线体验** for the isolated offline demo, or **我的工作区** to teach/publish/replay with your configured Teacher/Student models. See the Chinese section above and `docs/M5_CLOSEOUT.md` for the verified historical scope.
- **From source (Python 3.10+, zero third-party runtime dependencies)**: `python -X utf8 -m goaltree.web --cwd path/to/workspace --port 8765 --open` (model config via [`.env.example`](.env.example), see [workbench guide](docs/local-web-workbench.md)).
- **Offline interactive demos (no API key)**:
  - `python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open` — goal tree, per-action approval, real verify command.
  - `python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open` — demonstration, admission block, publication, batch reuse.
  - `python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open` (or `--check` headless) — unseen `corporate_expense_audit` `compiled_workflow_v1` compilation + Workbench L3 silent-error override.
- **Verification**: `python -X utf8 -m pytest -q` (**145** pytest files) and `node --test "tests/*.test.cjs"` (**9** frontend test files, **74** tests). Portable acceptance: [portable-acceptance.json](docs/portable-acceptance.json).

### Known Limits, License & Provenance

- **Known limits**: local single-user workbench (no multi-tenant queue); host paths without AppContainer have no OS container sandbox (production deployments should back `workflow_sandbox.py` with Docker/Firecracker + seccomp); 32 goals / 500 tasks / 50 levels per workspace; portable build relies on system `PATH` for custom Python verify commands.
- **License & provenance**: **no root LICENSE file** is added; the core harness originates from [Pico](https://gitee.com/htxoffical/pico) (see [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)), bundled skills include a trimmed adaptation of [Superpowers](https://github.com/obra/superpowers) (MIT), and benchmarks live in [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark).
