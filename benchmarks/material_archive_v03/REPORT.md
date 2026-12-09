# GoalTree 混合归档题族 `material_archive` — A/B/C/D 真实对照

- 日期：2026-12-07
- 范围：契约修复 + 新题族 + Qwen 局部判断 + DeepSeek 按需升级 + 四组真实跑批
- 状态：A/B/C/D 各 21 次 trial 完成；本地报告与原始运行已留存；未推送 GitHub

## 1. 结论摘要

- **D（冻结流程 + Qwen + DeepSeek 按需升级）21/21 严格通过，均分 97.94，0 误归档、0 遗漏、证据 100%**。
- **A（DeepSeek 直接整批）20/21，均分 93.75**；唯一失败是 1 次模型调用未返回可解析产物导致的适配器错误（2 份材料缺失），第 2/3 次重复均通过。
- **B（冻结流程 + 程序，未解决材料待核对）15/21，均分 82.09**：9 份可归档材料被暂缓，0 误归档。
- **C（同一流程 + Qwen 局部判断）15/21，均分 82.09**：15 次 Qwen 调用全部在 60 秒预算内超时、usage 缺失，未额外解决任何材料；相对 B 每题平均多耗 **43.4 秒**。
- **D 比 C 多解决 12 份材料**（9 份归档 + 3 份重复），纠正 12 处，**新增误放行 0**；每题平均反而快 **4.2 秒**。
- **D 与 A 质量可比且误归档率未上升**：D 每题平均快 **4.28 秒**，批次平均耗时 45 秒 → **40 秒**（向上取整）；按已上报 usage 计，D 少用 **186,623 Token**（D 有 9 次调用 usage 缺失，未计入）。固定示范与流程生成成本 **34,374 ms / 3,154 输入 / 7,235 输出**，按时间摊平约需 **9 次复用**。

## 2. 契约修复

### 2.1 `selection.tie_break` 真正控制来源选择

- `pico/ledger_flow.py` 编译期只接受 `{'path','line'}`，且两者各出现一次；重复、缺失或未知值（例如 `timestamp`）直接抛 `LedgerError`，不再静默通过。
- 执行期胜出来源按冻结规格中的 `tie_break` 顺序排序；`['line','path']` 与 `['path','line']` 会选中不同物理行。
- 回归：`tests/test_ledger_flow.py::test_invalid_tie_break_is_rejected_at_compile`、`test_tie_break_order_controls_source_selection`。

### 2.2 `policy.txt` 内容摘要绑定

- `inputs.policy` 新增可选 `sha256`（64 位小写十六进制）。DeepSeek 生成流程并通过示范后，`RepeatableRunner._learn_executable` 自动写入示范 `policy.txt` 的 SHA-256 再冻结。
- 执行前检查策略文件唯一存在且摘要一致；缺失或不一致时抛 `PolicyRevalidationRequired`，**在任何写入之前停止**。
- 明确的重新验证入口：`execute_ledger_flow(..., revalidate_policy=True)` 与适配器 `--revalidate-policy`，会在 trace 中记录 `verified/revalidated`。
- 旧冻结产物不含 `sha256` 时保持兼容，不强制策略文件。
- 回归：`test_policy_digest_matches_and_is_traced`、`test_policy_missing_or_changed_stops_before_writes`、`test_policy_digest_is_optional_for_old_artifacts`。

### 2.3 台账复跑

`dispatch_ledger` 冻结流程未引入 Qwen；本轮 `tests/test_ledger_flow.py` 13 项全部通过，原有确定性执行（截止日、修订、CLEAR、同值来源、局部暂缓、重复原始 ID 整单升级）保持正确。

## 3. 新题族 `material_archive`

### 3.1 任务与材料

用户任务：按 `manual.txt` 整理 `materials/`，复制到 `archive/<category>/<安全文件名>`，保留原件，生成可追溯 `manifest.json`。

- 确定性部分：读取 `index.tsv`、SHA-256 验重、生成安全文件名、复制归档、保留原件、生成清单、记录来源行；复用现有 `_parse_table`/`_match` 的物理行解析、来源行和写入边界。
- 语义部分：只对正文无法由规则唯一判定的少数材料调用 Qwen；证据不足或来源冲突保持待核对。
- 类别来自手册：`receipts`、`meeting_minutes`、`agenda`、`reports`、`memos`。
- 待核对原因：`insufficient_evidence`、`conflicting_category`、`evidence_invalid`。
- 材料级评分权重（`material_scoring.py`）：正确归档/重复 1.0，正确待核对 0.8，原因不同但合理暂缓 0.5，可归档却暂缓 0.1，遗漏 0，证据无效 -0.5，误归档 -1.0；存在误归档或来源无效时任务分上限 70，原件被改写上限 40。这样“全部暂缓”无法拿到高分，错误归档比合理暂缓扣得更多。

### 3.2 题库覆盖

| 场景 | 题 | 预期 |
|---|---|---|
| 规则直接可归档 | `ma_direct` | 会议纪要、回执、报告全部归档 |
| 正文解决标签冲突 | `ma_label_conflict` | 标签写会议纪要/报告，正文分别按议程/备忘录归档 |
| 证据确实不足 | `ma_insufficient` | 两份占位性材料待核对 |
| 重复文件 | `ma_duplicate` | 第一份归档，第二份 duplicate |
| 混合批次 | `ma_mixed` | 3 份归档 + 1 份重复 + 1 份待核对，其余继续交付 |
| 来源冲突 | `ma_conflict_duplicate` | 同内容不同标签；C 暂缓，D 升级后归档第一份、其余重复 |
| 局部判断 | `ma_semantic_worker` | 措辞不含规则标记但语义明确，Qwen 可归入会议纪要/报告 |

公开示范：`ma_demo`（回执 + 报告）。开发/冒烟：`ma_insufficient`、`ma_conflict_duplicate`、`ma_semantic_worker`。封存评测：以上 7 题在正式跑批前固定；**其中 3 题已用于冒烟，因此这 3 题不是盲测，其余 4 题是首次运行**。评测结果没有用于回调规则；Qwen 提示词是在独立的模型探针上调整的。

### 3.3 资产哈希

| 资产 | SHA-256 |
|---|---|
| `manual.txt` | `607e42a0f149aae599372b792d244a4a61afcd79eb82f52068c845204123d336` |
| `repeat_data/material_archive/cases.json` | `58fa6825c5b365401417e48d868317deedb440939eff3df83afcb61803dfec35` |
| `repeat_data/material_archive/verifier.json` | `7f93ecd7679fe65d14b3050ee5e3cccddb1c498ab21e9d6217ca837a63b75742` |
| `material_scoring.py` | `e29a22bc47e352354edecce5c06b2cc69bffaff9b15399e1b1290b0a684de5fc` |
| `repeat_benchmark.py`（B 批次绑定） | `bdf6f348f05fc1bb05e388c9e84a9baa3cb6399dd87886dc182f393e0cd3f831` |

## 4. 冻结流程与哈希

- DeepSeek 从公开示范、独立验收清单和 `manual.txt` 生成声明式 `material_archive` 规格；编译器只接受受限原语，执行器不运行模型代码。
- 流程步骤：`load → dedupe → classify → judge → validate → emit`。
- 流程冻结后 B/C/D 统一绑定：
  - Benchmark 绑定哈希：`1ec359a9b599ec20d9d3e669b5d1f754a7f1972b2406c3b8d5a14c2bf71c867b`
  - GoalTree 冻结产物内部 SHA-256：`6c57828563dd05780c6730f717e8869bbd54f0cbf0fce40b04bd307ae6189c26`
  - 冻结文件：[frozen-workflow.json](frozen-workflow.json)
- 开关：`--no-worker`、`--no-escalation`；`--worker-attempts`、`--teacher-attempts` 固定重试次数。B 关闭两者，C 关闭升级，D 全开。
- 程序校验：类别允许、证据原文出现在来源、写入范围、清单结构、摘要计数、原件未改写、归档副本字节一致。
- 升级条件不使用模型自报置信度；只在 Qwen 明确返回 `needs_review`、输出非法、证据校验失败、来源冲突时触发 DeepSeek 复核。

## 5. 正式结果（各 7 题 × 3 次 = 21 trial）

| 组 | 执行方式 | 严格通过 | 均分 | 正确归档 | 正确重复 | 正确待核对 | 可归档却暂缓 | 误归档 | 遗漏 | 证据准确率 |
|---|---|---|---|---|---|---|---|---|---|---|
| A | DeepSeek 直接整批 | 20/21 | 93.75 | 36 | 9 | 7 | 0 | 0 | 2 | 100% |
| B | 冻结流程 + 程序 | 15/21 | 82.09 | 27 | 6 | 9 | 9 | 0 | 3 | 100% |
| C | 同流程 + Qwen 局部 | 15/21 | 82.09 | 27 | 6 | 9 | 9 | 0 | 3 | 100% |
| D | 同流程 + Qwen + DeepSeek 升级 | **21/21** | **97.94** | **36** | **9** | **9** | **0** | **0** | **0** | **100%** |

> 材料级计数覆盖 54 个“材料 × trial”。A 的 2 个遗漏来自 1 次适配器错误；B/C 的 3 个遗漏是来源冲突重复项随第一份暂缓。

### 语义材料单列（18 个材料 × trial）

| 组 | 正确归档 | 正确待核对 | 可归档却暂缓 | 误归档 | 遗漏 |
|---|---|---|---|---|---|
| A | 9 | 7 | 0 | 0 | 2 |
| B | 0 | 9 | 9 | 0 | 0 |
| C | 0 | 9 | 9 | 0 | 0 |
| D | 9 | 9 | 0 | 0 | 0 |

### 分支与判定记录

每个 adapter 运行的 `_state/.pico/repeat/<run>/run.json` 保存 `material_trace`，逐份记录 `branch / decider / status / category / reason`。D 组样例：

| 材料 | 分支 | 最终判定者 | 结果 |
|---|---|---|---|
| `materials/minutes1.txt` | `body` | program | archived / meeting_minutes |
| `materials/c1.txt` | `conflict` | deepseek | archived / meeting_minutes |
| `materials/c2.txt` | `duplicate` | program | duplicate / c1 |
| `materials/ack1.txt` | `semantic` | deepseek | held / insufficient_evidence |

C 组同类材料的语义分支由 Qwen 返回待核对（调用超时、usage 缺失），D 组由 `deepseek` 接管并给出类别；`stages.jsonl` 和每次响应的 `model_calls` 记录调用阶段、模型、耗时与 usage。

### 时间、调用与 Token

| 组 | 中位耗时 | 平均耗时 | 模型调用 | 有 usage 调用 | 输入/输出 Token |
|---|---|---|---|---|---|
| A | 43,172 ms | 44,084 ms | 20 | 20 | 20,402 / 175,258 |
| B | 563 ms | 591 ms | 0 | 0 | null / null（无模型调用） |
| C | 3,328 ms | 44,007 ms | 15 | 0 | null / null（15 次全部超时） |
| D | 2,500 ms | 39,799 ms | 31 | 22 | 7,026 / 2,011 |

D 的分模型明细：Qwen 15 次（7 次有 usage：2,087 / 111；8 次 60s 超时无 usage）；DeepSeek 16 次（15 次有 usage：4,939 / 1,900；1 次无 usage）。C 的 15 次 Qwen 调用全部在 60 秒超时，usage 全部缺失，因此 C 的 Token 记为 `null`，不能当作 0 计入节省。

## 6. 三组对照

### 6.1 C 比 B

- 正确归档增量：**0**；新增误归档：**0**；可归档却暂缓：仍为 **9**。
- 时间：平均每题 **+43,415.95 ms**（B 0.59 s → C 44.01 s），21 次总耗时 12,406 ms → 924,141 ms。
- Token：C 的 15 次调用 usage 全缺失，按原始口径记 `null`；无法计算“每多解决一份”的 Token。
- 结论：正式批次中 Qwen 局部判断没有解决任何材料，C 等价于 B 加超时开销。冒烟批次里 Qwen 曾正确解决 `ma_semantic_worker` 的部分材料，说明能力存在，但本轮正式运行的 SiliconFlow 延迟使 60 秒预算不可用。

### 6.2 D 比 C

- 正确归档增量：**+12**（9 次归档 + 3 次重复），每题平均 **+0.571**。
- 纠正：**12** 处；新增误放行：**0**。
- 程序未升级的错误：D 的 54 个材料 × trial 中 **0 误归档、0 遗漏**；C 的 9 个“可归档却暂缓”是程序在无语义判断/无升级时的保守决定，已计入 C 的分数。
- 时间：D 平均每题 **-4,207.61 ms**（C 44.01 s → D 39.80 s）；每多解决一份平均 **-350.63 ms**（即解决更多且更快）。
- Token：C 全缺失，无法给出可比 delta；D 的已上报 usage 为 7,026 / 2,011，另有 9 次调用缺失。
- 机制：Qwen 超时/无法判断 → 预定义升级条件 → DeepSeek 复核；D 的 16 次 DeepSeek 升级中 15 次有 usage，1 次无 usage 但最终材料结果仍正确。

### 6.3 C/D 相对 A

- C：15/21 vs A 20/21，误归档同为 0，但交付质量不可比，**不计算节省与摊平**。
- D：21/21 vs A 20/21，误归档同为 0，证据 100%，**质量可比**。
  - 时间：D 平均每题快 **4,284.95 ms**；批次平均耗时 A **45 秒** → D **40 秒**（向上取整）。
  - 已上报 Token：A 195,660 vs D 9,037，少 **186,623**。D 有 9 次调用 usage 缺失，未按 0 计入；该节省是“已上报口径”的节省，真实总量会更高。
  - 固定成本：示范 16,859 ms / 1,021 / 3,334；流程生成与编译 17,515 ms / 2,133 / 3,901；合计 **34,374 ms / 3,154 / 7,235**。
  - 时间摊平：34,374 / 4,284.95 ≈ 8.02 → **9 次复用**。Token 摊平不单独计算，因为 D 的 usage 不完整。

## 7. 三个问题

### 1. C 比 B 多正确归档了多少份，新增多少误归档，每多解决一份消耗多少时间和 Token？

**0 份，0 份误归档，没有“每多解决一份”的成本可摊。** C 的 15 次 Qwen 调用全部 60 秒超时、usage 缺失；相对 B 每题多耗 43.4 秒，结果与 B 完全相同。冒烟阶段 Qwen 曾解决部分语义材料，但正式批次的可复现结论是：在当前 SiliconFlow 延迟下，C 没有产生增量。

### 2. D 比 C 多解决了多少边界材料，是否纠正了错误，有无新增误放行？程序未升级的错误也要计入。

D 比 C **多 12 份正确归档**（9 归档 + 3 重复），纠正 **12** 处，**新增误放行 0**。D 的 54 个材料 × trial 中误归档和遗漏均为 **0**；程序未升级导致的错误也是 **0**。C 的 9 份“可归档却暂缓”被 D 全部解决。D 为此增加 16 次 DeepSeek 升级调用（15 次有 usage），但平均每题仍比 C 快 4.2 秒，因为 C 在每份材料上重复消耗两个 60 秒 Qwen 超时。

### 3. 在交付质量可比、误归档率没有上升时，C/D 相对 A 节省多少？固定成本需多少次复用才能摊平？

- C 质量不可比（15/21 vs 20/21），不计算节省。
- D 质量可比（21/21 vs 20/21，误归档 0 vs 0）：每题平均快 **4.28 秒**，批次平均耗时 **45 秒 → 40 秒**；按已上报 usage 少 **186,623 Token**（9 次缺失未计入）。固定成本 34,374 ms，按时间摊平需 **9 次复用**。
- 结论：D 在“质量不降、误归档不增”的前提下，时间和已上报 Token 都优于 A；但 D 依赖 DeepSeek 升级，若 Qwen 长期超时，D 的实际收益主要来自“用少量 DeepSeek 调用替代整批 DeepSeek 直做”，而不是小模型本身。

## 8. 复跑命令

```powershell
$B = "d:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark"
$A = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\scripts\goaltree_repeat_adapter.py"
$R = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\material_archive_v03"

$env:GOALTREE_TEACHER_MODEL="deepseek-v4-1-flash-261017"
$env:GOALTREE_TEACHER_BASE_URL="https://ark.cn-beijing.volces.com/api/v3"
$env:GOALTREE_TEACHER_KEY="<Ark key>"
$env:GOALTREE_WORKER_MODEL="Qwen/Qwen3.5-4B"
$env:GOALTREE_WORKER_BASE_URL="https://api.siliconflow.cn/v1"
$env:GOALTREE_WORKER_KEY="<SiliconFlow key>"

# A：DeepSeek 直接整批
python "$B\repeat_benchmark.py" run --family material_archive --mode direct --label A-direct --repeat 3 --out "$R\formal\A-direct" --timeout 600 --adapter python "$A" --timeout 300 --max-new-tokens 16384 --worker-no-thinking --state-dir "$R\formal\A-direct\_state" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

# B：冻结流程 + 程序（关闭 Qwen 与升级）
python "$B\repeat_benchmark.py" run --family material_archive --mode reuse --label B-frozen --repeat 3 --out "$R\formal\B-frozen" --timeout 600 --adapter python "$A" --timeout 300 --max-new-tokens 16384 --worker-no-thinking --no-worker --no-escalation --state-dir "$R\formal\B-frozen\_state" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

# C：同一冻结流程 + Qwen（关闭升级）
python "$B\repeat_benchmark.py" run --family material_archive --mode reuse --frozen-from "$R\formal\B-frozen" --label C-qwen --repeat 3 --out "$R\formal\C-qwen" --timeout 600 --adapter python "$A" --timeout 60 --max-new-tokens 16384 --worker-no-thinking --worker-attempts 1 --teacher-attempts 1 --no-escalation --state-dir "$R\formal\C-qwen\_state" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

# D：同一冻结流程 + Qwen + DeepSeek 按需升级
python "$B\repeat_benchmark.py" run --family material_archive --mode reuse --frozen-from "$R\formal\B-frozen" --label D-escalation --repeat 3 --out "$R\formal\D-escalation" --timeout 600 --adapter python "$A" --timeout 60 --max-new-tokens 16384 --worker-no-thinking --worker-attempts 1 --teacher-attempts 1 --state-dir "$R\formal\D-escalation\_state" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

# 逐材料与对照
python "$R\analyze.py" --formal "$R\formal" --out "$R\comparison"
```

## 9. 测试与冒烟

- GoalTree 定向回归：`python -m pytest tests/test_ledger_flow.py tests/test_material_flow.py tests/test_repeatable.py -q` → **32 passed**。
- Benchmark：`python -m pytest tests -q` → **21 passed, 1 skipped, 24 subtests passed**。
- 真实冒烟：`smoke/D/`，覆盖 `ma_insufficient`（待核对）、`ma_conflict_duplicate`（升级裁决）、`ma_semantic_worker`（Qwen/升级）→ **3/3 passed**。

## 10. 交付文件

- [cases.json](cases.json)、[verifier.json](verifier.json)：`material_archive` 题库与独立验收器副本（权威文件在 `GoalTree-Benchmark/repeat_data/material_archive/`）。
- [material_scoring.py](material_scoring.py)：材料级评分器副本（权威文件在 `GoalTree-Benchmark/material_scoring.py`）。
- [frozen-workflow.json](frozen-workflow.json)：B/C/D 共用冻结流程。
- [formal/A-direct](formal/A-direct)、[formal/B-frozen](formal/B-frozen)、[formal/C-qwen](formal/C-qwen)、[formal/D-escalation](formal/D-escalation)：各组 `runs.jsonl`、`summary.json`、逐次状态。
- [comparison/per-material.csv](comparison/per-material.csv)：逐材料 × trial 结果。
- [comparison/comparison.json](comparison/comparison.json)：四组指标与 C-B、D-C、D-A 对照。
- [formal/failure-traces.json](formal/failure-traces.json)：A 的空响应失败、C 的超时 trial、D 的缺失 usage trial。
- [smoke/D](smoke/D)：三条路径的真实冒烟。
- [analyze.py](analyze.py)：复算脚本。

## 11. 已知缺口

- **C 的 Qwen 调用在本轮正式批次全部 60 秒超时**，usage 全部缺失；这不是“Qwen 不能判断”，而是当前 SiliconFlow 延迟下 60 秒预算不可用。冒烟中 Qwen 有成功案例。
- D 有 9 次模型调用 usage 缺失（8 次 Qwen 超时、1 次 DeepSeek 升级超时）；Token 节省只按已上报 usage 计算，未对缺失值做插补。
- A 的 1 次失败是 60 秒级模型调用未返回可解析产物导致的适配器错误；benchmark 未保留该次 stderr，复现测试显示空响应路径。后续已加入一次重试与 `needs_review` 降级，并用全量待核对兜底，第 2/3 次重复通过。
- 3 道冒烟题不是盲测；其余 4 道评测题首次运行。冻结流程与参数在正式跑批前固定，未按评测结果回改规则。
- 只有 7 道评测题、3 次重复；时间与 Token 的代表性有限。
- 未配置可核实单价，成本全部记为 `null`；未推送 GitHub。
