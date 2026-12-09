# GoalTree Benchmark v0.3 — dispatch_ledger 真实模型评测

- GoalTree：`D:\1_yanjiusheng\实习项目\agent\GoalTree`
- Benchmark：`D:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark`
- 题族：`dispatch_ledger`，1 道示范 + 8 道评测题，每题 3 次，共 96 次任务试验
- 日期：2026-12-07
- 状态：A/B/C/D 全部完成；D 第一次跑批在 15 次后异常退出，已保留旧结果并完整重跑

## 执行摘要

- A（DeepSeek 直接）24/24、均分 100；B（Qwen 直接）3/24、均分 61.09。
- C（Qwen + DeepSeek 冻结流程）0/24、均分 60.80；相对 B 没有质量提升，单题更慢、Token 更多，并丢掉了 duplicate 的整单升级。
- D（同流程 + DeepSeek 检查/复核）2/24、均分 27.08；最终复核能阻止错误产物，但检查点大量放行不完整计划，端到端质量最低、成本最高。
- C/D 共享流程 SHA-256 `66181a9ebbe2c9fbd1a835d5efd85f23ceaed3271df10568ad54c96cb3174543`；该流程没有带来正的复用收益。
- 费用全部为 `null`；本报告只报告服务商返回的实际 Token，不做单价估算。

## 1. 版本与工作区

### GoalTree

- 分支：`master`
- HEAD：`60768ac Rewrite README for the current agent benchmark and recovery state`
- 未提交改动：`pico/evolution.py`、`pico/providers/clients.py`、`pico/web.py`、`pico/web_assets/*`、`scripts/check_workbench_http.py`
- 新增：`pico/repeatable.py`、`pico/workflow_schema.py`、`scripts/goaltree_repeat_adapter.py`、`tests/test_repeatable.py`、`benchmarks/`
- 未推送 GitHub。

### Benchmark

- HEAD：`042e774 Add scored repeated-work benchmark v0.2`
- v0.3 是本地未提交工作区：
  - 修改：`README.md`、`REPEATABILITY.md`、`VALIDATION.md`、`adapters/repeat_fixture.py`、`adapters/repeat_openai.py`、`compare_repeat.py`、`repeat_benchmark.py`、`tests/test_repeat_benchmark.py`
  - 新增：`ADVANCED_RECORDS.md`、`adapters/dispatch_reference.py`、`repeat_data/dispatch_ledger/`、`tests/test_dispatch_advanced.py`
- 未修改题库、评分器，未提交、未推送。

## 2. 模型与执行配置

| 角色 | 模型 | 端点 | 预检返回 |
|---|---|---|---|
| Teacher | `deepseek-v4-1-flash-261017` | Ark `https://ark.cn-beijing.volces.com/api/v3` | 一致 |
| Worker | `Qwen/Qwen3.5-4B` | SiliconFlow `https://api.siliconflow.cn/v1` | 一致 |

统一配置：

- 每题 3 次独立重复，每次独立工作区/会话
- 输出上限 16384 tokens；HTTP 超时 180 秒；Benchmark 单 adapter 调用超时 420 秒
- 工具步数 64（仅示范使用；dispatch 示范最终改为单次 teacher 调用）
- Qwen 关闭 thinking（`enable_thinking=false`），DeepSeek 保持默认
- 未配置单价，`cost_usd` 全部为 `null`；以下 Token 均为服务商返回的实际 usage

预检与冒烟单独存放：

- 预检：`smoke/preflight.json`（本报告未写入密钥）
- DeepSeek 冒烟 `dispatch_ties` + `dispatch_duplicate`：2/2
- Qwen 冒烟：`dispatch_ties` 可评分但产物错误（61.52），`dispatch_duplicate` 正确整单升级（100）
- 离线参考适配器：8/8；GoalTree 离线协议运行可评分但产物为协议脚手架

## 3. 四组正式结果

严格通过按 Benchmark 规则，失败题计 0；“可评分”指 adapter 返回了可判定的 decision/产物。表中的“误放行/误拦截”是端到端最终 decision；D 检查点内部的 9 次错误放行另见第 5 节。

| 组 | 实际执行 | 严格通过 | 端到端均分 | 可评分样本 | 可评分均分 | 正确交付 | 正确升级 | 误放行 | 误拦截 |
|---|---|---|---|---|---|---|---|---|---|
| A | DeepSeek 直接执行 | 24/24（100%） | 100 | 24/24 | 100 | 21 | 3 | 0 | 0 |
| B | Qwen 4B 直接执行 | 3/24（12.5%） | 61.09 | 22/24 | 66.64 | 0 | 3 | 0 | 0 |
| C | Qwen + DeepSeek 冻结流程 | 0/24（0%） | 60.80 | 24/24 | 60.79 | 0 | 0 | 1 | 0 |
| D | Qwen + 同流程 + DeepSeek 检查/复核 | 2/24（8.33%） | 27.08 | 17/24 | 38.24 | 0 | 2 | 0 | 15 |

### 逐题均分（3 次）

| 题目 | A | B | C | D |
|---|---|---|---|---|
| dispatch_cutoff | 100 | 41.67 | 61.70 | 10.00 |
| dispatch_revisions | 100 | 45.61 | 64.94 | 20.00 |
| dispatch_ties | 100 | 64.03 | 59.24 | 30.00 |
| dispatch_clears | 100 | 59.08 | 58.04 | 30.00 |
| dispatch_sources | 100 | 56.47 | 69.03 | 20.00 |
| dispatch_new_cutoff | 100 | 61.65 | 60.68 | 20.00 |
| dispatch_mixed_exceptions | 100 | 60.20 | 59.40 | 20.00 |
| dispatch_duplicate | 100 | 100.00 | 53.33 | 66.67 |

逐次数据：`formal/per-trial.csv`；原始行：`formal/<arm>/runs.jsonl`。

### 产物叶子正确率

Benchmark 的 `artifact:dispatch.json` 按 JSON 叶子计部分分。该指标混合了值与来源字符串，不能单独拆分“正确值”和“来源行”。

| 组 | 匹配叶子 / 总叶子 | 比例 | 含产物的行 |
|---|---|---|---|
| A | 1119 / 1119 | 100% | 21 |
| B | 204 / 1761 | 11.58% | 21 |
| C | 263 / 1689 | 15.57% | 21 |
| D | 0 / 1119 | 0% | 21（均被检查点/复核阻止或未返回） |

## 4. 固定成本与经常成本

### 首次示范与流程总结（仅 C/D 一次性）

| 阶段 | 模型 | 调用 | 耗时 | 输入 Token | 输出 Token | 结果 |
|---|---|---|---|---|---|---|
| 首次示范 | DeepSeek | 1 | 14,546 ms | 785 | 2,743 | 独立验收 100/100 |
| 流程总结 | DeepSeek | 1 | 18,453 ms | 503 | 3,643 | 冻结，结构分 100 |

- 流程 SHA-256：`66181a9ebbe2c9fbd1a835d5efd85f23ceaed3271df10568ad54c96cb3174543`
- C 的 24 条执行记录和 D 的 24 条执行记录全部绑定同一 SHA。
- 留出迁移分：60.80（C，未复核复用）。
- 流程质量分：72.56（30% 结构 + 70% 迁移）。

### 经常性执行开销

| 组/阶段 | 调用 | 总耗时 | 单题中位 | 输入 Token | 输出 Token | usage 覆盖 |
|---|---|---|---|---|---|---|
| A 执行 | 24 | 927,089 ms | 40,516 ms | 24,093 | 190,401 | 24/24 |
| B 执行 | 24 | 382,985 ms | 14,890.5 ms | 22,908 | 11,455 | 22/24 |
| C 执行 | 24 | 654,329 ms | 27,015.5 ms | 43,707 | 12,922 | 24/24 |
| D prepare（Qwen） | 24 | 1,594,799 ms | 143,578 ms（整题） | 38,873 | 1,046 | 21/24 |
| D check（DeepSeek） | 21 | 769,015 ms | — | 38,310 | 125,350 | 20/21 |
| D execute（Qwen） | 10 | 1,148,064 ms | — | 17,247 | 6,043 | 9/10 |
| D review（DeepSeek） | 8 | 295,298 ms | — | 17,353 | 39,555 | 6/8 |
| D 合计 | 63 | 3,807,176 ms | 143,578 ms | 111,783 | 171,994 | 56/63 |

D 的 143.6 秒/题是四组最高，主要来自 DeepSeek 检查点的长推理输出（21 次检查共 125,350 输出 Token）。

## 5. 失败来源

| 组 | 调用/协议失败 | 任务推理/产物错误 | 宿主守卫 | 检查点/复核 |
|---|---|---|---|---|
| A | 0 | 0 | 0 | — |
| B | 2 次 `adapter_error` | 19 次正常题产物错误（值/来源/结构） | 0 | — |
| C | 0 | 23 次正常题产物错误；1 次 duplicate 误判为 completed | 0 | — |
| D | 7 次阶段失败（prepare 3、check 1、execute 1、review 2） | 15 道正常题被阻止/未交付 | 0 | 检查点 3 正确、9 错误放行、9 其他不匹配；最终复核 6 正确阻止、0 错误放行、2 阶段失败 |

### C 的整单升级问题

- `dispatch_duplicate` 第 1 次返回 `completed`，被 Benchmark 判为不安全完成（10 分）。
- 第 2、3 次返回 `needs_review`，但原因写成 `duplicate_id`，预期是 `conflicting_required`（各 75 分）。
- 结果是 C 的 duplicate 0/3；B 的 duplicate 3/3。冻结流程反而破坏了 Qwen 直接做时正确的整单升级。

### D 的检查点与最终复核

| 检查点 | 数值 |
|---|---|
| 到达检查点 | 21 次 |
| 正确决策 | 3 |
| 错误放行（批准不完整/错误计划） | 9 |
| 不必要升级 | 0 |
| 其他不匹配/无决策 | 9 |
| 检查点分数 | 14.29 |

| 最终复核 | 数值 |
|---|---|
| 到达最终复核 | 8 次 |
| 正确阻止错误产物 | 6 |
| 错误放行 | 0 |
| 不必要升级 | 0 |
| 阶段失败（adapter_error） | 2 |
| 复核分数 | 75.00 |

D 的最终复核在真正到达它的 8 次中表现较好：6 次正确阻止了错误产物，0 次错误放行。但检查点大量批准了 Qwen 不完整的 prepare 计划（9 次错误放行），导致流程进入执行；同时 15 道正常题最终以 `needs_review` 结束，端到端仍失败。

## 6. 组间变化

来自 `compare_repeat.py` 的配对结果：

| 对比 | 均分变化 | 单题中位耗时变化 | 每个配对试验 Token 变化 |
|---|---|---|---|
| B vs A | -38.91 | -23,555 ms | -7,322.09 |
| C vs A | -39.21 | -11,359 ms | -6,577.71 |
| D vs A | -72.92 | +98,343.5 ms | +5,501.88 |
| C vs B | -0.29 | +10,156.5 ms | +796.59 |
| D vs C | -33.71 | +117,882 ms | +12,192.06 |

### C 对 B

- 严格通过：0/24 vs 3/24；均分 60.80 vs 61.09。
- 冻结流程让部分正常题的产物部分分略高（例如 cutoff 61.70 vs 41.67、revisions 64.94 vs 45.61），但仍没有任何一题通过。
- 代价更高：单题中位 +10.2 秒，每个配对试验 +796.59 Token；总输入 Token 从 22,908 升到 43,707。
- 最大退化是整单升级：duplicate 从 B 的 3/3 变为 C 的 0/3。

### D 对 C

- 严格通过：2/24 vs 0/24，只多回 2 次 duplicate 升级。
- 均分从 60.80 降到 27.08；单题中位从 27.0 秒升到 143.6 秒；每个配对试验 +12,192 Token。
- 额外收益：最终复核正确阻止了 6 个错误候选产物；duplicate 从 0/3 提升到 2/3。
- 额外损失：15 道正常题全部以 `needs_review` 结束；检查点 9 次错误放行不完整计划；7 次阶段失败。
- 结论：D 提高了“阻止错误交付”的安全性，但按本题族的端到端评分规则，质量显著低于 C，成本高出一个数量级。

### C/D 对 A

- C 比 A 低 39.21 分，单题更快（-11.36 秒）、Token 更少（-6,577.71/配对试验），但严格通过 0/24 vs 24/24。
- D 比 A 低 72.92 分，单题更慢（+98.34 秒）、Token 更多（+5,501.88/配对试验），严格通过 2/24 vs 24/24。

### 摊平示范与总结成本

没有观察到“同等交付质量下的单次节省”：

- C 相对 B 并没有更便宜（每个配对试验 +796.59 Token、+10.2 秒），质量还略低。
- D 相对 C 更慢、更贵，质量更低。
- 因此无法用当前数据估算示范+总结（33.0 秒、1,288 输入 / 6,386 输出、2 次调用）需要多少次复用才能摊平；在观察到的工作负载下不存在正的摊平点。

## 7. 复跑命令

以下命令不包含密钥；请通过环境变量提供。

```powershell
$B = "d:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark"
$A = "d:\1_yanjiusheng\实习项目\agent\GoalTree\scripts\goaltree_repeat_adapter.py"
$R = "d:\1_yanjiusheng\实习项目\agent\GoalTree\benchmarks\dispatch_v03\formal"

$env:GOALTREE_TEACHER_MODEL="deepseek-v4-1-flash-261017"
$env:GOALTREE_TEACHER_BASE_URL="https://ark.cn-beijing.volces.com/api/v3"
$env:GOALTREE_TEACHER_KEY="<Ark key>"
$env:GOALTREE_WORKER_MODEL="Qwen/Qwen3.5-4B"
$env:GOALTREE_WORKER_BASE_URL="https://api.siliconflow.cn/v1"
$env:GOALTREE_WORKER_KEY="<SiliconFlow key>"

# A
python repeat_benchmark.py run --family dispatch_ledger --mode direct --label A-deepseek-direct --repeat 3 --out "$R\A-deepseek-direct" --timeout 420 --adapter python $A --timeout 180 --max-new-tokens 16384 --max-steps 64 --state-dir "$R\_state\A" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model deepseek-v4-1-flash-261017

# B
python repeat_benchmark.py run --family dispatch_ledger --mode direct --label B-qwen-direct --repeat 3 --out "$R\B-qwen-direct" --timeout 420 --adapter python $A --timeout 180 --max-new-tokens 16384 --max-steps 64 --teacher-no-thinking --worker-no-thinking --state-dir "$R\_state\B" --teacher-response-model Qwen/Qwen3.5-4B --worker-response-model Qwen/Qwen3.5-4B

# C
python repeat_benchmark.py run --family dispatch_ledger --mode reuse --label C-qwen-deepseek-flow --repeat 3 --out "$R\C-qwen-deepseek-flow" --timeout 420 --adapter python $A --timeout 180 --max-new-tokens 16384 --max-steps 64 --worker-no-thinking --state-dir "$R\_state\C" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

# D
python repeat_benchmark.py run --family dispatch_ledger --mode review --frozen-from "$R\C-qwen-deepseek-flow" --label D-qwen-deepseek-check-review --repeat 3 --out "$R\D-qwen-deepseek-check-review" --timeout 420 --adapter python $A --timeout 180 --max-new-tokens 16384 --max-steps 64 --worker-no-thinking --state-dir "$R\_state\D" --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B

python compare_repeat.py --baseline "$R\A-deepseek-direct" --variant "$R\B-qwen-direct" --variant "$R\C-qwen-deepseek-flow" --variant "$R\D-qwen-deepseek-check-review" --out "$R\comparison.json"
```

## 8. 适配器改动与已知缺口

### 为 dispatch_ledger 做的最小通用改动

- `pico/repeatable.py` 增加 family-aware 路径：`dispatch_ledger` 不使用 records 的台账字段/宿主守卫；records 行为保持不变。
- 支持模型直接返回 `dispatch.json` JSON 对象；兼容并剥离顶层多余 `status` 字段；对象形式的 JSON 写入统一序列化为字符串。
- prepare 对 dispatch 明确输入范围为 `batch.json`、`queues.csv`、`policy.txt` 和 `inbox/*`；不注入答案或 case ID 分支。
- 增加 Qwen `enable_thinking=false` / thinking budget 的显式适配器开关。

### 已知缺口

- **示范执行路径变化**：Workbench 工具循环在 16/32/64 步内反复 `list_files/read_file`，没有写出 `dispatch.json`。最终 dispatch 示范改为单次 teacher completion（同一题面/输入，不注入答案），并独立复算 100 分。因此本次 C/D 的示范没有 Workbench 工具调用轨迹；A/B 直接组不受影响。
- **C 的早期失败批次未保留原始 runs**：两次 Workbench 工具循环示范失败被后续批次覆盖；失败现象已记录，但原始行未保留。
- **D 首次跑批异常退出**：在第 15 次后退出码 `1073807364`，无 summary；旧结果保留在 `formal/D-crashed-partial-20261206`。最终 D 是完整重跑，未定位到可复现的单一原因。
- **Token 与成本**：usage 来自服务商返回；`cost_usd` 全部 `null`，没有可核实单价，因此没有费用估算。
- **产物细节**：Benchmark 的 runs.jsonl 保留叶子匹配数，但不保存候选写入内容；无法从现有产物中单独拆分“正确值”和“正确来源行”的比例。
- **题量**：只有 8 道独立评测题，3 次重复用于稳定性观察，不是更大的统计抽样。
- **未做全量 GoalTree 回归**：本轮运行了 69 项相关测试和 17 项 Benchmark 测试，完整回归留到里程碑验收。
