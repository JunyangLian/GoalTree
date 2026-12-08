# GoalTree

**面向重复性工作的通用 Agent。** 在本地工作台里规划目标、执行任务和验收交付。遇到一类需要反复处理的工作时，GoalTree 的研发方向是把一次经验证的示范固化成可执行流程，让后续任务从已有流程开始。

典型任务包括批量整理材料、核对台账、处理设备借用、排班和更新工单。

[快速开始](#快速开始) · [工作台文档](docs/local-web-workbench.md) · [GoalTree Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)

![GoalTree 工作台中的目标、任务树与验收记录](assets/screenshots/goaltree-task-tree-20261108.png)

## 当前公开版本

- **把目标拆成可验收的任务。** 按文件夹组织工作区，在任务树中记录依赖、验收条件和交付物。每个任务独立执行，保留自己的上下文和运行记录。
- **在执行前审批，在交付时验收。** 工作台展示风险操作审批、文件差异和命令结果。可以通过 `--verify-command` 要求 Agent 在最后一次修改后实际运行验收命令。
- **中断后带着证据继续。** 重启后可查看中断任务、失效审批和操作记录。结果未确认的操作须核对，继续任务时会提示重读已变更的文件。运行中提交的新会话要求也可保留，待当前任务结束后应用。

工作台只监听本机地址，工作区状态保存在本地 `.pico/`。使用外部模型时，任务上下文按配置发送至模型提供商。 [工作区与数据边界](docs/privacy-boundary.md)

## 快速开始

需要 Python 3.10 或更高版本。克隆后可直接启动脚本化演示，无需 API Key。

~~~sh
git clone https://github.com/JunyangLian/GoalTree.git
cd GoalTree
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open
~~~

选择「整理本地交付物」，发送「帮我规划资料整理与交付」，然后打开任务节点查看依赖和验收条件。演示使用临时工作区，规划响应由脚本提供，工具执行和审批走实际工作台。

### 接入真实模型

将 [`.env.example`](.env.example) 复制为仓库根目录的 `.env`，填写模型端点、模型名称与 API Key。使用 OpenAI 兼容服务时，填写 `PICO_OPENAI_API_BASE`、`PICO_OPENAI_MODEL` 和 `PICO_OPENAI_API_KEY`。把密钥留在本地。

~~~sh
python -X utf8 -m pico.web --cwd examples/interview-demo --port 8765 --open
~~~

也可以通过 `python -m pico --cwd examples/interview-demo --approval ask` 从终端运行。将 `--cwd` 换成自己的工作目录时，可在该目录或其上级目录放置模型配置。 [工作台配置](docs/local-web-workbench.md)

## 正在研发 · 可执行重复任务流程

1. **示范并验收。** 由强模型完成一次任务，记录输入、产物和验收依据。
2. **生成并冻结流程。** 将适用条件、确定性步骤、校验规则和异常分支保存为版本化规格。
3. **处理同类新任务。** 固定步骤交给程序执行，有变化的局部判断可交给小模型。超出适用范围或证据冲突的情况交给强模型或人复核。

可执行流程仍处于本地实验阶段。GoalTree Benchmark 对比强模型直做、小模型直做和流程复用，分别测量首次示范、流程生成、重复执行和复核的耗时与模型用量，同时用严格通过率、部分得分、误放行和误拦截衡量交付质量。 [重复任务评测协议](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/REPEATABILITY.md)

### 阶段性实验结果

下表取自本地 v0.4 对照，每个任务族在 6 个固定场景上运行 3 轮。耗时为单次执行的中位数，首次示范与流程生成的固定成本单独统计。

| 任务族 | 流程执行方式 | DeepSeek 直做 → 流程的严格通过 | 单次执行 P50 |
| --- | --- | ---: | ---: |
| 排班 | 程序执行 | 18/18 → 18/18 | 3.77 s → 0.80 s |
| 设备借用 | 程序执行 | 18/18 → 18/18 | 11.73 s → 0.84 s |
| 工单更新 | 程序执行 + DeepSeek 局部判断 | 15/18 → 18/18 | 9.80 s → 5.50 s |

排班和设备借用在流程冻结后的执行阶段调用模型 0 次。工单更新中，Qwen3.5-4B 做局部判断通过 10/18，剩余失败主要来自应执行的事件被暂缓。

在另一组独立意图复核实验中，8 个固定场景各运行 3 轮。与历史同题批次相比，加入 DeepSeek 复核的路径里，DeepSeek 初判组的严格通过从 12/24 升至 24/24，Qwen 初判组从 6/24 升至 15/24。复核仅针对拟采用流程的请求，初判已经暂缓的请求仍有错判。

## 复跑工作台场景

以下内置场景使用脚本化模型，验证宿主重启、审批恢复和续跑时重读文件等工作台行为。

~~~sh
python benchmarks/agent_scenarios/run_scenarios.py --only restart_with_pending_approval,stale_continue_budget_dev
~~~

更多场景与验收条件见 [工作台场景说明](benchmarks/agent_scenarios/README.md)。重复任务的题库、适配器协议和评分工具见 [GoalTree Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)。
