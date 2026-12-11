<img src="assets/brand/goaltree-banner.png" alt="GoalTree">

**面向重复性工作的通用 Agent。** 在本地工作台里规划目标、执行任务和验收交付。遇到一类需要反复处理的工作时，GoalTree 的研发方向是把一次经验证的示范固化成可执行流程，让后续任务从已有流程开始。

典型任务包括批量整理材料、核对台账、处理设备借用、排班和更新工单。

[一键演示](#一键演示无需-api-key) · [架构](#架构从示范到复用) · [售后结果](#售后审核量化结果) · [教师规则准入](#教师规则准入) · [面试案例](docs/case-study-retail-after-sales.md) · [工作台文档](docs/local-web-workbench.md) · [GoalTree Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)

![GoalTree 工作台中的目标、任务树与验收记录](assets/screenshots/goaltree-task-tree-20261108.png)

## 当前公开版本

- **把目标拆成可验收的任务。** 按文件夹组织工作区，在任务树中记录依赖、验收条件和交付物。每个任务独立执行，保留自己的上下文和运行记录。
- **在执行前审批，在交付时验收。** 工作台展示风险操作审批、文件差异和命令结果。可以通过 `--verify-command` 要求 Agent 在最后一次修改后实际运行验收命令。
- **中断后带着证据继续。** 重启后可查看中断任务、失效审批和操作记录。结果未确认的操作须核对，继续任务时会提示重读已变更的文件。运行中提交的新会话要求也可保留，待当前任务结束后应用。

工作台只监听本机地址，工作区状态保存在本地 `.pico/`。使用外部模型时，任务上下文按配置发送至模型提供商。 [工作区与数据边界](docs/privacy-boundary.md)

## 一键演示（无需 API Key）

需要 Python 3.10 或更高版本。两条入口都使用脚本化模型、真实工具和真实审批，不发送任何 API 请求。

### 1. 通用工作台：任务树、执行与审批

~~~sh
python -X utf8 scripts/run_goaltree_demo.py --port 8774 --open
~~~

打开后选择「整理本地交付物」，发送「帮我规划资料整理与交付」。预期现象：生成任务树；点开任务节点可看到依赖和验收条件；执行任务时对写文件和运行验证命令逐项审批；完成后再复核产物。演示使用临时工作区，刷新或重启不会污染本地文件。脚本是固定离线夹具，不代表模型规划或修复能力。

### 2. 材料归档：部分批准、暂缓与续跑

这一条是独立入口，使用冻结的 `material-archive-executable` 流程和真实 Workbench HTTP 服务。

~~~sh
cd GoalTree
python benchmarks/material_archive_v03/workbench_verify/replay_delivery.py --label post
python benchmarks/material_archive_v03/workbench_verify/browser_acceptance.py
~~~

- `replay_delivery.py`：5/5 通过，覆盖全部批准、部分批准、仅拒绝清单、继续任务、续跑前用户改动。
- `browser_acceptance.py`：启动真实 Workbench 和本机 Edge（Playwright），先批准 `archive/memos/d2.txt`、拒绝 `archive/receipts/d1.txt`，页面显示“已落盘 1 份，清单未提交”；点击“继续任务”后批准剩余写入和 `manifest.json`，显示“已落盘 3 份，清单已提交”。16/16 断言通过。
- 截图：[部分交付](benchmarks/material_archive_v03/workbench_verify/browser_partial.png) · [续跑完成](benchmarks/material_archive_v03/workbench_verify/browser_completed.png)；逐项证据在 [browser_acceptance.json](benchmarks/material_archive_v03/workbench_verify/browser_acceptance.json)。
- 已确认写入不会重复：续跑时相同归档标记为 `existing_verified`，不产生第二次写入；用户改动过的归档报冲突并保留用户内容。

### 3. 教师示范 → 冻结规则 → 小模型复用（售后审核）

~~~sh
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open
~~~

工作台右侧「重复流程运行」的流程：

1. **生成候选规则**：选择售后案例，教师完成草案并生成结构化提取规则。宿主校验规则字段，再把候选与基础流程分别用同一组固定 Worker 提取结果回放两道同 SKU 订单行题。验收区显示失败题目、受影响订单行、预期/实际决定和原因。
2. **发布通过的候选**：只有两道题的关键断言全部通过才允许发布；发布时核对候选哈希与验收记录。未通过候选保持隔离，不会进入可运行列表。
3. **使用流程处理新任务**：发布前执行入口默认选中基础流程；发布后可以选择新版本。Worker 按规则抽取诉求、商品、数量和证据，程序核对订单归属、政策、金额和证据。结果页显示规则版本/哈希、各步骤模型、升级原因、逐项状态和 Token。

规则只接受执行器支持的有限字段：`request_detection`、`evidence_types`、`line_selection`、`normalization`、`quantity_policy`。金额、身份、政策、审批和写入范围仍由宿主校验。负向示例使用上一轮真实冻结的 `unique_sku_only` 规则：源记录明确指定第 2 行时仍误暂缓，准入会拦截；正向示例改用 `source_order_line_for_duplicate_sku`，两道题通过后可以发布并运行。

离线证据链（无需 API Key）：

~~~sh
python -X utf8 scripts/verify_retail_workflow.py --out docs/retail-workflow-evidence.json
~~~

输出记录冻结版本与规则哈希、实际发给 Worker 的请求摘要、规则原文是否进入请求、执行轨迹中的 `rules_sha256`、逐项退款/暂缓结果。当前夹具结果：教师规则 `4f990d5f…`，示例流程 `6c6d9a58…`，M1 退款、M2 重复 SKU 暂缓。

真实模型通过环境变量启用，默认权重为 Teacher `deepseek-v4-1-flash-261017`、Worker `Qwen/Qwen3.5-4B`：

~~~sh
GOALTREE_TEACHER_MODEL=... GOALTREE_TEACHER_BASE_URL=... GOALTREE_TEACHER_KEY=...
GOALTREE_WORKER_MODEL=...  GOALTREE_WORKER_BASE_URL=...  GOALTREE_WORKER_KEY=...
~~~

真实售后使用 Teacher 和 Worker 各自的端点与 Key。通用聊天读取下面的 `.env` 配置。显式离线演示和注入的测试客户端优先于角色环境变量。默认的 Ark DeepSeek 与 SiliconFlow Qwen 在售后链路使用非思考模式生成结构化回复。

### 4. 隐私、续跑与上下文预算

- 售后示范、规则生成、回放、Worker 提取和升级调用都激活现有隐私作用域，按实际输入文件与模型目的地做发送前校验。`messages.json` 标为 core 时，外部目的地会在请求发出前被阻止，审计记录保留规则与字节数。
- 首次写入审批前持久化流程版本、输入目录与摘要、草案内容和哈希。拒绝写入、等待审批时宿主重启都可续跑；续跑核对原计划，输入变化和文件冲突直接拒绝，已存在的一致产物标记 `existing_verified`，模型调用为 0。
- 上下文预算沿用现有分段裁剪顺序；压缩可选上下文后仍超限时，在模型调用前返回“上下文预算不足”并记录预算、实际大小和裁剪项。

~~~sh
python -X utf8 scripts/verify_workbench_retail_fixes.py
~~~

该脚本通过真实 Workbench HTTP 入口验证六项：core 文件外发在发送前被阻止、获准数据可执行、负向候选被准入拦截、错误发布哈希被拒绝、拒绝后按原计划续跑且零模型调用、超预算请求在调用前停止。结果写入 [workbench-fix-evidence.json](docs/workbench-fix-evidence.json)。

## Windows 便携版

从 [Releases](https://github.com/JunyangLian/GoalTree/releases/latest) 下载 `GoalTree-windows-x64.zip`（[直接下载](https://github.com/JunyangLian/GoalTree/releases/latest/download/GoalTree-windows-x64.zip)，约 55 MB）后解压到任意目录（支持中文和空格路径），双击 `GoalTree.exe`。应用直接打开 GoalTree 工作台，界面通过系统 WebView2 控件显示在窗口内，不启动外部浏览器，也不显示测试入口。

默认工作区是上次使用的本地文件夹；没有记录时使用 `文档\GoalTree`（自动创建）。在左侧「工作区」下拉框选择「＋ 打开文件夹…」即可切换到其他目录。左下角「模型设置」可配置通用对话模型（同时作为 Teacher 使用）和 Student 模型，保存后立即生效并保留到下次启动；密钥保存在 `%LOCALAPPDATA%\GoalTree\models.json`。

服务只监听 `127.0.0.1`。关闭窗口即停止本次服务并释放端口。首选端口被占用时会自动尝试后续端口；全部失败时窗口和日志会给出可操作提示。

- 日志：`%LOCALAPPDATA%\GoalTree\logs\launcher.log`
- 运行时信息：`%LOCALAPPDATA%\GoalTree\runtime.json`
- 上次工作区：`%LOCALAPPDATA%\GoalTree\config.json`

构建（需要 Python 3.10+、PyInstaller 与 pywebview）：

~~~powershell
powershell -ExecutionPolicy Bypass -File build_windows.ps1
# 首次安装依赖：加 -Install
~~~

输出：`dist\GoalTree\GoalTree.exe` 与 `dist\GoalTree-windows-x64.zip`。ZIP 只包含运行文件，不包含 `.env`、API Key、开发工作区 `.pico`、评测结果或私有轨迹。

**外部工具依赖与限制**：便携包不携带独立 Python 解释器。界面依赖 Windows 自带的 Microsoft Edge WebView2 Runtime（Windows 10/11 通常已预装，缺失时窗口会提示）。PDF 附件与本地 MCP 文档子进程由包内解释器执行，已在打包后验证。普通工作区的 Shell/验证命令使用系统 `powershell`/`cmd`；自定义验收命令如需 `python`，仍依赖系统 PATH。AppContainer 验证和 Docker/Git 评测在便携包中未验证，需要相应的系统能力。验收记录见 `docs/portable-acceptance.json`。

## 安装与真实模型

需要 Python 3.10 或更高版本。上面的脚本化演示不需要任何 Key；需要真实模型时：

将 [`.env.example`](.env.example) 复制为仓库根目录的 `.env`，填写模型端点、模型名称与 API Key。使用 OpenAI 兼容服务时，填写 `PICO_OPENAI_API_BASE`、`PICO_OPENAI_MODEL` 和 `PICO_OPENAI_API_KEY`。把密钥留在本地。

~~~sh
python -X utf8 -m goaltree.web --cwd examples/interview-demo --port 8765 --open
~~~

也可以通过 `python -m goaltree --cwd examples/interview-demo --approval ask` 从终端运行。将 `--cwd` 换成自己的工作目录时，可在该目录或其上级目录放置模型配置。 [工作台配置](docs/local-web-workbench.md)

## 架构：从示范到复用

```mermaid
flowchart LR
  A["强模型示范<br/>已接通"] --> B["独立验收 + 流程冻结<br/>已接通"]
  B --> C["程序执行确定性步骤<br/>已接通"]
  C --> D{"需要局部判断?"}
  D -- "否" --> G["程序判定与写入<br/>已接通"]
  D -- "是" --> E["小模型抽取<br/>已接通"]
  E --> F["宿主逐条校验<br/>已接通"]
  F -- "通过" --> G
  F -- "无效 / 冲突 / 失败" --> H["强模型按需升级<br/>已接通，按条件触发"]
  H --> G
  G --> I["独立评分与证据<br/>已接通"]
  I --> J["Workbench 审批 / 续跑<br/>已接通"]
```

1. **示范并验收。** 强模型完成一次任务，记录输入、产物和验收依据。
2. **生成并冻结流程。** 将适用条件、确定性步骤、校验规则和异常分支保存为版本化规格。
3. **处理同类新任务。** 固定步骤交给程序执行，有变化的局部判断可交给小模型；证据冲突或无效输出才升级到强模型。

图中的“已接通”均对应仓库内的运行时与测试：示范与冻结在[重复任务运行时](pico/repeatable.py)，程序执行在各[可执行流程](pico/material_flow.py)，逐条校验与升级在[售后流程](pico/retail_flow.py)，独立评分在 Benchmark 的 `repeat_scoring.py` / `retail_scoring.py`，审批与续跑在[工作台服务](pico/web.py)。

### 阶段性实验结果

下表取自本地 v0.4 对照，每个任务族在 6 个固定场景上运行 3 轮。耗时为单次执行的中位数，首次示范与流程生成的固定成本单独统计。

| 任务族 | 流程执行方式 | DeepSeek 直做 → 流程的严格通过 | 单次执行 P50 |
| --- | --- | ---: | ---: |
| 排班 | 程序执行 | 18/18 → 18/18 | 3.77 s → 0.80 s |
| 设备借用 | 程序执行 | 18/18 → 18/18 | 11.73 s → 0.84 s |
| 工单更新 | 程序执行 + DeepSeek 局部判断 | 15/18 → 18/18 | 9.80 s → 5.50 s |

排班和设备借用在流程冻结后的执行阶段调用模型 0 次。工单更新中，Qwen3.5-4B 做局部判断通过 10/18，剩余失败主要来自应执行的事件被暂缓。

在另一组独立意图复核实验中，8 个固定场景各运行 3 轮。与历史同题批次相比，加入 DeepSeek 复核的路径里，DeepSeek 初判组的严格通过从 12/24 升至 24/24，Qwen 初判组从 6/24 升至 15/24。复核仅针对拟采用流程的请求，初判已经暂缓的请求仍有错判。

### 售后审核量化结果

基于 UCI Online Retail II 的 12 个固定售后场景，同一冻结流程哈希 `9936569b…`，同一组模型（Ark DeepSeek + SiliconFlow Qwen）：

| 组 | 严格通过 | 逐项正确 | Qwen 独立正确条目 | DeepSeek 升级 | 执行 Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 原 D：Qwen 抽取 + 升级 | 12/12 | 18/18 | 0/18 | 12 | 8,718 |
| 修复后 D：Qwen 抽取 + 程序判定 | **12/12** | **18/18** | **18/18** | **0** | **3,561（−59.2%）** |

比较对象是同一 12 题、同一流程哈希、同一模型 ID 的原 D 批次；Token 为两组已上报 usage 的总和。修复只做输出归一化与逐条校验，没有放宽评分器。本轮 Qwen 使用 SiliconFlow 免费额度并受限流影响，修复后 D 的 P50 为 50.5 秒，计时反映该免费额度下的端到端体验；质量与升级次数不受限流影响。完整报告、逐题记录和复跑命令见 [售后审核修复报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/retail-after-sales-repair.md)。

### 教师规则准入

真实 DeepSeek 生成的规则使用 `unique_sku_only`。当同一 SKU 有两条不同价格的订单行、源记录明确指定第 2 行时，候选仍暂缓该商品，而基础流程能选中第 2 行并生成 1,095 便士退款草案。宿主配对回放把这种情况判为 `candidate_regression`，候选保持隔离，基础流程仍是默认可运行入口。

支持源行号的合规候选通过两道回放题后由用户发布；未发布候选不能直接运行，错误哈希或验收记录不一致会被拒绝。证据入口：

- [修复记录与复跑命令](docs/retail-workflow-fixes.md)
- [HTTP 准入与隐私证据](docs/workbench-fix-evidence.json)
- [真实 6 题配对与误暂缓诊断](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/retail-teacher-admission.md)

### 面试案例

1. [售后审核：从全量升级到按协议升级](docs/case-study-retail-after-sales.md)：原混合流程 12/12、18/18，Token 8,718→3,561（−59.2%），DeepSeek 升级 12→0。
2. [教师规则准入](docs/retail-workflow-fixes.md)：真实教师规则误暂缓明确行号商品，宿主回放拦截候选；正向候选发布后可运行。

## 发布提交

本轮两个仓库的配套发行提交：

- GoalTree `822bc24`：售后教师规则准入、隐私、续跑、上下文预算、Demo 和定向测试。
- GoalTree Benchmark `7fd3bcb`：真实 6 题配对摘要、误暂缓诊断、配对脚本和准入证据。

~~~sh
git clone https://github.com/JunyangLian/GoalTree.git
git -C GoalTree checkout 822bc24
git clone https://github.com/JunyangLian/GoalTree-Benchmark.git
git -C GoalTree-Benchmark checkout 7fd3bcb
~~~

## 复跑工作台场景

以下内置场景使用脚本化模型，验证宿主重启、审批恢复和续跑时重读文件等工作台行为。

~~~sh
python benchmarks/agent_scenarios/run_scenarios.py --only restart_with_pending_approval,stale_continue_budget_dev
~~~

更多场景与验收条件见 [工作台场景说明](benchmarks/agent_scenarios/README.md)。重复任务的题库、适配器协议和评分工具见 [GoalTree Benchmark](https://github.com/JunyangLian/GoalTree-Benchmark)。
