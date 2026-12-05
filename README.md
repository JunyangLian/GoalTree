# GoalTree · 本地目标规划与执行 Agent

GoalTree 是一个只绑定本机的目标/任务 Agent 工作台。每个文件夹是独立 Workspace，可包含多个 Goal；每个 Task 保留独立执行上下文、产出、版本与验收记录。模型通过外源 API 提供，工具调用、写入审批、验证命令、运行日志与恢复状态全部由本地宿主记录。

当前源码：`89912d4`。最近一次全量测试为 **1258 passed**（`2b7b53f`）；恢复证据改动相关 **76 passed**，全量待里程碑统一重跑。仓库不再维护本地小模型训练链路。

## 当前能力

- **目标与任务树**：对话中规划 Goal/Task，任务节点保存验收条件、依赖、版本与产出；运行中的修改受版本校验，旧规格产出不会自动满足新要求。
- **独立任务执行**：每次任务使用独立上下文与会话，支持审批、取消、步数预算与最终回答校验。
- **写入前操作日志**：风险工具在执行前记录 `awaiting_approval → executing → completed`；进程中断后不会自动重放未知操作。
- **重启恢复**：服务重启后可发现中断任务、失效审批与未决操作；已确认完成的写入不会重复执行，未决操作需人工核对。
- **继续任务**：可继续已结束任务；宿主把“文件已变更/无法核实”的短证据放入受保护的上下文段，文本与原生通道同源；中断任务的恢复入口在界面展示（已完成任务的继续目前通过 API）。
- **执行中提交新要求**：任务运行期间提交的要求会被保存为“待应用”，结束后可一步应用，无需重新输入。
- **可验证完成**：配置 `--verify-command` 后，最近一次修改之后没有真实退出码 0，任务不能以完成态收尾；被宿主阻止的写入会标记为 `operation_blocked`。
- **本地工作台**：Python 标准库 HTTP 服务 + 原生 HTML/CSS/JS，无前端构建依赖；审批、差异、退出码、运行记录与恢复面板可视化。
- **自带 Agent benchmark**：15 个可重放场景，覆盖审批断连/超时、重启恢复、结果已持久化、并发宿主、执行中改要求、跨会话继续与预算压力。

## 快速开始

需要 Python 3.10 或更高版本。

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e .
Copy-Item .env.example .env
```

在本地 `.env` 填写模型凭据（不要提交到仓库）。OpenAI 兼容端点示例：

```dotenv
PICO_PROVIDER=openai
PICO_OPENAI_API_BASE=https://ark.cn-beijing.volces.com/api/v3
PICO_OPENAI_API_FORMAT=chat_completions
PICO_OPENAI_MODEL=deepseek-v4-1-flash-261017
PICO_OPENAI_API_KEY=填写自己的Key
PICO_MAX_NEW_TOKENS=8192
PICO_APPROVAL_TIMEOUT=600
```

原生工具通道说明：当前产品只对 `api.deepseek.com`、硅基流动 DeepSeek 与智谱 GLM 自动启用 native tools；其它 OpenAI 兼容端点（例如上面的 Ark）默认使用文本工具协议。基准脚本可在评测入口显式启用同一套 native 会话，产品默认行为不变。

启动网页工作台：

```powershell
goaltree-web --cwd examples/interview-demo --port 8765 --open
# 或
python -m pico.web --cwd examples/interview-demo --port 8765 --open
```

Windows 也可双击 `start-web.cmd`。默认地址 **http://127.0.0.1:8765/**。左侧选择文件夹/目标，中间对话，右侧任务树；写入文件或执行命令前会显示审批卡片。

终端入口：

```powershell
goaltree --cwd examples/interview-demo --approval ask --max-new-tokens 8192
# 未安装命令时
python -m pico --cwd examples/interview-demo
```

带独立验收命令运行：

```powershell
goaltree-web --cwd examples/interview-demo --verify-command "python -B -m unittest discover -v"
```

验证命令必须由 Agent 在最后一次修改后用 `run_shell` 实际执行；仅声明“已修复”或测试文件通过不会改变完成状态。

## 使用流程

1. 选择 Workspace（一个本地文件夹），数据保存在其 `.pico/` 下。
2. 在对话中描述目标；Agent 可创建 Goal/Task、维护验收条件与依赖。
3. 风险操作弹出审批；允许后执行一次，拒绝则记录且不产生副作用。
4. 运行结束以“真实工具记录 + 验证命令/人工验收”判定，不以模型自述为准。
5. 任务树节点展示验收条件、产出、版本与近期变更。

## 恢复与继续

本地操作日志位于 `.pico/operations.sqlite3`，任务快照位于 `.pico/web/tasks/`。

| 状态 | 含义 | 重启后的处理 |
|---|---|---|
| `awaiting_approval` | 审批尚未完成，工具从未执行 | 仅当记录中的宿主进程已退出时关闭为 `abandoned_no_replay`；存活宿主的审批保持原状 |
| `executing` | 已开始执行，结果未持久化 | 保持未决，阻塞后续风险写入，需人工核对 |
| `uncertain` | 结果未知（如 Shell 超时） | 保持未决，需人工核对 |
| `completed` | 结果与 after-hash 已持久化 | 可作为“已完成”证据；继续任务不会重复执行 |
| `rejected / abandoned_no_replay` | 明确未执行 | 可继续新任务 |

界面恢复面板会列出中断任务、失效审批与待应用要求。跨会话继续时：

- 结束任务后、文件被外部修改，宿主仍会检测文件新鲜度；变更证据以短提示进入受保护的上下文段，文本与 native 请求都会收到。
- 证据分三态：**已变更**（附相对路径与重读要求）、**未变更**（不误报）、**无法核实**（明确提示重读后再决策）。
- 无法确认副作用的 `executing/uncertain` 操作不会被自动重放；通过 `POST /api/governance`（操作 ID、当前工作区哈希、核对原因）显式关闭。

## Agent Benchmark

自带可重放场景位于 `benchmarks/agent_scenarios/`，同一命令运行全部场景并输出可读结果与机器记录：

```powershell
python benchmarks/agent_scenarios/run_scenarios.py --out benchmarks/agent_scenarios/results/<批次>
python benchmarks/agent_scenarios/run_scenarios.py --only stale_continue_budget_dev,stale_continue_budget_holdout
```

场景覆盖：

- 审批期间客户端断连（批准/拒绝）
- 审批等待超时（超时 ≠ 用户拒绝）
- 写入后、结果持久化前宿主崩溃（未决核对）
- 结果已持久化、未交付给模型时宿主崩溃（确认完成、继续不重复）
- 审批展示期间宿主重启（恢复入口、原审批失效）
- CLI/Web 并发宿主（存活审批不被误关闭）
- 执行中修改交付要求（待应用队列）
- 跨会话继续 + 外部修改文件（含 8KB 前缀预算压力、未变更、无法核实）
- native 请求边界回归（证据进入实际请求且协议不变）

结果目录包含 `runs.jsonl`、`summary.json`；真实模型批次另含 `traces/`（首请求、运行轨迹与最终文件）。脚本化模型用于稳定重放宿主机制，不代表真实模型成功率。

已记录的批次：

| 批次 | 内容 |
|---|---|
| `20261204-after-fix-all` | 11/11，118 项检查（恢复 + 工作流场景） |
| `20261205-before-resume-evidence` | 3 个继续任务场景基线：0/3（证据未进入请求） |
| `20261205-after-resume-evidence` | 3/3（已变更、未变更、无法核实） |
| `20261205-single-repro` / `-holdout` | 单场景与预算压力留出变体 1/1 |
| `real-resume-ark-20261205` | 真实模型配对试跑 4/4（Ark `deepseek-v4-1-flash-261017`，15 请求，输入 71,256 / 输出 3,429 Token，场景耗时 47.3s） |

真实模型试跑入口：

```powershell
$env:PICO_PROVIDER='openai'
$env:PICO_OPENAI_API_BASE='https://ark.cn-beijing.volces.com/api/v3'
$env:PICO_OPENAI_MODEL='deepseek-v4-1-flash-261017'
$env:PICO_OPENAI_API_FORMAT='chat_completions'
$env:PICO_OPENAI_API_KEY='<key>'
python benchmarks/agent_scenarios/real_resume_trial.py --force-native --out benchmarks/agent_scenarios/results/real-resume-ark-<批次>
```

该试跑对比“带变更提示/省略提示”两种条件，记录首请求、是否先读、是否使用当前内容、用户编辑保留、外部验收、Token 与耗时。样本较小，且共享任务指令本身要求检查当前内容，不把结果解释为通用成功率。

## 仓库结构

```text
pico/                 Agent 运行时、工具、审批、恢复、Web 服务
goaltree/             GoalTree 入口（复用 pico）
pico/web_assets/      无构建依赖的网页界面
tests/                Python 与前端（node --test）回归
benchmarks/agent_scenarios/   自带 Agent benchmark 与证据批次
examples/             可运行的离线修复示例
docs/                 架构、上下文、恢复、隐私与评测说明
```

## 测试

```powershell
python -m pytest tests -q
node --test tests/web_poll.test.cjs
```

当前记录：`2b7b53f` 全量 **1258 passed**；本轮恢复证据改动后，相关测试 **76 passed**、前端 polling **13/13**。全量重跑在里程碑统一执行，不把历史测试数当作当前版本验收。

## 限制与证据口径

- 脚本化场景验证宿主机制；真实模型结果单独记录，不混算。
- 新版**没有**同工作区单宿主强制约束：重启清理按操作日志中的宿主 PID 判断存活；PID 复用时会保守地保持未决。
- `executing/uncertain` 只能人工核对，系统不会自动重放。
- 继续任务的变更证据最多列 4 个路径；超过部分未覆盖。
- 原生通道的自动启用取决于模型/端点白名单；其它端点默认文本协议，评测入口的强制 native 不代表产品默认行为。
- 隐私、审批、验证命令与只读边界不因恢复或评测入口放宽。

## 文档

- [项目架构](docs/goaltree.md) · [任务树视图](docs/task-tree-views.md) · [动态进度与验收](docs/dynamic-task-progress.md) · [文件夹工作区](docs/folder-workspaces.md)
- [分层上下文](docs/context-layers.md) · [上下文预算](docs/context-budgets.md) · [流式恢复](docs/stream-recovery.md)
- [外部执行环境](docs/execution-environments.md) · [隐私边界](docs/privacy-boundary.md) · [验证分 v1](docs/agent-score-v1.md)
- [Agent 场景基准说明](benchmarks/agent_scenarios/README.md)

2026-10/11 的历史评测、失败批次与专项报告保留在 git 历史与 `docs/` 中；本 README 只描述当前可复跑入口与最新证据。
