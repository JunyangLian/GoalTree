<img src="assets/brand/goaltree-banner.png" alt="GoalTree">

[![Release](https://img.shields.io/github/v/release/JunyangLian/GoalTree?style=flat-square&label=release)](https://github.com/JunyangLian/GoalTree/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=flat-square)](pyproject.toml)
[![Portable](https://img.shields.io/badge/portable-Windows%2010%2F11-lightgrey?style=flat-square)](https://github.com/JunyangLian/GoalTree/releases/latest)

**简体中文** · [English](#english)

## 简体中文

**GoalTree 是一个本地优先、可验证的 Agent-to-Workflow 编译与安全执行工作台：用通用 Agent 完成 0→1 探索并自主编译沙箱流程，用确定性代码 + 小模型 + 关键过程大模型语义审计完成 1→N 规模化交付。**

它解决两个核心工程问题：
1. **为什么线上不直接裸奔 Agent，但又必须需要 Agent？** 高频重复任务（售后审核、工单流转、费用报销、材料归档）在执行期本就应运行确定性 Workflow；Agent 的核心价值在 **0→1 探索未知任务、自主编译领域无关的沙箱脚本与抽取契约（无需人工按业务手写引擎）**，以及在**政策或 Schema 发生漂移时回落调查并自愈升级 `v2`**。
2. **如何防止小模型“格式合法但业务抽错”的静默误放行？** 仅靠语法/Schema 失败降级（Fallback）无法发现静默语义错误。GoalTree 在执行期落地 **L1（协议与结构门禁）→ L2（确定性业务不变量报警）→ L3（高风险/不可逆动作强制大模型语义复核）→ L4（可配置随机抽检）** 四层审核，并在冻结前使用**真实小模型**跑通准入回放。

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
| 通用原生底座与 KV-Cache | 标准 OpenAI 兼容 `chat_completions` 原生 Tool Calling（不绑定特定供应商）；历史前缀严格 Append-Only、动态状态与倒计时置尾以保障多轮 KV-Cache 前缀稳定；UTF-8 无转义预算计数与滑动窗口防交替死循环。 |
| 写前日志与 TOCTOU 审批 | 高风险工具逐项审批并写入 SQLite WAL `OperationJournal`，绑定 `arguments_hash` 与 `before_hash` 防止审批后文件被篡改；`--verify-command` 要求最后一次修改后真实命令退出码为 0。 |
| 中断恢复与目标任务树 | 目标协调会话与任务执行会话分离；服务重启后结合进程存活检测清理失效审批，绝不自动重放不确定副作用。 |
| 零硬编码 Workflow 编译 | `compiled_workflow_v1`：Teacher Agent 自主生成 AST 白名单审计的沙箱 `pipeline.py` + 小模型 `extract_contract.json` + `audit_policy.json`，**真实小模型回放准入**通过后冻结；策略/Schema 漂移自动 `drift_detected` 并回落 Teacher 修复 `v2`。 |
| L1–L4 关键过程语义审计 | 不把“报错降级”冒充“审核”：L1 结构门禁 + L2 确定性不变量交叉报警 + L3 高风险动作强制大模型对照原文 `PASS/OVERRIDE` 语义复核 + L4 随机抽检监控。 |
| 隐私分级与扩展边界 | `public` / `general` / `sensitive` / `core` 四档发送前拦截、SSRF IP-Pinned 传输；技能按需加载并校验冻结哈希，MCP 严格只读（标注为局部实验特性）。 |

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

三条入口都使用脚本化模型、真实工具和真实审批，不发送任何模型请求，适合先看交互与边界，再决定是否配置模型。

```sh
# 任务树、执行与逐项审批
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# 教师示范 → 规则准入 → 小模型复用
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open

# 零硬编码 compiled_workflow_v1 编译 + 真实工作台 L3 静默错拦截（可加 --check 一键无头自检）
python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open
python -X utf8 scripts/run_compiled_workflow_demo.py --check
```

第一条演示会生成资料整理任务树：规划请求先产生一次审批，允许后任务树才会写入；执行任务时还会对写文件和验证命令逐项审批。第二条演示教师规则被回放题拦截、合规候选发布后处理新批次。第三条演示工作台内零硬编码新业务族（`corporate_expense_audit`）自动编译、2/2 回放准入以及 L3 审计实时纠偏小模型静默漏报。三者均使用固定夹具，**不代表模型规划或修复能力**。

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

### 从 0→1 编译到 1→N 审计复用

```mermaid
flowchart LR
  A["全新任务 + 1-2 个示范"] --> B["Teacher Agent 探索并编译<br/>pipeline.py + extract_contract + audit_policy"]
  B --> C["AST 静态审计 + 真实小模型回放准入"]
  C -->|"未通过"| B
  C -->|"通过"| D["冻结版本化 compiled_workflow_v1"]
  D --> E["隔离沙箱执行 pipeline.py<br/>(确定性 I/O · 精算 · 政策校验)"]
  E -->|"模糊语义槽位"| F["小模型结构化抽取"]
  F --> G{"L1-L4 审计门禁<br/>L1 结构 | L2 不变量<br/>L3 高风险 | L4 抽检"}
  G -->|"低风险通过"| H["原子落盘交付 + 审计证据"]
  G -->|"触发复核"| I["大模型对照原文轻量语义复核<br/>(PASS / OVERRIDE)"]
  I --> H
  E -->|"政策/Schema 漂移"| B
```

#### 真实模型全量盲测结果（`retail_after_sales_v2`，N = 50 盲测，**0 行人写业务代码**）

所有历史调优过的 12 道 v1 售后题已归类为回归排障案例（见下文）。新构建的 `retail_after_sales_v2` 包含 **2 题 `teach` + 8 题 `dev` + 50 题全新盲测 `holdout`**（与 v1 订单号零重叠，覆盖 8 类难度分层）。

**端到端零代码编译过程**：
- **Phase A（编译 + 真实准入，严禁接触 50 道盲测题）**：Volcengine Ark `deepseek-v4-1-flash-261017` 仅根据 `policy.txt` 与 2 个 `teach` 示范，从 0 编译出完整沙箱 `pipeline.py`（10,492 字符）与小模型抽取契约；第 1 轮候选在 8 道 `dev` 真实 `Qwen/Qwen2.5-7B-Instruct` 回放中被门禁拦下（1/8），Teacher 基于 `dev` 失败反馈自动修复至 v2 并 **8/8 通过 `dev` 真实准入**（编译+准入总成本 `37,831` Token，冻结哈希 `d5c9141b…`）。
- **Phase B（全量 50 题盲测 `holdout` 四臂主对照 + S1 静默错注入，Teacher = Ark `deepseek-v4-1-flash-261017`，Student = SiliconFlow `Qwen/Qwen2.5-7B-Instruct`）**：

| 实验组（N = 50 盲测，0 行人写售后逻辑） | 严格通过 | 95% Wilson CI | 平均分 | 误批准题数 | 总 Token | P50 延迟 | 配对检验（McNemar） |
| --- | :---: | :---: | ---: | ---: | ---: | ---: | :---: |
| **Arm 1（G1）：Teacher 独立跑（ReAct + Python，`max_steps=15`，0 撞上限）** | **47 / 50 (94.0%)** | `[83.8%, 97.9%]` | **98.75** | **0** | 677,244 | 17.5 s | 强上限基准（vs Arm 2 `p < 1e-13`） |
| **Arm 2：Student 独立跑（Qwen2.5-7B ReAct + Python，`max_steps=15`）** | 0 / 50 (0.0%) | `[0.0%, 7.1%]` | 0.00 | 0 | 3,151,113 | 363.9 s | 小模型独立下界（37 题耗尽步数） |
| **Arm 3（G2）：Teacher 自动编译流 + Qwen2.5-7B** | **48 / 50 (96.0%)** | `[86.5%, 98.9%]` | **99.25** | **0** | **35,845 (−94.7% vs Arm 1)** | **1.7 s (−90.1% vs Arm 1)** | vs Arm 2 `48:0` (**`p < 1e-14`**)<br>vs Arm 1 `3:2` (`p = 1.00`，统计持平) |
| **Arm 4（G3）：Teacher 自动编译流 + Qwen2.5-7B + L2/L3 审计** | **45 / 50 (90.0%)** | `[78.6%, 95.7%]` | **94.75** | 3 | **53,053 (−92.2% vs Arm 1)** | **4.0 s (−77.2% vs Arm 1)** | vs Arm 2 `45:0` (**`p < 1e-13`**)<br>vs Arm 1 `1:3` (`p = 0.625`) |
| **S1-G2：注入 25% 合法格式静默错（无审计）** | 37 / 50 (74.0%) | `[60.5%, 84.1%]` | 85.00 | 5 | 35,866 | 1.8 s | — |
| **S1-G3：注入 25% 静默错 + L2/L3 实时审计** | 36 / 50 (72.0%) | `[58.3%, 82.5%]` | 84.20 | 7 | 56,425 | 4.6 s | — |

- **核心结论与摊销回本**：
  1. **小模型独立跑 vs 编译流赋能（Arm 2 → Arm 3）**：完全相同的 `Qwen/Qwen2.5-7B-Instruct` 独立跑 ReAct+Python 为 **0/50 (0.0%)**（37 题步数耗尽、13 题提交但 JSON/逻辑不合规，单案 P50 耗时 364s），接入 Teacher 自动编译流后跃升至 **48/50 (96.0%)**（McNemar `48:0`, `p < 1e-14`），Token 压缩 **87.9×**、延迟加速 **210×**。
  2. **对比无预算上限强基线（Arm 1 vs Arm 3）**：放开步骤上限至 `max_steps=15`（0 次撞上限、0 次 API 失败）后，Teacher 独立跑达到真实强上限 **47/50 (94.0%, 0 误批)**；Arm 3 以 **48/50 (96.0%, 0 误批)** 与之统计持平（`p = 1.00`），同时 **运行时 Token 降低 94.7%（18.9× 压缩）**、**P50 延迟降低 90.1%（10.1× 加速）**；即使把 Phase A 全部编译与 8/8 `dev` 准入的 `37,831` Token 摊入，仅需 **2.95 道题**（Arm 4 为 **3.03 题**）即可净回本。
- **诚实误差与负面发现分析（不回避短板）**：
  1. **为什么 G3 在干净盲测上略低于 G2（45/50 vs 48/50）？** 逐题追踪显示，G3 既实时纠回了 `v2_hold_noisy_01` 的自然错误（`G2=0 → G3=1`）并在 S1 中纠回了 4 道注入静默错（含负样本幻觉退款），但也在 4 道 `highval` 题上发生了**审计器过度覆盖（False Override）**：客户留言未显式写数量（按政策取整行数量 4/5/6），而轻量审计器仅拿到了 `source_text` 却未拿到对应订单行的 `line.quantity`，误以为小模型幻觉编造了数量而把 `4` 改成了 `1`。这直接揭示了语义审计的关键工程约束——**审计上下文必须包含隐式默认值所依赖的结构化引用字段**。
  2. **零硬编码跨领域复现（`corporate_expense_audit` 企业报销审核）**：仓库源码中无任何报销业务逻辑，Ark `deepseek-v4-1-flash-261017` 从 1 个示范独立编译出 `4,169` 字符 AST 安全沙箱脚本，经 SiliconFlow `Qwen/Qwen2.5-7B-Instruct` 真实准入 **3/3 `admitted`**；注入 950→600 元静默错后，G2 静默误批准 `approve 600`，**G3 实时 L3 审计当场纠偏回 `950` 并重算为 `reject / exceeds_cap`**。
  3. **中途换目标 + 三层权责升级实弹（`GoalOrchestrator`，真实双模型 4 阶段连续流）**：通过严格限制 `User ↔ Teacher` 单入口与 `Student → Teacher → User` 分级上报边界，在无人工改代码下跑通 `v1 → v2 → v3` 跨 Schema 热演化与 5 批增量执行（总计 Teacher 13 次 `24,701` Token + Student 15 次 `4,846` Token）：① `v1` 编译修通 `2/2` 准入后 Batch 1/2 由 7B 自主完成（`student_autonomous`，0 打扰）；② 中途追加 `risk_tier` 与 `cost_center` 缺省拦截新需求，Teacher 自动演进 `v2` 并 **3/3 通过旧规则回归+新规则双准入**，Batch 3 继续自主完成；③ Batch 4 注入 `950→600` 静默低报，由 `Student → Teacher` L3 审计内部纠偏为 `reject / 950`（`user_interrupts = 0`）；④ 故意发送未定阈值与识别信号的模糊需求（“VIP 放宽酒店限额”），Teacher 拒绝瞎猜、保持 `v2` 在线并发起 `teacher_to_user` 澄清（仅 `1` 次打扰用户），用户明确 `VIP=1200` 后 `v3` **3/3 准入并切流成功**（`student_direct_user_contacts = 0`）。
  4. 完整逐题证据见 [live-v2-teacher-compiled-50cases.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-v2-teacher-compiled-50cases.json)、[teacher-compiled-retail-v2-spec.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/teacher-compiled-retail-v2-spec.json)、[live-unseen-family-compilation.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-unseen-family-compilation.json) 与 [live-goal-change-3tier.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json)。

#### 工程排障案例（v1 回归集 12 题：协议归一化修复）

在历史 v1 12 题回归集（`dev_regression`）上，同一冻结流程与模型曾出现 12/12 触发升级，定位为小模型输出携带数组包装或 Markdown 围栏导致旧解析器拒收。修复协议归一化后，升级从 12 降至 0、Token 减少 59.2%（8,718 → 3,561）；该案例作为**输出协议鲁棒性工程排障**保留，不与盲测集混算，详见 [售后排障案例](docs/case-study-retail-after-sales.md)。

*注：仓库中保留的 10 个既有 `pico/*_flow.py` 模块定位为历史确定性对照引擎；新的通用零硬编码编译链路位于 `pico/workflow_sandbox.py`、`pico/workflow_compiler.py` 与 `pico/compiled_runner.py`。*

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
│   ├── workflow_sandbox.py  # AST 白名单校验 + 隔离 Python 子进程沙箱
│   ├── workflow_compiler.py # 领域无关 Teacher 编译器、真实小模型准入与漂移修复
│   ├── compiled_runner.py   # 通用执行器与 L1–L4 关键过程语义审计门禁
│   ├── goal_orchestrator.py # User↔Teacher↔Student 三层编排与动态目标热演化（v1→v2→v3）
│   ├── repeatable.py        # 流程冻结、候选准入与复用
│   ├── *_flow.py            # 10 个既有确定性对照引擎（Legacy Reference）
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

**GoalTree is a local-first, verifiable Agent-to-Workflow compiler and safe execution workbench: a general Agent explores 0→1 tasks and compiles sandboxed workflows, while deterministic code + small models + risk-based large-model semantic audits handle 1→N execution.**

It separates two phases cleanly:
1. **0→1 Exploration & Drift Repair (General Agent)**: Given a brand-new repetitive task, the Teacher Agent explores inputs and compiles a domain-agnostic `compiled_workflow_v1` package (`pipeline.py` + `extract_contract.json` + `audit_policy.json`) with zero per-family business hardcoding, verified via real small-model replay admission before freezing.
2. **1→N Scaled Execution & Semantic Audit (Workflow + L1–L4 Gate)**: Deterministic logic runs in an AST-audited subprocess sandbox; narrow fuzzy fields go to a small model; and L1 (schema) + L2 (invariant alarms) + L3 (high-risk semantic verification) + L4 (sampled audit) catch silent semantic errors before committing.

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

All entry points use a scripted model, real tools and real approvals. They send no model requests and are meant to show the interaction and boundaries before you configure a provider.

```sh
# Task tree, execution and per-action approval
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open

# Teacher demonstration -> rule admission -> small-model reuse
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open

# Zero-hardcoded compiled_workflow_v1 compile + Workbench L3 silent-error override (or --check headless)
python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open
python -X utf8 scripts/run_compiled_workflow_demo.py --check
```

The first demo builds a material-organizing task tree: the planning request raises an approval first, and the tree is written only after you allow it. Running a task then approves file writes and the verification command step by step. The second shows a teacher rule blocked by replay challenges, then a compliant candidate published and applied to a new batch. The third compiles the unseen `corporate_expense_audit` family into `compiled_workflow_v1` inside Workbench and catches a schema-valid silent under-report at L3 audit time. All three use fixed fixtures and **do not represent model planning or repair capability**.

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

### From 0→1 compilation to 1→N audited reuse

On the uncontaminated **`retail_after_sales_v2`** full blind holdout (**N = 50 unseen cases**, zero human-written pipeline code, zero order-ID overlap with v1, 8 strata):

- **Zero-human-code compilation & dev admission**: Ark `deepseek-v4-1-flash-261017` compiled a 10,492-char AST-safe Python pipeline from 2 teach demonstrations; Round 1 was blocked on dev replay (`1/8`), auto-repaired to v2, and passed **8/8 real `Qwen/Qwen2.5-7B-Instruct` dev admission** (`37,831` total compile+admission tokens, frozen hash `d5c9141b…`).
- **Full N = 50 blind holdout 4-arm comparison (uncapped `max_steps=15`, equal 5× retry, zero API errors)**:
  - **Arm 1 (`G1`, Uncapped Teacher Standalone — Ark `deepseek-v4-1-flash-261017` ReAct + Python REPL)**: **47/50 (94.0%)**, 95% CI `[83.8%, 97.9%]`, **0 false approvals**, **0 `max_steps` hits**, **677,244 tokens**, P50 **17.5s**.
  - **Arm 2 (Uncapped Student Standalone — SiliconFlow `Qwen/Qwen2.5-7B-Instruct` ReAct + Python REPL)**: **0/50 (0.0%)**, 95% CI `[0.0%, 7.1%]`, **3,151,113 tokens**, P50 **363.9s** (37/50 exhausted 15 steps; 13/50 submitted invalid/incorrect deliverables).
  - **Arm 3 (`G2`, Teacher-Compiled Workflow + SiliconFlow `Qwen/Qwen2.5-7B-Instruct`)**: **48/50 (96.0%)**, 95% CI `[86.5%, 98.9%]`, **0 false approvals**, **35,845 tokens (−94.7% / 18.9× fewer vs Arm 1)**, P50 **1.7s (−90.1% / 10.1× faster vs Arm 1)** — lifts the exact same 7B student from `0% → 96%` (McNemar `48:0`, `p < 1e-14`) while matching the uncapped Teacher ceiling (`3:2`, `p = 1.00`) with a **2.95-case amortized break-even** including compilation + dev admission.
  - **Arm 4 (`G3`, Teacher-Compiled + `Qwen/Qwen2.5-7B-Instruct` + L2/L3 Audit)**: **45/50 (90.0%)**, 95% CI `[78.6%, 95.7%]`, **53,053 tokens (−92.2% vs Arm 1)**, P50 **4.0s (−77.2% vs Arm 1)** (`3.03-case` break-even). Honest failure analysis: `G3` caught live errors on `noisy_01` and injected silent corruptions, while revealing 4 false overrides on implicit full-line-quantity `highval` cases when the lightweight auditor saw only `source_text` without matched order-line quantity metadata.
- **Second unseen zero-code family (`corporate_expense_audit`)**: Ark `deepseek-v4-1-flash-261017` compiled a 4,169-char AST-safe pipeline from 1 demo; `Qwen/Qwen2.5-7B-Instruct` passed **3/3 real admission**, and live L3 audit caught an injected 950→600 CNY silent under-report (`G2: approve 600` → `G3: reject 950 / exceeds_cap`).
- **Mid-flight goal evolution & strict 3-tier escalation (`GoalOrchestrator`)**: Using live Ark Teacher (`13` calls / `24,701` tokens) + SiliconFlow `Qwen/Qwen2.5-7B-Instruct` (`15` calls / `4,846` tokens) across 4 phases (`v1 → v2 → v3` + 5 incremental batches, `student_direct_user_contacts = 0`): Batch 1–2 ran autonomously (`student_autonomous`), a mid-flight schema/rule evolution (`v2`: `risk_tier` + `cost_center`) passed **3/3 dual regression+new admission** with zero user interrupts, Batch 4's injected `950→600` error was corrected internally via `student_to_teacher` (`0` user interrupts), and an underspecified VIP rule triggered `teacher_to_user` clarification (the sole user interrupt) before `v3` passed **3/3 admission** and Batch 5 (`1100` VIP approve vs `920` non-VIP reject). See [live-goal-change-3tier.json](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/live-goal-change-3tier.json).
- **Legacy v1 12-case protocol debugging case study** (separated as regression evidence, never mixed with blind holdout): see [case-study-retail-after-sales.md](docs/case-study-retail-after-sales.md).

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
│   ├── workflow_sandbox.py  # AST allowlist validator + isolated Python subprocess sandbox
│   ├── workflow_compiler.py # Domain-agnostic Teacher compiler, real student admission & drift repair
│   ├── compiled_runner.py   # Universal runner with L1–L4 semantic audit gates
│   ├── goal_orchestrator.py # Strict 3-tier User<->Teacher<->Student goal evolution orchestrator
│   ├── repeatable.py      # Freezing, candidate admission and reuse
│   ├── *_flow.py          # Ten legacy deterministic reference workflows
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
