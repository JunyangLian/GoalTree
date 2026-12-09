# GoalTree material_archive：产品接入与「E vs E+针对性二次判定」对照报告

生成日期：2026-12-07  
数据集：`benchmarks/material_archive_v03/holdout_second/`  
模型：teacher `deepseek-v4-1-flash-261017`（temperature 0.2，timeout 60s，max_new_tokens 16384）；worker 配置保留但两臂均 `--no-worker`。

---

## 1. 结论先行

**建议：默认保留 E，暂不默认开启针对性二次判定。二次判定继续作为可关闭的实验开关。**

依据（对应验收条件）：

| 条件 | 结果 | 是否满足 |
|---|---|---|
| 新留出题出现可重复的正确增量 | 仅 1 份材料（sr10）被挽回，正式 3 次重复中 2 次生效；诊断中 targeted 仅 1/3 次解析成功 | 弱 |
| 误归档不增加 | E 误归档 1，E2 误归档 2；其中 1 次由二次判定直接把正确暂缓改成误归档（sr16 第 2 次） | **否** |
| 长尾开销可接受 | 平均耗时 +38.9%，P95 从 11.75s 升至 19.48s（+65.8%），输出 Token +54.3% | 偏重 |

因此不能证明二次判定带来稳定、低风险、低开销的净收益。

---

## 2. 正常 Workbench 入口验证

使用真实 `Workbench.submit`（与 `POST /api/tasks` 同一后端）、现有审批门和操作日志，执行冻结流程 v1。验证脚本：
`benchmarks/material_archive_v03/workbench_verify/run_verify.py`  
证据：`verification.json`、`task-view.json`、`operations.json`、`workspace/`。

| 检查项 | 结果 |
|---|---|
| task_status | `completed` |
| manifest_written | `true` |
| 2 份预期归档存在 | `true` |
| “见附件”材料待核对 | `true`（`insufficient_evidence`） |
| 原件保持不变 | `true` |
| 判断来源含 DeepSeek | `true`：`{"program": 1, "deepseek": 2}` |
| 审批观察数 | 3 |
| 操作日志完成数 | 3 |
| 写入范围 | 3 个写入全部在 `archive/` 与 `manifest.json` |

任务摘要显示：流程 `material-archive-executable` v1，哈希 `6c57828563dd…`，归档 2、重复 0、待核对 1；每份暂缓材料带原因与证据，运行详情显示流程版本、哈希、判断来源、调用耗时与 Token。

### 2.1 审批拒绝与部分交付

补充验证 `workbench_verify/run_denial.py`（全部为确定性材料，无模型调用）：以 `policy='never'` 拒绝全部写入，证据见 `denial.json`。

| 检查项 | 结果 |
|---|---|
| 任务失败 | `true` |
| manifest 未写入 | `true` |
| archive 未写入 | `true` |
| 原件保持不变 | `true` |
| 失败项在 `workflow_summary.failures` 可见 | `true` |
| `committed` 为空 | `true` |
| answer 明确说明写入未完成 | `true` |
| 操作日志存在拒绝记录 | `true` |

即审批拒绝时不会把候选结果当作已交付，界面与任务摘要展示实际提交/失败情况。

---

## 3. 冻结信息与本轮题库

正式跑批前写入 `paired/run_config.json`：

| 项 | 值 |
|---|---|
| frozen-workflow.json SHA-256 | `2f8a4fa19d0b099a3c0ade8d278c5df9b870f30a1cf449419ac6d073fbba83bb` |
| 冻结流程内部 SHA-256 | `6c57828563dd05780c6730f717e8869bbd54f0cbf0fce40b04bd307ae6189c26` |
| cases.json SHA-256 | `fec31d5ce132afc2b3bc5fd5b6646ad76df94f1ed7d786484091c2808a462c4f` |
| verifier.json SHA-256 | `b3749eb3f22eb247990e81a2881776a2a9d0a5e186f22113b86dc2548135c592` |
| manual SHA-256 | `607e42a0f149aae599372b792d244a4a61afcd79eb82f52068c845204123d336` |
| material_flow.py SHA-256 | `ea9ec567ffd9c057520f399e3161b26bdf9e1654848d4917220c346c779df280` |
| repeatable.py SHA-256 | `04f86106b103cd311fbc7c98c1da621a1b761e3a9bda801624a4c0d2b95c7ad0` |

题库为 8 个新批次、24 份材料（`build_cases.py` 生成后冻结），刻意覆盖：

- 首轮措辞保守、正文足以分类：sr1、sr4、sr7、sr10、sr13（重复主件）、sr19（重复主件）；
- 确实证据不足：sr3、sr6、sr9、sr15、sr16、sr22；
- 看似有线索但支持别的类别：sr10（程序同时命中 reports/memos，正确为 memos）、sr16（巡检安排不等于检查结论）；
- 常规确定性归档与重复项：sr2、sr5、sr8、sr11、sr12、sr17、sr18、sr21、sr23、sr24，以及 sr14/sr20 重复。

二次判定触发只读取正文：首轮 `insufficient_evidence` 且（≥2 个不同类别线索组，或日期 + 线索组）。纯占位（“见附件”“内容已阅”“已收到，谢谢”“待补充”）不触发。

---

## 4. 配对结果（E vs E2）

8 批 × 2 臂 × 3 次重复 = 48 次任务、72 个材料-run/臂。交错顺序：奇数轮 `E → E2`，偶数轮反向；材料顺序也随轮次反转。

| 指标 | E | E2（+二次判定） |
|---|---:|---:|
| 严格通过 | 19 / 24 | 22 / 24 |
| 严格通过率 | 79.17% | 91.67% |
| 平均分 | 90.83 | 94.00 |
| 正确归档 | 44 | 48 |
| 正确重复 | 4 | 6 |
| 正确待核对 | 17 | 16 |
| 应归档却暂缓 | 4 | 0 |
| 错误归档 | 1 | 2 |
| 错误引用（evidence_invalid） | 0 | 0 |
| 实际遗漏（missing） | 2 | 0 |
| 正确交付合计（归档+重复+待核对） | 65 / 72 | 70 / 72 |

失败任务：

- E：`sr_other_category` 第 1/2 次（82）、`sr_trigger_keep_hold` 第 2 次（60）、`sr_minutes_duplicate` 第 2/3 次（62）。
- E2：`sr_trigger_keep_hold` 第 2/3 次（60）。

配对差异明细（仅列出两臂结果不同的材料-run）：

| 材料 | 重复 | E | E2 | 归因 |
|---|---:|---|---|---|
| sr10 | 1 | 应归档却暂缓 | 正确归档 memos | 二次判定挽回 |
| sr10 | 2 | 应归档却暂缓 | 正确归档 memos | 二次判定挽回 |
| sr10 | 3 | 正确归档 | 正确归档 | 首轮/二次均正确，二次为冗余 |
| sr16 | 2 | 错误归档 memos | 错误归档 memos | 二次判定仍误归档 |
| sr19 | 2/3 | 应归档却暂缓 | 正确归档 | 首轮自行解决，非二次判定 |
| sr20（重复） | 2/3 | 遗漏 | 正确重复 | 随 sr19 首轮解决 |
| sr16 | 3 | 正确待核对 | 错误归档 memos | 首轮波动，未触发二次判定 |

**批次层面 +5 个正确交付，但只有 +2 可归因于二次判定**；其余来自首轮随机波动（sr19、sr16 第 3 次）和重复随主件。

---

## 5. 二次判定逐材料结果

正式批次共触发 **8 次**（每份材料每次至多一次）：sr10 ×3、sr16 ×2、sr22 ×3。

| 结果 | 次数 | 说明 |
|---|---:|---|
| 暂缓 → 正确归档 | 3 | sr10 三次；其中相对 E 的净增量为 2 次 |
| 维持正确暂缓 | 4 | sr22 ×3、sr16 第 1 次 |
| 正确暂缓 → 错误归档 | 1 | sr16 第 2 次，归档为 memos |
| 相对 E 的 harmful（E 对、E2 错） | 0 | 同一材料-run 上 E 也错 |
| 仍错误 | 1 | sr16 第 2 次 |

- 触发率：8 / 21 ≈ **38.1%**（以 E2 首轮暂缓为分母；用 E 的 23 次暂缓作代理为 34.8%）。
- 挽回率（held → 正确归档）：3 / 8 = **37.5%**。
- 维持正确暂缓率：4 / 8 = **50%**。
- 二次判定造成的误归档率：1 / 8 = **12.5%**。
- 错误引用：0；超时/格式错误：0。

**二次判定自身归因（以“触发即首轮暂缓”为前提）**：sr10 ×3 由暂缓改为正确归档（+3），sr16 第 2 次由正确暂缓改为误归档（−1），其余 4 次维持正确暂缓（0），净 **+2 正确材料**。

---

## 6. 原请求再问 vs 针对性二次判定（固定候选诊断）

固定候选来自正式批次的实际首轮暂缓：sr10、sr16、sr19、sr22。同一模型、temperature、timeout、输出上限，每臂每候选 3 次、每次 1 调用；两臂调用次数相同，仅 Prompt 内容不同。

| 指标 | 原请求再问 | 针对性二次判定 |
|---|---:|---:|
| 调用数 | 12 | 12 |
| 正确归档 | 4 | 4 |
| 正确待核对 | 6 | 4 |
| 应归档却暂缓 | 2 | 2 |
| 错误归档 | 0 | **2** |
| 平均耗时 | 4,673 ms | 7,966 ms |
| P95 耗时 | 8,578 ms | 15,140 ms |
| 输入 Token | 3,666 | 3,921 |
| 输出 Token | 4,770 | **14,211** |

结论：**没有证据表明“带针对性证据的二次判定”优于“原请求再问”**。两者正确归档数相同（4），针对性 Prompt 反而多产生 2 次错误归档（sr16 两次把安排类内容归档为 memos），且输出 Token 约为原来的 3 倍、P95 接近 2 倍。正式批次中的少量收益更可能来自首轮随机波动与 sr10 的个别成功，而不是“内容更充分的复查”。

诊断实现说明：正式运行未持久化首轮原始响应文本，因此诊断里首轮结果按 `{"needs_review": true, "reason": "insufficient_evidence"}` 重建；触发线索由正文重新计算，和正式运行使用同一函数。

---

## 7. 端到端开销

| 指标 | E | E2 | 变化 |
|---|---:|---:|---:|
| 任务调用数 | 36 | 44 | +8（+22.2%） |
| usage 覆盖率 | 100% | 100% | — |
| 输入 Token | 10,917 | 13,547 | +2,630（+24.1%） |
| 输出 Token | 12,121 | 18,708 | +6,587（+54.3%） |
| 平均耗时 | 4,985 ms | 6,922 ms | +1,937 ms（+38.9%） |
| P50 | 3,946 ms | 4,907 ms | +961 ms |
| P95 | 11,750 ms | 19,484 ms | +7,734 ms（+65.8%） |
| 最慢单次 | 17,422 ms | 22,172 ms | +4,750 ms |

单位收益（净新增 2 份正确交付）：约 **4 次额外调用、1,315 输入 Token、3,294 输出 Token / 份**；同时承担一次误归档风险和 P95 明显抬升。

---

## 8. 决策

- **默认路径保持 E**：冻结流程 + 程序 + DeepSeek 首轮局部判断，`enable_second=False`。
- **保留二次判定为显式开关**：Workbench 中“启用针对性二次判定（实验）”、适配器 `--second-review`；不默认启用。
- 满足以下条件后再讨论默认开启：新留出集上连续多轮挽回率显著高于 37.5%、二次判定误归档为 0、P95 增量可接受，并且“原请求再问”诊断不优于针对性 Prompt 的结论被推翻。

---

## 9. 复跑命令

```powershell
# 正常 Workbench 入口验证
$env:GOALTREE_TEACHER_KEY=[Environment]::GetEnvironmentVariable('GOALTREE_TEACHER_KEY','User')
$env:GOALTREE_TEACHER_MODEL='deepseek-v4-1-flash-261017'
$env:GOALTREE_TEACHER_BASE_URL='https://ark.cn-beijing.volces.com/api/v3'
python "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\material_archive_v03\workbench_verify\run_verify.py"

# E vs E2 正式配对
$env:GOALTREE_WORKER_KEY=[Environment]::GetEnvironmentVariable('GOALTREE_WORKER_KEY','User')
$env:GOALTREE_WORKER_MODEL=[Environment]::GetEnvironmentVariable('GOALTREE_WORKER_MODEL','User')
$env:GOALTREE_WORKER_BASE_URL=[Environment]::GetEnvironmentVariable('GOALTREE_WORKER_BASE_URL','User')
python "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\material_archive_v03\holdout_second\run_second.py" --repeat 3

# 原请求再问 vs 针对性二次判定
python "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\material_archive_v03\holdout_second\diagnose_second.py"

# 定向测试
cd "d:\1_yanjiusheng\实习项目\agent\CodeTrail"
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py -q
```

---

## 10. 交付文件与测试

| 内容 | 位置 |
|---|---|
| 本轮题库与冻结 | `holdout_second/cases.json`、`verifier.json`、`build_cases.py`、`paired/run_config.json` |
| 两臂原始运行 | `holdout_second/paired/runs.jsonl`、`_state_E/`、`_state_E2/` |
| 配对与逐材料 | `holdout_second/paired/summary.json`、`paired.csv`、`per-material.csv` |
| 复查诊断 | `holdout_second/diagnosis.json` |
| 正常入口证据 | `workbench_verify/verification.json`、`task-view.json`、`operations.json`、`workspace/` |
| 审批拒绝证据 | `workbench_verify/denial.json`、`run_denial.py`、`workspace_denial/` |
| 流程实现 | `pico/material_flow.py`、`pico/repeatable.py`、`pico/web.py`、`pico/web_assets/app.js` |

测试：`python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py -q` → **35 passed in 5.65s**。

历史 D/E 批次、旧 `hs4.txt` 回归证据、`REPORT.md` / `COMPARISON_REPORT.md` / `PAIRED_REPORT.md` 均保留；未推送 GitHub。

---

## 11. 限制

1. 每材料每臂仅 3 次重复，且模型存在明显首轮波动（sr19、sr16 第 3 次可复现观察到）；批次层面的 `+5` 不能全部归因于二次判定。
2. sr10 是唯一被稳定挽回的材料，且第 3 次重复时首轮已自行解决，说明触发条件虽命中，但收益依赖首轮是否保守。
3. sr16 暴露真实风险：安排类内容可能被二次判定误归档为 memos；这正是不能默认开启的核心证据。
4. 诊断未使用首轮原始响应文本（未持久化），只重建了 `needs_review / insufficient_evidence` 状态；若需要更严格的逐字对照，应在后续运行中持久化首轮响应。
