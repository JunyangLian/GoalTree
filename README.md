<img src="assets/brand/goaltree-banner.png" alt="GoalTree">

[![Release](https://img.shields.io/github/v/release/JunyangLian/GoalTree?style=flat-square&label=release)](https://github.com/JunyangLian/GoalTree/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=flat-square)](pyproject.toml)
[![Portable](https://img.shields.io/badge/portable-Windows%2010%2F11-lightgrey?style=flat-square)](https://github.com/JunyangLian/GoalTree/releases/latest)

**简体中文** · [English](#english)

## 简体中文

**GoalTree 是一个本地优先的 Agent 工作台：把目标拆成可验收的任务，并把一次验证过的示范固化成可复用的流程。**

它在本地文件夹里规划目标、执行任务、审批高风险操作并验收交付。遇到一类需要反复处理的工作时，GoalTree 不要求每次都从零对话：强模型完成一次示范并通过独立验收后，流程被冻结为版本化规格；后续同类任务由程序执行确定性步骤，只把局部判断交给小模型，证据冲突时才升级回强模型。

适合在本地处理代码仓库任务、材料归档、台账核对、设备借用、排班和工单更新等重复性工作。

![GoalTree 工作台：目标、任务树、验收条件与对话](assets/screenshots/goaltree-workbench-20261211.png)

<details>
<summary>展开完整任务树关系图</summary>

![GoalTree 完整任务树：目标到阶段与任务的关系](assets/screenshots/goaltree-task-map-20261211.png)

</details>

### 为什么需要 GoalTree

通用聊天式 Agent 能完成一次任务，但重复性工作每次都要重新解释背景、重新建立上下文，结果也无法稳定复用。把全部工作交给强模型，成本和延迟都高；全部交给小模型，质量又不可控。更关键的是，模型说“完成了”并不等于交付通过了验收。

GoalTree 的取舍是：

- **目标与任务有明确结构。** 每个任务带依赖、验收条件、要求版本和独立运行记录，父子关系不等于依赖关系。
- **执行过程可审批、可验证。** 写文件和运行命令逐项审批；`--verify-command` 要求最后一次修改后真实命令退出码为 0，而不是采信模型自评。
- **一次示范可以复用。** 示范、验收和冻结都在运行时内完成，流程是版本化规格，不是一段提示词。
- **数据边界由宿主掌握。** 四档数据分级在请求发出前检查目的地和用途，审计记录不含正文。

### 核心能力

| 能力 | 说明 |
| --- | --- |
| 目标与任务树 | 按文件夹组织工作区；任务记录依赖、验收条件、边界与产出。单个工作区最多 32 个目标、500 个任务、50 层关系。 |
| 独立任务上下文 | 目标协调会话与任务执行会话分离；每个任务保留自己的提示上下文、工具预算和运行记录。 |
| 审批与验收 | 高风险工具逐项审批，审批绑定具体任务与审批 ID；支持配置验证命令作为完成门槛。 |
| 中断恢复 | 服务重启后恢复任务状态与审计事件；已完成副作用不自动重放，失效审批需要重新确认。 |
| 隐私分级 | `public` / `general` / `sensitive` / `core` 四档；来源等级沿目标、任务、会话、记忆和文件改动继承。 |
| 从示范到流程 | 强模型示范 → 独立验收 → 冻结流程 → 程序执行 + 小模型局部判断 + 按需升级。仓库内含 10 个可执行流程。 |
| 上下文与记忆 | 分层上下文预算、分段裁剪、中文词法召回；跨目标记忆共享默认关闭，需双侧显式开启。 |
| 扩展能力 | 插件包、内置技能和只读 MCP 按工作区启停；不自动联网安装，凭据留在宿主环境。 |

### 快速开始

#### 方式一：Windows 便携版

从 [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) 下载 `GoalTree-windows-x64.zip`（[直接下载](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip)，约 55 MB），解压到任意目录（支持中文和空格路径），双击 `GoalTree.exe`。应用内嵌 WebView2，不启动外部浏览器，也不需要安装 Python。

首次启动后点击左下角「模型设置」，填写通用对话模型（同时作为 Teacher）和 Student 模型；密钥保存在 `%LOCALAPPDATA%\GoalTree\models.json`，不会写进仓库。

#### 方式二：从源码运行

需要 Python 3.10 或更高版本。核心运行时只依赖标准库，不需要安装第三方包。

```sh
git clone https://github.com/JunyangLian/GoalTree.git
cd GoalTree
python -X utf8 -m goaltree.web --cwd path/to/workspace --port 8765 --open
```

打开 `http://127.0.0.1:8765`。服务只监听本机地址；工作区状态保存在该目录的 `.pico/` 下，默认不提交 Git。

#### 配置模型

把 [`.env.example`](.env.example) 复制为仓库根目录的 `.env`，只填写实际使用的服务商。使用 OpenAI 兼容服务时：

```dotenv
PICO_OPENAI_API_BASE=https://api.example.com/v1
PICO_OPENAI_MODEL=your-model
PICO_OPENAI_API_KEY=your-key
PICO_OPENAI_API_FORMAT=chat_completions
```

也支持 Anthropic 兼容端点和本地 Ollama（`--host`）。密钥只从本地环境或被 Git 忽略的配置读取。完整说明见 [工作台文档](docs/local-web-workbench.md)。

#### 离线演示（无需 API Key）

两条入口都使用脚本化模型、真实工具和真实审批，不发送任何模型请求，适合先看交互与边界，再决定是否配置模型。

```sh
# 任务树、执行与逐项审批
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# 教师示范 → 规则准入 → 小模型复用
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open
```

第一条演示会生成资料整理任务树：规划请求先产生一次审批，允许后任务树才会写入；执行任务时还会对写文件和验证命令逐项审批。第二条演示教师规则被回放题拦截、合规候选发布后处理新批次。两者都是固定夹具，**不代表模型规划或修复能力**。

### 工作原理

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
    CTX["上下文预算与检索"]
    TOOLS["工具注册 · 参数校验 · 审批"]
  end
  subgraph State["本地状态 .pico/"]
    GOALS[("GoalStore · SQLite")]
    RUNS[("运行记录与证据")]
  end
  MODEL["模型服务"]
  PRIV["隐私策略与审计"]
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

几个关键设计：

- **协调器不直接改文件。** 目标协调会话只维护任务树和分派 `run_task`；写文件、执行命令和验证都发生在任务的独立上下文里，沿用同一套路径校验、内容版本检查和审批。
- **状态与审计同一事务。** GoalStore 把任务树变更和审计事件写入同一个 SQLite 事务，`revision` 用于并发检查，`spec_version` 表示要求版本；修改要求不会让旧产出冒充新规格的验收。
- **验证依据来自工具事件。** 只有命令匹配、真实退出码为 0 且工具正常结束，才显示“验证命令通过”；验证后文件又被修改会显示“需要重新验证”。
- **上下文按层管理。** 上层用版本化 Handoff 限制交接范围，下层按固定阈值和留存清单管理窗口；必保内容超出硬预算时停止，不用摘要悄悄替换。
- **隐私检查在发送前。** 模型、远程 Embedding、搜索和固定 MCP 的实际请求都会经过统一决策层；`core` 禁止外发，无法检查的图片直接阻断。

### 从示范到复用

```mermaid
flowchart LR
  A["强模型完成一次示范"] --> B["独立验收"]
  B --> C["冻结为版本化流程"]
  C --> D{"处理同类新任务"}
  D -->|"确定性步骤"| E["程序执行"]
  D -->|"需要局部判断"| F["小模型抽取"]
  F --> G["宿主逐条校验"]
  G -->|"通过"| E
  G -->|"无效或冲突"| H["强模型按需升级"]
  H --> E
  E --> I["证据记录与独立评分"]
```

流程冻结后，确定性步骤不再调用模型；只有需要局部判断的字段才交给小模型，并由宿主逐条校验。候选规则必须先通过固定回放题才能发布，未通过的候选保持隔离。

以售后审核为例：同一冻结流程哈希、同一组模型（Ark DeepSeek + SiliconFlow Qwen）、12 个固定场景：

| 组 | 严格通过 | 逐项正确 | Qwen 独立正确条目 | DeepSeek 升级 | 执行 Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 原 D：Qwen 抽取 + 失败升级 | 12/12 | 18/18 | 0/18 | 12 | 8,718 |
| 修复后 D：Qwen 抽取 + 程序判定 | 12/12 | 18/18 | 18/18 | 0 | 3,561 |

修复只做输出归一化和逐条校验，没有放宽评分器；Token 为两组已上报 usage 的总和。Qwen 使用免费额度并受限流影响，修复后 D 的 P50 为 50.5 秒，该计时反映免费额度下的端到端体验。完整报告与逐题记录见 [售后审核案例](docs/case-study-retail-after-sales.md)，复跑命令见 [修复记录](docs/retail-workflow-fixes.md)。

教师规则同样需要准入：真实 DeepSeek 生成的 `unique_sku_only` 规则在源记录明确指定第 2 行时仍误暂缓，宿主配对回放将其判为 `candidate_regression`，候选保持隔离；支持源行号的候选通过两道回放题后才允许发布。证据见 [教师规则准入](docs/retail-workflow-fixes.md) 与 [HTTP 准入记录](docs/workbench-fix-evidence.json)。

### 项目结构

```text
GoalTree/
├── pico/                  # Agent 运行时与本地工作台
│   ├── agent_loop.py      # 模型-工具循环、预算与停止条件
│   ├── workbench.py       # 目标/任务工具与审批接口
│   ├── goals.py           # GoalStore：目标树、版本与审计事件
│   ├── runtime.py         # 单次运行的状态机与持久化
│   ├── context_manager.py # 上下文分层与预算
│   ├── privacy.py         # 数据分级与发送前检查
│   ├── windows_sandbox.py # 可选 AppContainer 验证
│   ├── repeatable.py      # 流程冻结、候选准入与复用
│   ├── *_flow.py          # 10 个可执行流程
│   └── web.py             # 本地 HTTP 服务与前端资源
├── goaltree/              # 对外入口：CLI、Web、桌面窗口、隐私工具
├── assets/                # 品牌图与界面截图
├── benchmarks/            # 任务族、冻结流程与复跑脚本
├── docs/                  # 设计、验收与证据文档
├── examples/              # 可运行的示例工作区
├── scripts/               # 演示、评测与发布脚本
├── tests/                 # pytest 与前端行为测试
├── build_windows.ps1      # PyInstaller 便携版构建
└── pyproject.toml         # 零运行时依赖的包定义
```

设计说明见 [多目标规划与执行架构](docs/goaltree.md)、[上下文分层](docs/context-layers.md) 和 [隐私边界](docs/privacy-boundary.md)。

### 测试与验证

```sh
# Python 测试（含前端行为的 pytest 包装）
python -X utf8 -m pytest -q

# 前端行为测试
node --test "tests/*.test.cjs"
```

仓库包含 124 个 pytest 测试文件和 8 个前端测试文件；前端 71 项测试覆盖轮询、工作区切换、任务树、插件面板和 Markdown 渲染。便携版构建与验收记录见 [portable-acceptance.json](docs/portable-acceptance.json)。

需要说明：测试覆盖的是宿主行为、协议回归和固定场景，不等于模型在任意任务上的正确率。测试结果依赖本机可用的系统命令与运行时，固定基准的逐项结果以实际运行输出为准。真实模型结果按任务族单独记录，不与离线夹具混算。

### 扩展能力

左侧「插件」面板提供插件、技能和 MCP 三个页签，按工作区启停：

- **默认启用 3 个插件包、7 项技能**：目标与报告、资料研究、Superpowers 开发排障；目录共 12 个插件、13 项技能和 9 个搜索/MCP 条目。
- **技能按需加载。** 目录元数据进入上下文，正文通过 `load_skill` 加载并校验冻结哈希；关闭插件包后后续加载会被拒绝。
- **MCP 只读。** Context7、GitHub 等远程客户端默认关闭，端点固定，凭据留在宿主环境；本地文档 MCP 只读当前工作区。
- **不自动安装。** 打开面板只读取本地目录，不联网、不安装软件，也不调用模型。

详见 [扩展说明](docs/extensions.md)。

### 已知边界

- **本地单用户工具。** 没有多用户权限、任务并发队列或远程访问；同一服务串行执行一个 Agent。
- **文件夹隔离不是操作系统沙箱。** AppContainer 只覆盖固定的验证命令，失败即拒绝；通用 host 路径没有 OS 级隔离。
- **隐私模块是策略层。** 它不是任意秘密的语义识别器，也不是合规认证；无法检查的内联图片会被阻断，v1 标签只升不降。
- **验证通过不等于需求正确。** `--verify-command` 只证明该命令覆盖的条件，测试范围和修复是否符合需求仍需人工核对。
- **规模上限。** 单工作区 32 个目标、500 个任务、50 层关系；关系图没有虚拟化布局，大树需要缩放和滚动。
- **便携版不携带 Python。** 自定义验证命令如需 `python`，仍依赖系统 PATH；AppContainer 与 Docker/Git 评测未在便携包中验证。

### 后续方向

以下内容在仓库中只有设计稿或阶段性验证，尚未作为已完成能力发布：

- **公开基准与容器执行后端。** 计划在 SWE-bench Lite 固定子集上做可复现评测，需要独立的容器执行环境；当前机器未确认可用的 Linux 容器运行时。见 [公开基准设计稿](docs/benchmark-program-v0.1.md)。
- **过程基准。** 为长流程、跨会话和仓库变化建立带过程金标的任务与独立判定，不与历史评测混算。
- **更多真实任务族。** 现有 10 个可执行流程覆盖材料、台账、采购、排班、工单、质量和售后等场景，新增任务族需要先完成示范、验收和回放题。

### 参与贡献

目前没有独立的 `CONTRIBUTING.md`。提交前请至少运行：

```sh
python -X utf8 -m pytest -q
node --test "tests/*.test.cjs"
```

不要提交 `.env`、API Key、`.pico/` 运行状态、评测临时目录或私有轨迹。行为变更请同时补充测试或验收记录；涉及隐私、审批和执行边界的改动，请在 PR 中说明验证方式。问题请通过 [Issues](https://github.com/JunyangLian/GoalTree/issues) 报告。

### 许可与来源

仓库当前**没有根目录 LICENSE 文件**。Agent Harness 核心来自 [Pico](https://gitee.com/htxoffical/pico)，收到的源码归档未包含独立许可证，因此本项目没有为继承代码擅自添加 MIT 等许可证；上游代码的使用和再分发应以原作者授权为准。详细说明见 [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md)。

品牌图标为本项目原创；内置技能中包含对 [Superpowers](https://github.com/obra/superpowers)（MIT）的精简中文适配，保留作者、许可、原文与适配后哈希。第三方图标仅用于标识对应服务，不表示合作或背书。

### 相关项目

- [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)：任务族、适配器协议、评分工具与独立证据。
- [Pico](https://gitee.com/htxoffical/pico)：GoalTree Agent Harness 的上游来源。

---

## English

[简体中文](#简体中文) · **English**

**GoalTree is a local-first agent workbench: it turns goals into verifiable tasks, and turns one validated demonstration into a reusable workflow.**

It plans goals, executes tasks, approves risky actions and accepts deliverables inside a local folder. When a class of work repeats, GoalTree does not require a fresh conversation every time: after a strong model completes one demonstration and it passes independent acceptance, the procedure is frozen as a versioned specification. Later runs execute deterministic steps in code, delegate only local judgement to a small model, and escalate back to the strong model only when evidence conflicts.

It is suited to local repository work, material archiving, ledger checks, equipment loans, scheduling and ticket updates.

![GoalTree workbench: goals, task tree, acceptance criteria and conversation](assets/screenshots/goaltree-workbench-20261211.png)

<details>
<summary>Expand the full task map</summary>

![GoalTree full task map: goal, stages and tasks](assets/screenshots/goaltree-task-map-20261211.png)

</details>

### Why GoalTree

A chat-based agent can complete a task once. Repetitive work, however, pays the cost of re-explaining context on every run, and the result is hard to reuse. Handing everything to a strong model is expensive and slow; handing everything to a small model is unpredictable. And a model saying "done" is not the same as a deliverable passing acceptance.

GoalTree makes four trade-offs:

- **Goals and tasks have explicit structure.** Every task carries dependencies, acceptance criteria, a requirement version and its own run record. Parent-child relations are not dependencies.
- **Execution is approvable and verifiable.** File writes and shell commands are approved individually. `--verify-command` requires a real exit code of 0 after the last edit instead of trusting the model's self-report.
- **One demonstration can be reused.** Demonstration, acceptance and freezing happen inside the runtime; a workflow is a versioned specification, not a prompt.
- **The host owns the data boundary.** Four data levels are checked against destination and purpose before a request leaves the machine, and the audit log contains no prompt bodies.

### Capabilities

| Capability | What it does |
| --- | --- |
| Goal and task tree | Workspaces are folders. Tasks record dependencies, acceptance criteria, constraints and outputs. Limits per workspace: 32 goals, 500 tasks, 50 relation levels. |
| Independent task contexts | The goal-coordination session is separate from task execution. Each task keeps its own prompt context, tool budget and run record. |
| Approval and acceptance | Risky tools are approved one by one; approvals bind to a task and approval ID. A configured verification command can act as the completion gate. |
| Interruption recovery | Task state and audit events survive a service restart. Completed side effects are not replayed; stale approvals must be confirmed again. |
| Privacy levels | `public` / `general` / `sensitive` / `core`. Levels are inherited through goals, tasks, sessions, memory and file changes. |
| Demonstration to workflow | Strong-model demonstration → independent acceptance → frozen workflow → code execution + small-model extraction + conditional escalation. Ten executable workflows ship in the repository. |
| Context and memory | Layered context budgets, staged trimming and Chinese lexical recall. Cross-goal memory sharing is off by default and requires both sides to opt in. |
| Extensions | Plugin packs, bundled skills and read-only MCP servers are enabled per workspace. Nothing is installed automatically; credentials stay in the host environment. |

### Quick start

#### Option 1: Windows portable build

Download `GoalTree-windows-x64.zip` from [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) ([direct link](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip), about 55 MB), extract it anywhere (Chinese and spaced paths are supported) and double-click `GoalTree.exe`. The app embeds WebView2, never opens an external browser and does not require Python.

On first launch, open **Model settings** in the bottom-left corner and fill in the general chat model (also used as Teacher) and the Student model. Keys are stored in `%LOCALAPPDATA%\GoalTree\models.json` and never written to the repository.

#### Option 2: from source

Python 3.10 or newer is required. The core runtime depends only on the standard library; no third-party install is needed.

```sh
git clone https://github.com/JunyangLian/GoalTree.git
cd GoalTree
python -X utf8 -m goaltree.web --cwd path/to/workspace --port 8765 --open
```

Open `http://127.0.0.1:8765`. The service binds to loopback only; workspace state lives in `.pico/` inside that folder and is not committed by default.

#### Model configuration

Copy [`.env.example`](.env.example) to `.env` in the repository root and fill in only the providers you use. For an OpenAI-compatible service:

```dotenv
PICO_OPENAI_API_BASE=https://api.example.com/v1
PICO_OPENAI_MODEL=your-model
PICO_OPENAI_API_KEY=your-key
PICO_OPENAI_API_FORMAT=chat_completions
```

Anthropic-compatible endpoints and a local Ollama server (`--host`) are also supported. Keys are read only from the local environment or Git-ignored configuration. See the [workbench guide](docs/local-web-workbench.md) for details.

#### Offline demos (no API key)

Both entry points use a scripted model, real tools and real approvals. They send no model requests and are meant to show the interaction and boundaries before you configure a provider.

```sh
# Task tree, execution and per-action approval
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# Teacher demonstration -> rule admission -> small-model reuse
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open
```

The first demo builds a material-organizing task tree: the planning request raises an approval first, and the tree is written only after you allow it. Running a task then approves file writes and the verification command step by step. The second shows a teacher rule blocked by replay challenges, then a compliant candidate published and applied to a new batch. Both are fixed fixtures and **do not represent model planning or repair capability**.

### How it works

```mermaid
flowchart LR
  subgraph Local["Local interface"]
    UI["Web / desktop window"]
  end
  subgraph Service["Local service · 127.0.0.1 only"]
    API["HTTP · CSRF and Origin checks"]
    RUN["Single task runner"]
  end
  subgraph Runtime["Agent runtime"]
    COORD["Goal coordination session"]
    TASK["Independent task context"]
    CTX["Context budget and retrieval"]
    TOOLS["Tool registry · validation · approval"]
  end
  subgraph State["Local state .pico/"]
    GOALS[("GoalStore · SQLite")]
    RUNS[("Run records and evidence")]
  end
  MODEL["Model service"]
  PRIV["Privacy policy and audit"]
  UI --> API --> RUN --> COORD
  COORD -->|"run_task"| TASK
  TASK --> CTX
  CTX --> PRIV
  PRIV -->|"allow"| MODEL
  TASK --> TOOLS
  TOOLS --> GOALS
  TOOLS --> RUNS
  COORD --> GOALS
```

Key design decisions:

- **The coordinator never edits files.** The goal-coordination session maintains the task tree and dispatches `run_task`. Writes, commands and verification happen in the task's independent context, with the same path checks, content-version checks and approvals.
- **State and audit share one transaction.** GoalStore writes task-tree changes and audit events in a single SQLite transaction. `revision` guards concurrency and `spec_version` marks requirement versions, so an old output cannot pass as acceptance of a new specification.
- **Verification comes from tool events.** "Verification passed" appears only when the exact command ran, returned 0 and the tool finished normally. If files change afterwards, the UI reports that re-verification is required.
- **Context is layered.** An upper layer bounds handoffs with versioned records; a lower layer manages the window with fixed thresholds and retention rules. If protected content exceeds the hard budget, the run stops instead of silently replacing it with a summary.
- **Privacy checks run before dispatch.** Model calls, remote embeddings, search and fixed MCP requests all pass through one decision layer. `core` data never leaves the machine, and images that cannot be inspected are blocked.

### From demonstration to reuse

```mermaid
flowchart LR
  A["Strong model completes one demonstration"] --> B["Independent acceptance"]
  B --> C["Freeze as a versioned workflow"]
  C --> D{"Process a new task of the same kind"}
  D -->|"Deterministic steps"| E["Code execution"]
  D -->|"Local judgement needed"| F["Small-model extraction"]
  F --> G["Host validates each item"]
  G -->|"Pass"| E
  G -->|"Invalid or conflicting"| H["Conditional strong-model escalation"]
  H --> E
  E --> I["Evidence and independent scoring"]
```

Once a workflow is frozen, deterministic steps make no model calls. Only fields that need local judgement go to a small model, and the host validates every item. Candidate rules must pass fixed replay challenges before publication; failing candidates stay isolated.

For after-sales review, with the same frozen workflow hash, the same models (Ark DeepSeek + SiliconFlow Qwen) and 12 fixed scenarios:

| Group | Strict pass | Item-level correct | Correct by Qwen alone | DeepSeek escalations | Execution tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original D: Qwen extraction + escalation | 12/12 | 18/18 | 0/18 | 12 | 8,718 |
| Fixed D: Qwen extraction + code decision | 12/12 | 18/18 | 18/18 | 0 | 3,561 |

The fix only normalizes output and validates each item; the scorer was not relaxed. Tokens are the sum of reported usage in both groups. Qwen ran on a free tier and was rate-limited; the fixed group's P50 was 50.5 seconds, reflecting that tier rather than quality. See the [after-sales case study](docs/case-study-retail-after-sales.md) and [repair notes with reproduction commands](docs/retail-workflow-fixes.md).

Teacher rules are admitted the same way. A real DeepSeek-generated `unique_sku_only` rule still held back an item whose source record explicitly named line 2; paired host replay marked it `candidate_regression` and kept it isolated. A candidate that supports source line numbers passed both challenges and was published. Evidence: [admission notes](docs/retail-workflow-fixes.md) and [HTTP admission record](docs/workbench-fix-evidence.json).

### Project layout

```text
GoalTree/
├── pico/                  # Agent runtime and local workbench
│   ├── agent_loop.py      # Model-tool loop, budgets and stop conditions
│   ├── workbench.py       # Goal/task tools and approval surface
│   ├── goals.py           # GoalStore: tree, versions and audit events
│   ├── runtime.py         # Per-run state machine and persistence
│   ├── context_manager.py # Context layers and budgets
│   ├── privacy.py         # Data levels and pre-dispatch checks
│   ├── windows_sandbox.py # Optional AppContainer verification
│   ├── repeatable.py      # Freezing, candidate admission and reuse
│   ├── *_flow.py          # Ten executable workflows
│   └── web.py             # Local HTTP service and web assets
├── goaltree/              # Public entry points: CLI, web, desktop, privacy
├── assets/                # Brand artwork and UI screenshots
├── benchmarks/            # Task families, frozen workflows and replays
├── docs/                  # Design, acceptance and evidence documents
├── examples/              # Runnable example workspaces
├── scripts/               # Demos, evaluations and release scripts
├── tests/                 # pytest and frontend behavior tests
├── build_windows.ps1      # PyInstaller portable build
└── pyproject.toml         # Package definition with no runtime dependencies
```

Design notes: [multi-goal architecture](docs/goaltree.md), [context layers](docs/context-layers.md) and [privacy boundary](docs/privacy-boundary.md).

### Tests and verification

```sh
# Python tests (including pytest wrappers around frontend behavior)
python -X utf8 -m pytest -q

# Frontend behavior tests
node --test "tests/*.test.cjs"
```

The repository contains 124 pytest test files and 8 frontend test files; the frontend suite runs 71 tests covering polling, workspace switching, the task tree, the extension panel and Markdown rendering. Portable build and acceptance records are in [portable-acceptance.json](docs/portable-acceptance.json).

One caveat: these tests cover host behavior, protocol regressions and fixed scenarios. They are not a correctness rate for arbitrary model tasks. Results depend on the system commands and runtimes available on the machine; per-task results of the fixed benchmark are whatever the run reports. Real-model results are recorded per task family and never mixed with offline fixtures.

### Extensions

The **Plugins** panel on the left has three tabs — plugins, skills and MCP — and enables them per workspace:

- **Three plugin packs and seven skills are enabled by default**: Goals & reports, Research, and Superpowers development troubleshooting. The catalog contains 12 plugins, 13 skills and 9 search/MCP entries in total.
- **Skills load on demand.** Catalog metadata enters the context; bodies are loaded through `load_skill` and checked against a frozen hash. Disabling a pack rejects later loads.
- **MCP is read-only.** Remote clients such as Context7 and GitHub are off by default, use fixed endpoints and keep credentials in the host environment. The local documentation MCP only reads the current workspace.
- **Nothing installs automatically.** Opening the panel only reads local directories; it does not go online, install software or call a model.

See the [extension guide](docs/extensions.md).

### Known limits

- **Local single-user tool.** There is no multi-user permission model, concurrent task queue or remote access; one service runs one agent at a time.
- **Folder isolation is not an OS sandbox.** AppContainer covers only the fixed verification command and fails closed. The general host path has no OS-level isolation.
- **Privacy is a policy layer.** It is not a semantic detector for arbitrary secrets and not a compliance certification. Inline images that cannot be inspected are blocked, and v1 labels only escalate.
- **A passing verification command is not proof of correctness.** It only proves what that command covers; test scope and whether a fix matches the request still need human review.
- **Scale limits.** 32 goals, 500 tasks and 50 relation levels per workspace. The relationship map has no virtualized layout, so large trees require zooming and scrolling.
- **The portable build does not bundle Python.** Custom verification commands that need `python` still rely on the system PATH. AppContainer and Docker/Git-based evaluation are not verified in the portable package.

### Roadmap

The following items exist only as design notes or staged validation and are not shipped capabilities:

- **Public benchmark and container backend.** A reproducible evaluation on a fixed SWE-bench Lite subset is planned and needs an isolated container runtime, which is not yet confirmed on the development machine. See the [benchmark design draft](docs/benchmark-program-v0.1.md).
- **Process benchmark.** Tasks with process gold standards for long workflows, cross-session work and repository changes, scored independently and never mixed with historical runs.
- **More real task families.** The ten workflows cover materials, ledgers, procurement, scheduling, tickets, quality and after-sales scenarios. New families require demonstration, acceptance and replay challenges first.

### Contributing

There is no separate `CONTRIBUTING.md` yet. Before submitting, run at least:

```sh
python -X utf8 -m pytest -q
node --test "tests/*.test.cjs"
```

Do not commit `.env` files, API keys, `.pico/` run state, evaluation scratch directories or private traces. For behavior changes, add a test or an acceptance record; for changes to privacy, approval or execution boundaries, describe how you verified them in the pull request. Report problems through [Issues](https://github.com/JunyangLian/GoalTree/issues).

### License and provenance

The repository currently has **no LICENSE file at the root**. The agent harness core comes from [Pico](https://gitee.com/htxoffical/pico); the source archive received did not include a standalone license, so this project did not add an MIT or other license to inherited code. Use and redistribution of upstream code remain subject to the original author's authorization. See [UPSTREAM_NOTICE.md](UPSTREAM_NOTICE.md).

The brand mark is original to this project. Bundled skills include a trimmed Chinese adaptation of [Superpowers](https://github.com/obra/superpowers) (MIT), preserving authorship, license, original text and the adapted hash. Third-party icons identify their services and imply no endorsement.

### Related projects

- [GoalTree-Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark): task families, adapter protocol, scoring tools and independent evidence.
- [Pico](https://gitee.com/htxoffical/pico): upstream source of the GoalTree agent harness.
