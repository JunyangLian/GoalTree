<div align="center">

<img src="assets/brand/pauperagent-banner.svg" alt="PauperAgent">

**穷鬼也能跑得起的 Agent 工作台** · 原名 GoalTree

[![Release](https://img.shields.io/github/v/release/JunyangLian/PauperAgent?style=flat-square&label=release)](https://github.com/JunyangLian/PauperAgent/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=flat-square)](pyproject.toml)
[![Portable](https://img.shields.io/badge/portable-Windows%2010%2F11-lightgrey?style=flat-square)](https://github.com/JunyangLian/PauperAgent/releases/latest)

**简体中文** · [English](#english)

</div>

## 简体中文

**PauperAgent（原名 GoalTree）是一个本地优先的 Agent-to-Workflow 工作台：强模型 Agent 把业务规则编译成可审计的工作流（0→1），冻结后的确定性沙箱代码 + 小模型负责重复执行（1→N），教学、验收、发布与复跑都可以在桌面界面完成。**

售后审核、费用报销、工单流转这类高频重复工作，不应该每一单都让大模型从零推理。PauperAgent 让 Teacher Agent 只在三个节点介入——全新业务编译、中途需求变更、异常兜底；日常批次交给冻结版本、小模型窄抽取和沙箱算账，每次写入前经过审批与四层审计。名字里的 Pauper 是英文的「穷鬼」：编译一次、小模型复跑 N 次，把重复批次的模型开销压到穷鬼预算也跑得起——在 `retail_after_sales_v2` 历史盲测中，运行期 Token 比 Supervisor + Worker 多 Agent 基线低约 97.8%。

| 入口 | 用途 | 启动方式 |
| --- | --- | --- |
| **Windows 桌面版** | 便携 ZIP 双击即用；「重复任务」支持离线体验与真实模型 | 从 [Releases](https://github.com/JunyangLian/PauperAgent/releases/latest) 下载 `PauperAgent-windows-x64.zip`，见[快速开始](#windows-便携版) |
| **源码工作台** | 本地 HTTP 工作台：目标树、任务树、对话、审批、隐私与断点恢复 | `python -X utf8 -m pauper_agent.web --cwd <工作区> --port 8765 --open`，见[从源码运行](#从源码运行) |
| **离线演示** | 无 API Key 演示编译、准入拦截与 L3 静默错纠偏 | `scripts/run_*_demo.py`，见[离线演示](#离线演示) |

![GoalTree 工作台：目标、任务树、验收条件与对话](assets/screenshots/goaltree-workbench-20261211.png)

## 核心实现

- **0→1 零硬编码编译**：给定政策文本与 1–2 个示范，Teacher Agent 自主合成 AST 白名单审计的 `pipeline.py` + `extract_contract` + `audit_policy`（[`workflow_compiler.py`](kernel/workflow_compiler.py)、[`workflow_sandbox.py`](kernel/workflow_sandbox.py)）。冻结前必须通过**真实小模型回放准入**；失败候选禁止发布，基础流程继续可用。
- **1→N 重复执行**：发布后的工作流版本由 Student 小模型做窄 JSON 抽取，查单、算账与规则判定全部在隔离 Python 沙箱内完成；每条业务决定附带证据引用，写入前等待审批（[`repeatable.py`](kernel/repeatable.py)）。
- **三层权责隔离**：用户只与 Teacher 对话，Student 在后台连续处理批次（`student_direct_user_contacts = 0`）；明确的需求变更由 Teacher 热升级 `v1 → vN`，并通过「旧规则回归 + 新规」双准入，仅在业务歧义或自愈失败时升级问用户（[`goal_orchestrator.py`](kernel/goal_orchestrator.py)）。
- **L1–L4 审计与安全宿主**：Schema/重键门禁 → 确定性不变量 → 高风险语义复核（`audit_context` 透传）→ 抽检与 `pinned_digests` 漂移停机；高风险写入经 TOCTOU 写前审批和 SQLite WAL 日志（[`compiled_runner.py`](kernel/compiled_runner.py)、[`agent_loop.py`](kernel/agent_loop.py)）。
- **模型池与独立角色**：Teacher/Student 可分别绑定 OpenAI-compatible、Anthropic-compatible 或 Ollama 部署，界面显示模型 ID、部署来源、连通/能力状态与失效原因；只换 Student 时工作流保留、旧指导资产按新部署复验，支持回滚与重启恢复，在途任务保持启动快照。凭据仅保存在本机安全存储或环境变量引用（[`model_resolution.py`](kernel/model_resolution.py)、[`model_registry.py`](kernel/model_registry.py)）。
- **桌面「重复任务」入口**：离线体验使用独立样例工作区与独立模型池，可切换两种公开订单条件、重新开始或退出；「我的工作区」走真实模型池路径，完成教学、候选差异验收、手动发布、版本选择、输入目录复跑与审批写入（[`pauper_agent/desktop.py`](pauper_agent/desktop.py)、[`kernel/web.py`](kernel/web.py)）。

### 工作流程：从编译到复跑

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

### 工作流程：桌面「重复任务」操作路径

```mermaid
flowchart LR
  A["重复任务入口"] --> B{"选择模式"}
  B -->|"离线体验"| C["独立样例工作区<br/>独立模型池 · 无外部请求"]
  B -->|"我的工作区"| D["真实模型池<br/>Teacher / Student 独立绑定"]
  C --> E["选择内置公开示范<br/>生成候选规则"]
  D --> E
  E --> F{"基线 / 候选逐项回放"}
  F -->|"未通过"| G["拦截发布<br/>基础流程仍可运行"]
  F -->|"通过"| H["手动发布版本"]
  H --> I["选择版本与输入目录<br/>Student 复跑"]
  I --> J["主工作台审批写入"]
  J --> K["运行详情：版本哈希 · 实际模型<br/>逐条业务决定与证据引用"]
```

## 快速开始

### Windows 便携版

前置条件：Windows 10/11 x64 + Microsoft Edge WebView2 Runtime（Windows 11 通常已预装，缺失时请从微软官方安装 Evergreen Runtime）。

1. 从 [Releases](https://github.com/JunyangLian/PauperAgent/releases/latest) 下载 `PauperAgent-windows-x64.zip`（[直接下载](https://github.com/JunyangLian/PauperAgent/releases/latest/download/PauperAgent-windows-x64.zip)，大小与 SHA-256 见 Release 说明）。
2. **完整解压**到任意可写目录（支持中文和空格路径），保持 `PauperAgent.exe` 与 `_internal/` 在同一目录；不要在 ZIP 预览里直接运行，也不要只复制 exe。
3. 双击 `PauperAgent.exe`，点击左侧栏「重复任务」。

**离线体验（无需 API Key）**：点击「重复任务」→「离线体验」，或运行 `PauperAgent.exe --retail-demo`。该模式使用 `RetailDemoClient` 与内置 `DEMO_INPUTS` / `NEW_INPUTS` 创建独立临时工作区和独立模型池，界面标注「模拟回复 · 仅生成本地审核草案」；不会读取私人订单、覆盖真实工作区或发起外部请求。可切换订单 `700001` 的「蓝杯未指定行号 / 补上 `order_line_no=2`」两种公开条件，重新开始只清理本次演示创建的文件。

**接入真实 Teacher / Student**：在「模型设置」的模型池中添加兼容模型（OpenAI-compatible / Anthropic-compatible / Ollama；端点、协议、模型 ID、允许角色、数据范围、上下文、单价、密钥或 `key_ref` 环境变量引用），分别绑定 Teacher 与 Student。随后在「重复任务 → 我的工作区」检查部署与能力状态，选择内置公开示范生成候选、查看基线与候选逐项差异、手动发布，再选择已发布版本和工作区内的输入目录运行，并在主工作台审批写入。密钥只保存在本机 `%LOCALAPPDATA%\GoalTree\models.json`（或沿用 `.env` 环境变量引用），不写入仓库；任何模式都不会连接真实退款或支付系统。

![重复任务：教师规则导致同 SKU 误暂缓，发布被拦截](assets/screenshots/m5-repeat-hub-blocked-20261218.png)

![重复任务：合规候选手动发布并可选择新版本](assets/screenshots/m5-repeat-hub-published-20261218.png)

![重复任务：查看公开订单的逐条决定与证据引用](assets/screenshots/m5-repeat-hub-result-explicit-20261218.png)

### 版本变更（2026-12-18 · M5 桌面版）

- 项目更名为 **PauperAgent**（原名 GoalTree）：仓库地址改为 `JunyangLian/PauperAgent`（旧地址自动重定向）；Python 包改为 `pauper_agent`（`python -m pauper_agent.web`），便携版可执行文件改为 `PauperAgent.exe`，安装包改为 `PauperAgent-windows-x64.zip`；用户数据目录仍为 `%LOCALAPPDATA%\GoalTree`，以兼容已保存的工作区与模型池配置。
- 桌面主入口新增可见的「重复任务」对话框：离线体验与我的工作区双模式，展示当前模式、工作区、模型来源和下一步；960×640 最小窗口仍可完成主流程。
- 真实工作区的教学、候选验收、手动发布、版本选择、工作区输入目录、审批写入与运行详情（实际请求与返回模型、版本与哈希、Student 调用、Teacher 是否介入及原因、耗时、Token、逐条业务决定与证据）全部可从界面完成。
- 复用并加固模型池：Teacher/Student 独立绑定与部署来源显示、资产复验与回滚恢复、响应身份/能力/隐私拒绝、密钥引用；运行中的任务保持启动快照。
- 本轮桌面验收使用本地模拟服务与公开样例，未新增真实模型调用；历史真实样例见 `docs/M5_CLOSEOUT.md`（题族 `retail_after_sales`，2026-12-18 批次），两者分开报告。

### 从源码运行

要求 Python 3.10+，核心运行时零第三方依赖：

```sh
git clone https://github.com/JunyangLian/PauperAgent.git
cd PauperAgent
python -X utf8 -m pauper_agent.web --cwd path/to/workspace --port 8765 --open
```

模型环境变量模板见 [`.env.example`](.env.example) 与[工作台文档](docs/local-web-workbench.md)，支持标准 OpenAI `chat_completions`、Anthropic 兼容端点及本地 Ollama。

### 离线演示

无需 API Key，使用脚本化夹具驱动真实工具与审批边界：

```sh
# 1. 目标任务树规划、逐项审批与真实验证门禁
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# 2. 售后示范 -> 规则准入拦截与发布 -> 小模型复用
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open

# 3. 零硬编码自动编译 + 工作台 L3 静默错纠偏（支持 --check 一键自检）
python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open
python -X utf8 scripts/run_compiled_workflow_demo.py --check
```

*注：离线演示验证的是宿主编排、准入与审计链路，不代表模型自身智能。*

## 已完成的验证

历史真实模型样例与本轮打包版离线验收分开报告（下文中的 GoalTree 为项目原名）：

| 内容 | 范围 | 证据 |
| --- | --- | --- |
| 桌面打包版离线验收（2026-12-18） | 中文空格目录完整解压、无 Python 环境启动、离线与真实工作区界面主路径、端口占用回退与重启恢复；使用本地模拟服务，无新增真实模型调用 | [Release 说明](https://github.com/JunyangLian/PauperAgent/releases/tag/release-2026-12-18-2) · [M5_CLOSEOUT.md](docs/M5_CLOSEOUT.md) · 桌面截图 |
| 回归测试 | 145 个 pytest 文件；9 个前端测试文件（74 项测试） | `python -X utf8 -m pytest -q` · `node --test "tests/*.test.cjs"` · [portable-acceptance.json](docs/portable-acceptance.json) |
| 售后审核盲测对照（历史；题族 `retail_after_sales_v2`，N = 50） | 2 `teach` + 8 `dev` + 50 题零重叠盲测 `holdout`；七臂消融，0 行人写业务逻辑，0 API 报错 | [逐题证据](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json) · [编译规格](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json) |
| 跨领域编译与中途换 Goal（历史；题族 `corporate_expense_audit`） | 全新业务族 3/3 真实小模型准入；L3 当场纠正注入的 `950 → 600` 静默低报；`v1 → v3` 四阶段热演化，仅 1 次用户澄清 | [编译证据](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json) · [换 Goal 证据](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json) |
| M5.1 历史记录（题族 `retail_after_sales`，2026-12-18 批次） | GLM `glm-5-4-261123` 一轮教学包含 3 个阶段；Flash `deepseek-v4-1-flash-261017` 对同一新订单两种条件各 1 次首稿、无 Teacher 接管、逐字段核验通过；两次调用耗时 1,000 / 952 ms | [M5_CLOSEOUT.md](docs/M5_CLOSEOUT.md) |

### 售后盲测核心对照（历史；N = 50 盲测）

Teacher = Volcengine Ark `deepseek-v4-1-flash-261017`，Student = SiliconFlow `Qwen/Qwen2.5-7B-Instruct`；所有基线与 GoalTree 共用同源 `2 teach + 8 dev`：

| 实验组（0 行人写售后逻辑） | 严格通过 | 平均分 | 误批 | 运行期 Token | P50 延迟 |
| --- | --- | --- | --- | --- | --- |
| Arm A：小模型 ReAct（7B + Python） | 0 / 50 (0.0%) | 0.00 | 0 | 3,151,113 | 363.9 s |
| Arm E：Teacher `SKILL.md` + 小模型 | 0 / 50 (0.0%) | 0.00 | 0 | 3,939,025 | 582.1 s |
| Arm H：7B 单次结构化决策 | 4 / 50 (8.0%) | 14.75 | 0 | 142,606 | 3.4 s |
| Arm D：纯确定性编译代码（0 运行期 LLM） | 26 / 50 (52.0%) | 59.65 | 4 | **0** | **0.15 s** |
| Arm B：强模型 ReAct | 47 / 50 (94.0%) | 98.75 | 0 | 677,244 | 17.5 s |
| Arm C：Supervisor + Worker 多 Agent | 48 / 50 (96.0%) | 96.00 | 0 | 1,665,029 | 196.1 s |
| **Arm F-G2：GoalTree 编译流（项目原名；默认）** | **48 / 50 (96.0%)** | **99.25** | **0** | **35,845** | **1.7 s** |
| Arm F-G3：GoalTree + L2/L3 审计（实验性） | 45 / 50 (90.0%) | 94.75 | 3 | 53,053 | 4.0 s |

- **为什么保留运行期小模型**：Arm D 在规范单意图层表现良好，但在代词消解、同形 SKU 区分、混合意图剥离三类语义歧义层全线 `0/19`；Arm F-G2 靠小模型窄抽取在同一 19 题拿到 `18/19 (94.7%)`（vs D：`22:0`，`p < 1e-6`）。
- **收益来自神经-符号解耦**：仅把 ReAct 改成单轮 JSON（Arm H）只到 `8.0%`，35 例深层嵌套丢括号；把确定性规则与算账全部移入沙箱、7B 只输出窄 JSON 后达到 `96.0%`（vs H：`44:0`，`p < 1e-13`）。
- **对比常规多 Agent**：Arm C 同为 `48/50`，但每题固定消耗约 33,301 Token / 196.1 s；Arm F-G2 运行期 Token 低约 97.8%（46.5×）、P50 快 113×，含全部编译与准入开销后 1.16 题回本（vs Arm B 为 2.95 题）。
- **审计闭环与宿主权限边界**：补充 `audit_context` 后，G3 对隐式数量的误覆写 `9 → 0` 清零（[v3 报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v3-audit-context-ablation.json)）；进一步在 [`compiled_runner.py`](kernel/compiled_runner.py) 增加 5 条宿主权限边界（明示事实禁改、违规请求交规则引擎、金额决策全由沙箱重算等），v3 回归 Clean `27/28 (FA 0)`，全新 20 题盲测 `v4_guardrail` 下 S1 从 `11/20` 提升到 `19/20 (FA 0, p = 0.0078)`（[v4 报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v4-audit-guardrail-validation.json)）。

范围声明：

- 历史真实样例与本轮打包版离线测试分开报告，不据此宣称普遍教学提升、独立订单成功率或同质量降本。
- 换模与回滚证据来自 M5 本地模拟矩阵，不是新增真实模型实验。
- 早期 v1 12 题修复（`12 → 0` 升级、Token `8,718 → 3,561`）已归类为输出协议归一化排障案例（[售后排障案例](docs/case-study-retail-after-sales.md)），不与盲测混算。

## 代码导航

```text
PauperAgent/
├── kernel/                    # Agent 运行时、编译工作流引擎、模型池与本地工作台
│   ├── agent_loop.py          # 原生工具循环、预算与交替循环拦截
│   ├── native_context.py      # Append-Only 前缀 + 置尾动态状态（KV-Cache 稳定）
│   ├── workflow_compiler.py   # 领域无关 Teacher 编译器与真实小模型准入
│   ├── workflow_sandbox.py    # AST 白名单静态校验 + 隔离 Python 子进程沙箱
│   ├── compiled_runner.py     # L1–L4 语义审计执行器（含 audit_context 透传）
│   ├── goal_orchestrator.py   # User↔Teacher↔Student 三层编排与 v1→vN 热演化
│   ├── model_registry.py / model_resolution.py / role_router.py  # 模型池与角色解析
│   ├── retail_*.py / repeatable.py  # 售后示范、候选发布与 Student 复跑
│   └── web.py / web_assets/   # 本地 HTTP 工作台与前端
├── pauper_agent/              # CLI / Web / 桌面入口（desktop.py）
├── scripts/                   # 离线演示与验收脚本
├── examples/                  # mini-kernel 教学示例与模型池样例
├── docs/                      # 架构设计、验证记录与发布说明
├── assets/                    # 品牌与界面截图
└── tests/                     # 145 个 pytest 文件 + 9 个前端测试文件（74 项）
```

```sh
python -X utf8 -m pytest -q
node --test "tests/*.test.cjs"
```

设计文档：[多目标规划与执行架构](docs/goaltree.md) · [上下文分层](docs/context-layers.md) · [隐私边界](docs/privacy-boundary.md) · [扩展说明](docs/extensions.md)

## 能力边界与来源声明

- **能力边界**：定位为本地单用户工作台（无多用户队列）；通用 host 路径无容器级隔离，生产多租户可将 [`workflow_sandbox.py`](kernel/workflow_sandbox.py) 替换为 Firecracker/Docker + seccomp；单工作区上限 32 目标 / 500 任务 / 50 层；隐私模块为策略门禁而非通用语义审计。
- **桌面「重复任务」范围**：当前仅支持内置 `retail_after_sales` 模板与公开示范订单，不承诺任意任务自动学习；离线体验只生成本地审核草案，不连接真实退款或支付系统。
- **便携版限制**：未代码签名，Windows SmartScreen 可能提示未知发布者；依赖系统 WebView2 Runtime；便携版不捆绑 Python。
- **参与贡献**：提交前请运行 `python -X utf8 -m pytest -q` 与 `node --test "tests/*.test.cjs"`，切勿提交 `.env`、API Key 或 `.kernel/` 状态；问题反馈请走 [Issues](https://github.com/JunyangLian/PauperAgent/issues)。
- **许可与来源**：仓库当前**无根目录 LICENSE 文件**；Agent Harness 底座源自 [Pico](https://gitee.com/htxoffical/pico)（未附带独立开源协议，见 [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)）；内置技能包含对 [Superpowers](https://github.com/obra/superpowers)（MIT）的精简中文适配；评测集见 [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)。

## English

[简体中文](#简体中文) · **English**

**PauperAgent (formerly GoalTree) is a local-first Agent-to-Workflow workbench: a strong-model Agent compiles business rules into auditable workflows (0→1), while deterministic sandboxed code plus a small model run the repetitive batches (1→N) — teachable, publishable and replayable from the desktop UI.**

The name is the English for 穷鬼 ("broke"): compile once with a strong model, then let a small model replay the batches, so runtime cost stays within a pauper's budget — about 97.8% fewer runtime tokens than a Supervisor + Worker multi-agent baseline in the historical `retail_after_sales_v2` blind holdout.

| Entry | Use | Start |
| --- | --- | --- |
| **Windows desktop** | Portable ZIP; offline demo or your own Teacher/Student models | Download `PauperAgent-windows-x64.zip` from [Releases](https://github.com/JunyangLian/PauperAgent/releases/latest) |
| **Source workbench** | Local HTTP workbench: goal tree, task tree, chat, approvals, privacy, recovery | `python -X utf8 -m pauper_agent.web --cwd <workspace> --port 8765 --open` |
| **Offline demos** | No API key; compilation, admission blocking and L3 silent-error correction | `scripts/run_*_demo.py` |

### Core features

- **0→1 zero-hardcode compilation**: given a policy and 1–2 demonstrations, the Teacher Agent synthesizes an AST-allowlisted `pipeline.py` + `extract_contract` + `audit_policy`; freezing requires **real small-model replay admission**, and failed candidates stay unpublished while the baseline flow keeps working.
- **1→N replay**: published workflow versions use a Student small model for narrow JSON extraction; lookups, arithmetic and policy decisions run inside an isolated Python sandbox, with per-item evidence references and pre-write approvals.
- **Three-tier responsibility**: users talk only to the Teacher; the Student runs batches in the background (`student_direct_user_contacts = 0`); mid-flight changes evolve `v1 → vN` through dual regression+new admission and escalate to the user only on genuine ambiguity.
- **L1–L4 audits**: schema/duplicate-key gate → deterministic invariants → high-risk semantic review (`audit_context`) → sampled drift checks with `pinned_digests` halt; TOCTOU approvals and SQLite WAL journaling back every high-risk write.
- **Model pool with independent roles**: bind Teacher and Student to OpenAI-compatible, Anthropic-compatible or Ollama deployments; switching only the Student keeps workflows and revalidates teaching assets against the new deployment, with rollback and restart recovery; credentials stay in local secure storage or environment-variable references.
- **Desktop "Repeat Tasks" hub**: an isolated offline experience with its own sample workspace and model pool (two public order conditions), plus a real-workspace mode for teaching, candidate diff review, manual publishing, version selection, input-directory replay and approval.

```mermaid
flowchart LR
  U["User (Teacher only)"] <-->|"goals / clarifications"| T["Teacher Agent (explore · compile · audit · hot-upgrade)"]
  T -->|"AST-safe pipeline.py + extract_contract + audit_policy"| G{"Real Student replay admission"}
  G -->|"failed (repair loop)"| T
  G -->|"passed, frozen v1..vN"| S["Student Worker + isolated Python sandbox (1→N)"]
  S -->|"low-risk batches"| D["Atomic delivery + audit evidence (0 interrupts)"]
  S -->|"L1/L2/L3/drift"| T
  T -.->|"ambiguity or retry exhaustion"| U
```

### Quick start

1. Download `PauperAgent-windows-x64.zip` from [Releases](https://github.com/JunyangLian/PauperAgent/releases/latest) and **extract the whole archive** (keep `PauperAgent.exe` and `_internal/` together; do not run from the ZIP preview). Requires Windows 10/11 x64 with the Microsoft Edge WebView2 Runtime; no Python needed.
2. **Offline experience (no API key)**: click 重复任务 → 离线体验, or run `PauperAgent.exe --retail-demo`. It uses `RetailDemoClient` with bundled `DEMO_INPUTS` / `NEW_INPUTS`, an isolated temporary workspace and model pool, and two public order conditions; nothing is sent to external services.
3. **Real models**: add OpenAI-compatible / Anthropic-compatible / Ollama deployments in 模型设置, bind Teacher and Student, then use 重复任务 → 我的工作区 to teach on the built-in public demo, review baseline/candidate diffs, publish manually, pick a published version plus an in-workspace input directory, and approve writes in the main workbench. Keys are stored only in `%LOCALAPPDATA%\GoalTree\models.json` or referenced from environment variables.
4. **From source** (Python 3.10+): `git clone https://github.com/JunyangLian/PauperAgent.git && cd PauperAgent && python -X utf8 -m pauper_agent.web --cwd path/to/workspace --port 8765 --open`; see [`.env.example`](.env.example) and the [workbench guide](docs/local-web-workbench.md).
5. **Offline demos** (no API key): `python -X utf8 scripts/run_goaltree_demo.py`, `scripts/run_retail_workflow_demo.py`, `scripts/run_compiled_workflow_demo.py` (`--check` for headless self-check). These drive real tools and approval boundaries with scripted fixtures.

### Verification summary

- **Tests**: 145 pytest files and 9 frontend test files (74 tests) — `python -X utf8 -m pytest -q`, `node --test "tests/*.test.cjs"`.
- **2026-12-18 desktop release**: offline packaged acceptance (Chinese/space paths, no-Python launch, UI main paths, port fallback and reopen recovery) with local mock services; no new live model calls. Details: [Release notes](https://github.com/JunyangLian/PauperAgent/releases/tag/release-2026-12-18-2) and [`docs/M5_CLOSEOUT.md`](docs/M5_CLOSEOUT.md).
- **Historical blind holdout** (family `retail_after_sales_v2`, N = 50, zero human business code): PauperAgent (then named GoalTree) compiled flow (G2) reached **48/50** with **35,845 runtime tokens** and **1.7 s P50**, versus 26/50 for pure deterministic code (0/19 on ambiguous strata) and 48/50 for a Supervisor+Worker multi-agent baseline at ~1.67M tokens. Evidence: [per-case JSON](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json), [compiled spec](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json).
- **Historical cross-family compilation and goal evolution** (`corporate_expense_audit`): 3/3 admission, live L3 correction of an injected `950 → 600` under-report, and a four-phase `v1 → v3` evolution with a single user clarification. Evidence: [compilation](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json), [goal change](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json).
- Historical live samples and this round's offline tests are reported separately; no general teaching-improvement, standalone-order-success or cost-reduction claims are made.

### Known limits and provenance

- Local single-user workbench; host paths without AppContainer have no OS-container sandbox (production deployments should back `workflow_sandbox.py` with Docker/Firecracker + seccomp); 32 goals / 500 tasks / 50 levels per workspace; the repeat-task hub currently supports only the built-in `retail_after_sales` template.
- The portable build is unsigned and relies on the system WebView2 Runtime; it does not bundle Python.
- No root LICENSE file is added; the harness originates from [Pico](https://gitee.com/htxoffical/pico) (see [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)); bundled skills include a trimmed adaptation of [Superpowers](https://github.com/obra/superpowers) (MIT); benchmarks live in [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark).
