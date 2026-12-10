# 售后教师→学生闭环修复记录

日期：2026-12-09

## 缺口｜改动｜验证

| 缺口 | 改动 | 验证结果 |
| --- | --- | --- |
| 教师规则生成后直接进入可运行流程，没有准入 | 新增候选记录与配对回放：基础流程默认可用；候选保存规则/来源/基础版本/逐题验收；通过哈希核对后由用户发布 | 负向 `unique_sku_only` 候选第 2 题 `line 2→0` 被拦截且不进入流程列表；正向候选通过后发布并由 Workbench 选中运行 |
| 售后模型调用绕过隐私作用域，core 文件仍进入外部回调 | `RepeatableRunner` 为示范、规则、回放、Worker、升级建立带实际输入文件资源的隐私作用域；`PrivacyDenied` 不再被当作“无效提取”吞掉；Workbench 返回 403 | `tests/test_retail_workflow_privacy.py` 5 项；HTTP 证据 `privacy_denied.http_status=403`、`model_sends=0`；获准数据 `model_sends>0` 且任务完成 |
| 拒绝写入后草案未持久化，resume 返回 409 | 首次写入审批前保存流程版本、输入目录与摘要、草案内容/哈希；新增 `_load_retail_workflow_plan`、恢复预检和冲突判断；续跑复用原计划 | `tests/test_workbench_retail_resume.py` 5 项；HTTP 证据 `same_plan=true`、`model_calls=0`、`calls_delta=0`、产物存在 |
| 设置真实环境变量后离线演示改走真实端点 | `workflow_offline` 显式优先；注入客户端默认离线；真实模式校验 Teacher/Worker 配置并返回缺失项；结果页和轨迹记录请求/返回模型 ID | `tests/test_workflow_roles.py` 3 项；离线演示在真实环境变量存在时仍完成且角色为 offline |
| 超预算输入仍被发送 | 压缩可选上下文后仍超限则在调用前抛出 `ContextBudgetExceeded`；审计记录预算、实际大小、裁剪项；新增 goal context 的有界压缩 | `tests/test_context_overflow.py` 4 项；HTTP 证据 `over_budget_stops_before_model=true`，模型调用 0 次 |
| 真实模型配对实验 | `GoalTree-Benchmark/run_retail_workbench_pairing.py` 使用 Workbench 入口比较教师规则与基础规则 | 既有 6 题两组均通过；最新真实教学冒烟的候选触发误暂缓，被准入拦截 |

## 复跑

```sh
cd D:/1_yanjiusheng/实习项目/agent/GoalTree
python -X utf8 scripts/verify_workbench_retail_fixes.py
python -X utf8 scripts/verify_retail_workflow.py --out docs/retail-workflow-evidence.json
python -m pytest tests/test_retail_flow.py tests/test_retail_workflow_teacher.py \
  tests/test_workbench_retail_workflow.py tests/test_workbench_retail_resume.py \
  tests/test_retail_workflow_privacy.py tests/test_workflow_roles.py \
  tests/test_context_overflow.py tests/test_context_manager.py -q
```

配对实验（需要真实配置）：

```sh
cd D:/1_yanjiusheng/实习项目/agent/GoalTree-Benchmark
python run_retail_workbench_pairing.py
```

## Demo

```sh
cd D:/1_yanjiusheng/实习项目/agent/GoalTree
python -X utf8 scripts/run_retail_workflow_demo.py --port 8775 --open
```

## 教师规则准入证据

- 负向候选使用上一轮真实冻结规则，哈希 `20d856d3…`，`line_selection=unique_sku_only`。第二题 `duplicate_sku_explicit_line_2`：预期第 2 行退款 1,095，实际第 0 行暂缓，准入分类 `candidate_regression`，候选保持隔离。
- 正向候选使用 `source_order_line_for_duplicate_sku`，两道题均通过，发布后进入 Workbench 流程列表并可运行。
- 基础流程在候选发布前为默认执行入口；候选未发布时通过 `candidate_id` 运行会被 409 拒绝。
- 6 题真实配对引用已有批次 `GoalTree-Benchmark/results/retail-workbench-p2-1796833422661/paired.json`。最新一次真实 DeepSeek 通过教学示范和回放，但候选在明确第 2 行的场景误暂缓，被准入拦截。
- 发布请求的哈希在冻结前校验。执行目录和按版本加载都要求与候选的已发布记录匹配；发布记录写入失败时保留基础流程。

## 证据

- `docs/workbench-fix-evidence.json`：HTTP 级六项检查（隐私阻止/放行、候选拦截、错误哈希无法发布、续跑、预算）
- `docs/retail-workflow-evidence.json`：教师规则进入 Worker 请求的逐项证据
- `GoalTree-Benchmark/docs/real-pairing-report.md`：已完成的真实配对和最新准入冒烟
- `GoalTree-Benchmark/results/retail-workbench-p2-1796833422661/paired.json`：已有 6 题真实对照
