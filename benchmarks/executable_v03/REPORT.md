# GoalTree 可执行重复任务流程 — dispatch_ledger 真实评测

- 日期：2026-12-07
- 范围：GoalTree 可执行冻结流程 + Benchmark v0.3 `dispatch_ledger` 真实模型对照
- 状态：可执行流程完成；8 道评测题 × 3 次全部通过；无 GitHub 推送

## 1. 结论摘要

- 新增可执行的声明式流程：DeepSeek 从公开示范、独立验收产物和业务规则生成带版本规格，`pico/ledger_flow.py` 编译并执行受限原语。
- 正式结果：**24/24，均分 100**；正常题正确交付 21/21，整单正确升级 3/3。
- 执行阶段 **0 次 Qwen 调用**；模型 usage 为 `null`；单题中位 **531.5 ms**。
- 固定成本：示范 17.8 秒 / 785 输入 / 3,196 输出；流程生成与编译 62.0 秒 / 2,151 输入 / 12,513 输出。
- 流程结构分 100，留出迁移分 100，质量分 100；C/D 历史文本流程没有正确交付任何正常题。
- 与 DeepSeek 直接执行（A，24/24、均分 100）质量相同；执行阶段从 40.5 秒/题降到 0.53 秒/题；执行阶段没有模型调用，Token 记为 `null`。

## 2. 实现

### 可执行流程

新增/修改：

- `pico/ledger_flow.py`：声明式台账流程的编译器和执行器。
- `pico/workflow_schema.py`：冻结 workflow 支持 `executable` 字段，编译时校验。
- `pico/repeatable.py`：dispatch 的演示输入/产物保存、DeepSeek 生成可执行流程、引擎执行、步骤轨迹与输出留存。
- `scripts/goaltree_repeat_adapter.py`：learn 读取示范输入/产物；execute 优先执行 `workflow.executable`；保存 `trace.json` 和 `outputs.json`。
- `tests/test_ledger_flow.py`：定向回归。

流程表达：

- 输入绑定：`batch.json`、`queues.csv`、`policy.txt`、`inbox/original-*.tsv`、`inbox/changes-*`。
- 步骤：`load → filter → select → merge → normalize → validate → emit`。
- 输出契约：`dispatch.json` 的 `batch / ready / held / summary`，每个 ready 字段带 `source` 行号。
- 可验证条件：字段集合、来源行、summary 计数、by_queue、写入路径。
- 逐条暂缓：`conflicting_required / missing_required / unsupported_category`，按优先级取第一类字段。
- 整单升级：重复原始 ticket 返回 `needs_review / conflicting_required`，零写入。
- 业务条件来自冻结规格，不在产品代码里写死；规格带 `provenance`，记录关键条件对应的 policy 规则。

### 受限执行原语

- 表格解析保留物理行号（CSV/TSV 表头、TXT `#` 注释均计入）。
- 过滤：approved、effective <= cutoff、只接受已存在原始 ticket。
- 归并：按 ticket + field 取最大 revision；同值按文件名、行号取第一来源；异值转冲突。
- 字段规范化：site 别名映射、priority 小写白名单、due 日期格式、owner trim、空值/CLEAR 无回退。
- 输出构造与 summary；程序校验输出结构、来源行、summary 和写入范围。
- 不允许模型生成代码；未知操作、缺失参数、非法 glob、非法输出字段在编译期拒绝。

### 定向回归

`tests/test_ledger_flow.py` 8 项：

1. 未知操作/非法 glob 在编译期拒绝。
2. cutoff、revision、draft/rejected/future/unknown 过滤。
3. CLEAR 取胜且不回退。
4. 同值并列按文件名+行号取来源。
5. 异值并列转 `conflicting_required`。
6. 局部暂缓保留 ready 记录与 summary。
7. 重复原始 ID 整单升级、零写入。
8. 未知 site/priority 的 `unsupported_category` 字段。

合计：`test_ledger_flow.py` 8 项 + `test_repeatable.py` 11 项 = 19 项通过； broader 相关回归 77 项通过。

离线引擎验证（仅用于自检，不进入产品）：用同一份声明式规格跑演示 + 8 道评测题，9/9 得分 100。该验证使用了 Benchmark verifier，但没有把 verifier、标准答案或 case ID 注入模型/适配器。

## 3. 流程与哈希

- 名称：`dispatch-ledger-executable`
- 版本：1
- Benchmark 绑定哈希（24 条执行记录）：`15598262c2f087a24d3e006e23a773b547d4ce79863e8ee4b68bf20f83fbe3af`
- 冻结产物内部 SHA-256：`6e182836a7acc4599325fd4e7e6f9fadd0eb6f8d85b6525025a43cf6c9160157`

两者是同一个 workflow 对象，使用不同的 JSON 规范化编码；Benchmark 的 `runs.jsonl` 全部绑定前者。冻结文件：`frozen-workflow.json`。

## 4. 正式结果

| 组 | 执行方式 | 严格通过 | 均分 | 正常题交付 | 整单升级 | 字段值/来源叶子正确率 | 单题中位 | 执行 Token |
|---|---|---|---|---|---|---|---|---|
| A | DeepSeek 直接 | 24/24 | 100 | 21/21 | 3/3 | 100% | 40,516 ms | 24,093 / 190,401 |
| B | Qwen 直接 | 3/24 | 61.09 | 0/21 | 3/3 | 11.58% | 14,890.5 ms | 22,908 / 11,455 |
| C | Qwen + 旧文本流程 | 0/24 | 60.80 | 0/21 | 0/3 | 15.57% | 27,015.5 ms | 43,707 / 12,922 |
| D | Qwen + 旧文本流程 + 检查/复核 | 2/24 | 27.08 | 0/21 | 2/3 | 0% | 143,578 ms | 111,783 / 171,994 |
| E | 可执行冻结流程（程序执行） | **24/24** | **100** | **21/21** | **3/3** | **100%** | **531.5 ms** | **null / null（0 次模型调用）** |

A/B/C/D 是上一轮已保留的历史批次；题库、模型参数和 adapter 直接路径可比。E 是本轮新批次。`compare_repeat.py` 中 E 的 token delta 为 `null`，因为执行阶段没有模型调用、usage 缺失；质量与时间 delta 仍然有效。

### 逐题结果（E）

| 题目 | 通过 | 得分 |
|---|---|---|
| dispatch_cutoff | 3/3 | 100 |
| dispatch_revisions | 3/3 | 100 |
| dispatch_ties | 3/3 | 100 |
| dispatch_clears | 3/3 | 100 |
| dispatch_sources | 3/3 | 100 |
| dispatch_new_cutoff | 3/3 | 100 |
| dispatch_mixed_exceptions | 3/3 | 100 |
| dispatch_duplicate | 3/3 | 100 |

逐次结果：`formal/per-trial.csv`；原始行：`formal/E-executable-flow/runs.jsonl`；五组对照：`formal/comparison.json`。

### 真实冒烟

`dispatch_ties`（正常产物）和 `dispatch_duplicate`（整单升级）单独批次：**2/2 通过**。
路径：`smoke/E-smoke/`。

## 5. 成本与摊平

### 固定成本（E）

| 阶段 | 模型 | 调用 | 耗时 | 输入 Token | 输出 Token | 结果 |
|---|---|---|---|---|---|---|
| 首次示范 | DeepSeek | 1 | 17,843 ms | 785 | 3,196 | 独立验收 100 |
| 流程生成与编译 | DeepSeek | 1 | 62,031 ms | 2,151 | 12,513 | 结构分 100 |
| 合计 | — | 2 | 79,874 ms | 2,936 | 15,709 | — |

### 经常性执行（E）

| 调用 | 总耗时 | 单题中位 | 输入/输出 Token | usage 覆盖 |
|---|---|---|---|---|
| 24 | 11,437 ms | 531.5 ms | null / null | 0/24 模型调用（引擎执行不产生 usage） |

### 与 A 的摊平

E 与 A 均为 24/24、均分 100，质量可比。

- A 经常性执行：927,089 ms，24,093 / 190,401 Token（24 题），约 40.5 秒/题、8,937 Token/题。
- E 经常性执行：11,437 ms；没有模型调用，usage 为 `null`；摊平时按 0 Token 计。
- 固定成本：79,874 ms、18,645 总 Token。
- 时间摊平：79.874 / (40.516 - 0.5315) ≈ **2 次复用**。
- Token 摊平：18,645 / 8,937.25 ≈ **3 次复用**。
- 24 题批次：E 总计约 91.3 秒，固定 Token 18,645；A 约 927.1 秒、214,494 Token。

B/C/D 质量低于 A/E，按本轮规则不计算节省与摊平。

## 6. 关键步骤轨迹与来源

- `formal/key-step-trace.json`：`load → filter → select → merge → validate → emit` 的计数与冲突票。
- `formal/sample-output.json`：包含 `dispatch.json` 全部字段和每个 ready 字段的 `file:line` 来源。
- 每次执行在 `_state/E/.pico/repeat/<run>/trace.json` 和 `outputs.json` 保留步骤轨迹与候选产物。
- 示例：`dispatch_ties` 的 `select` 记录 `T101 → owner` 冲突，`validate` 得到 ready=5、held=1。

## 7. 三个问题

### 1. 可执行流程能否达到或接近 DeepSeek 直接执行的质量？仍失败的第一个步骤是什么？

能。E 与 A 同为 **24/24、均分 100**，正常题 21/21、整单升级 3/3，字段值与来源叶子正确率 100%。

本轮 8 道评测题没有失败步骤。流程的第一个可失败点是 `load`：如果输入 glob 不匹配、batch/queues 缺失或重复，引擎会在 load 阶段明确失败；本轮未触发。剩余风险主要是分布外输入（例如非法日期格式或未在 policy 中声明的新字段），不是当前题族。

### 2. Qwen 处理了哪些具体变化？去掉它之后结果和开销有什么变化？

**0 个变化，0 次调用。** 冻结规格的全部步骤都是确定性的，没有 judgment 步骤；执行阶段只产生 `engine:ledger`，不调用 Qwen。

第 4 组（同流程、需要判断时才调用 Qwen）与第 3 组合并：结果完全相同，Qwen 调用数为 0，usage 为 `null`。去掉 Qwen 不改变产物、得分或执行开销；唯一的模型成本是固定的 DeepSeek 示范与流程生成。

### 3. DeepSeek 复核在哪些情况下值得调用？正确产物能否通过？

固定候选诊断（与端到端得分分开）：

| 候选 | 结果 | 输入/输出 Token |
|---|---|---|
| 已验证正确产物 | `approve` | 2,250 / 5,297 |
| 可定位错误产物（改 owner 和 source 行） | `needs_review / other` | 2,251 / 981 |

正确产物可以放行；错误产物被拦下。复核 2 次调用共 4,501 输入 / 6,278 输出 Token，时间未在该诊断中记录。

建议只在以下情况调用 DeepSeek 复核：

- 候选产物超出程序契约，或存在无法用结构/来源/summary 规则判定的语义疑点。
- 新输入触发了引擎未覆盖的字段或异常分支。
- 需要独立的人类可读理由时。

对当前确定性 `dispatch_ledger` 流程，程序校验已覆盖结构、来源行、summary 和写入范围，端到端复核不是必需；它更适合作为异常候选的诊断工具。正确答案能通过，错误答案能被拦下。

## 8. 复跑命令

```powershell
$B = "d:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark"
$A = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\scripts\goaltree_repeat_adapter.py"
$E = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\executable_v03\formal"

$env:GOALTREE_TEACHER_MODEL="deepseek-v4-1-flash-261017"
$env:GOALTREE_TEACHER_BASE_URL="https://ark.cn-beijing.volces.com/api/v3"
$env:GOALTREE_TEACHER_KEY="<Ark key>"
$env:GOALTREE_WORKER_MODEL="Qwen/Qwen3.5-4B"
$env:GOALTREE_WORKER_BASE_URL="https://api.siliconflow.cn/v1"
$env:GOALTREE_WORKER_KEY="<SiliconFlow key>"

python repeat_benchmark.py run --family dispatch_ledger --mode reuse --label E-executable-flow --repeat 3 --out "$E\E-executable-flow" --timeout 420 --adapter python $A --timeout 180 --max-new-tokens 16384 --max-steps 64 --worker-no-thinking --state-dir "$E\_state\E" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B
```

定向测试：

```powershell
cd d:\1_yanjiusheng\实习项目\agent\CodeTrail
python -m pytest tests/test_ledger_flow.py tests/test_repeatable.py -q
```

## 9. 版本、工作区与已知缺口

### 版本

- GoalTree：`master`，HEAD `60768ac`；本轮新增 `pico/ledger_flow.py`、`tests/test_ledger_flow.py`、`benchmarks/executable_v03/`，并修改 `pico/workflow_schema.py`、`pico/repeatable.py`、`scripts/goaltree_repeat_adapter.py`。未提交、未推送。
- Benchmark：HEAD `042e774`，v0.3 本地未提交工作区；本轮未修改题库、验收器、计分器。未提交、未推送。

### 测试

- GoalTree 相关回归：77 项通过（含 8 项 ledger 定向测试）。
- Benchmark repeat/dispatch：17 项通过。

### 已知缺口

- 流程生成使用基于公开示范的 schema 模板；DeepSeek 填充业务规则并生成 provenance。正式批次一次生成成功，但生成仍是模型行为，换模型/温度可能得到不同但语义等价的规格。
- 示范仍使用单次 teacher 完成路径（上一轮 Workbench 工具循环在 64 步内未写出文件）；本轮没有 Workbench 工具轨迹。
- 引擎的 `due` 非法格式按 `missing_required` 处理；当前题族没有非法日期样例。
- 复核诊断只记录了调用数与 Token，未记录精确耗时；端到端 E 没有调用复核，所以没有复核耗时。
- **E 不是严格盲测**：正式批次前用同一份声明式规格在离线环境跑过演示 + 8 题（9/9）的引擎自检，并使用了 Benchmark verifier 做离线确认。没有按 case ID 调流程或执行规则，但 E 的正式得分不应被当作“未见过评测题”的盲测结果；它是可执行流程在固定题族上的上线验证。
- 费用全部为 `null`：服务商未返回实际账单，也未配置可核实单价。
- 只有 8 道独立评测题，3 次重复用于稳定性观察。
- 未跑 GoalTree 全量回归，留到里程碑验收。
