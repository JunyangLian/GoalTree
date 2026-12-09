# GoalTree `material_archive` D/E 配对评测报告

- 日期：2026-12-07
- 留出题库：8 批 × 3–5 份材料 = 30 份材料；D/E 各 24 次 trial（8 批 × 3 次）
- 冻结流程：B/C/D 共用 `material-archive-executable`；D/E 使用同一流程、输入、程序规则、写入边界和 `material_scoring` 验收器
- 调度：repeat 1 D→E，repeat 2 E→D 且批次倒序，repeat 3 D→E；每次独立临时工作区、独立 adapter 进程

## 1. 结论

- **D 24/24，均分 97.45；E 22/24，均分 96.33。** 两组均 0 误归档、0 遗漏、0 证据无效。
- 唯一差异是 `ho_semantic_multi` 的 `hs4.txt`（语义议程）：D 3/3 正确归档；E 1/3 正确归档、2/3 可归档却暂缓。
- D 的 27 次 Qwen 调用中，**26 次返回待核对并升级到 DeepSeek，只有 1 次直接正确解决**；Qwen 没有误判直接放行，也没有超时。
- 开销：D 平均 7,845 ms / P95 22,188 ms；E 平均 3,449 ms / P95 12,187 ms。D 多 4,396 ms/题、P95 多 10,001 ms；Token 22,929 vs 15,405（D 多 7,524）。
- **推荐：不把 Qwen 放在默认执行链。** 它直接解决 1/27 个语义材料，节省 1 次 DeepSeek 调用（D 29 次 vs E 30 次），但带来 27 次 Qwen 调用、8,016/397 Token 和约 105.5 秒总耗时；收益覆盖不了开销。Qwen 只适合作为可选的质量分支，或在其延迟/解决率明显改善后重新评估。

## 2. 冻结参数与资产

| 项 | 值 |
|---|---|
| Teacher | Ark `deepseek-v4-1-flash-261017` |
| Worker | SiliconFlow `Qwen/Qwen3.5-4B` |
| 模型超时 / attempts | 60s / 1（Qwen 与 DeepSeek 相同） |
| 任务级超时 | 600s / adapter 调用 |
| Teacher 输出上限 | 16,384；Qwen judge 上限 1,200；`enable_thinking=false` |
| D 开关 | Worker 开 + 升级开 |
| E 开关 | `--no-worker` + 升级开 |
| 冻结流程 Benchmark 哈希 | `1ec359a9b599ec20d9d3e669b5d1f754a7f1972b2406c3b8d5a14c2bf71c867b` |
| 冻结 workflow 对象 SHA-256 | `6c57828563dd05780c6730f717e8869bbd54f0cbf0fce40b04bd307ae6189c26` |
| 冻结文件 SHA-256 | 2f8a4fa19d0b099a3c0ade8d278c5df9b870f30a1cf449419ac6d073fbba83bb |
| 留出题库 SHA-256 | 9ddebee77fa78134a5b76389670598d88b4fbfabfd25c89149bc729b4ed9f7b3 |
| 独立验收器 SHA-256 | 3f7c29e0990607aff91a9c61d7a8c93e0d15082979bac08e32df39bb300b8102 |
| 手册 SHA-256 | 607e42a0f149aae599372b792d244a4a61afcd79eb82f52068c845204123d336 |
| 配对脚本 SHA-256 | 327d860f758bc78af6d6e485c1c07ec1fc21b9afdc71eb153674985a1fd91380 |

参数在正式留出跑批前固定；探针见 `probe/PROBE.md`。正式批次没有调参、没有挑选成功样本替换失败。

模型预检（`model-preflight.json`）：Teacher 请求与返回均为 `deepseek-v4-1-flash-261017`（59 次 DeepSeek 调用）；Worker 请求与返回均为 `Qwen/Qwen3.5-4B`（27 次 Qwen 调用）。日志与报告不含密钥。

## 3. 总体结果

| 组 | 严格通过 | 均分 | 正确归档 | 正确重复 | 正确待核对 | 可归档却暂缓 | 误归档 | 遗漏/无效 | 语义 归档/待核对/暂缓 | 平均(ms) | P50(ms) | P95(ms) | 总耗时(ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| D | 24/24 | 97.45 | 60 | 12 | 18 | 0 | 0 | 0 | 15/18/0 | 7,845.1 | 2,961 | 22,188 | 188,282 |
| E | 22/24 | 96.33 | 58 | 12 | 18 | 2 | 0 | 0 | 13/18/2 | 3,449.2 | 2,320 | 12,187 | 82,781 |

| 组 | 模型 | 调用 | 有 usage | 超时/无 usage | 输入 Token | 输出 Token | 平均调用耗时(ms) |
|---|---|---|---|---|---|---|---|
| D | Qwen/Qwen3.5-4B | 27 | 27 | 0 | 8016 | 397 | 4208.3 |
| D | deepseek-v4-1-flash-261017 | 29 | 29 | 0 | 9173 | 5343 | 2100.7 |
| E | deepseek-v4-1-flash-261017 | 30 | 30 | 0 | 9063 | 6342 | 2301.0 |

- 无清单条目：D 0，E 0；清单有条目但重复状态错误：D 0，E 0。口径：`actual=None` 为无清单条目；`actual` 存在但 duplicate 状态与期望不一致为重复状态错误（即使该材料另有类别/暂缓结果）。本轮两类均为 0。

## 4. 逐批结果

| 批次 | 材料 | D 通过 | D 均分 | D 材料结果 | D 平均/P95(ms) | D Token | E 通过 | E 均分 | E 材料结果 | E 平均/P95(ms) | E Token |
|---|---|---|---|---|---|---|---|---|---|---|---|
| ho_rule_mix | 4 | 3/3 | 100.0 | CA×12 | 578 / 610 | null / null | 3/3 | 100.0 | CA×12 | 589 / 610 | null / null |
| ho_label_conflict | 3 | 3/3 | 100.0 | CA×9 | 552 / 578 | null / null | 3/3 | 100.0 | CA×9 | 563 / 594 | null / null |
| ho_insufficient | 3 | 3/3 | 88.0 | CH×9 | 15,109 / 19,797 | 5466 / 863 | 3/3 | 88.0 | CH×9 | 6,010 / 6,391 | 2682 / 958 |
| ho_duplicate | 4 | 3/3 | 100.0 | CA×6, CD×6 | 599 / 656 | null / null | 3/3 | 100.0 | CA×6, CD×6 | 578 / 594 | null / null |
| ho_mixed | 5 | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 5,203 / 7,031 | 1827 / 333 | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 2,271 / 2,406 | 897 / 275 |
| ho_semantic_multi | 4 | 3/3 | 100.0 | CA×12 | 31,839 / 56,031 | 7145 / 3661 | 1/3 | 91.0 | CA×10, AW×2 | 11,823 / 14,157 | 3663 / 3821 |
| ho_conflict_dup | 3 | 3/3 | 100.0 | CA×6, CD×3 | 2,682 / 2,781 | 924 / 597 | 3/3 | 100.0 | CA×6, CD×3 | 3,437 / 5,078 | 924 / 912 |
| ho_hold_dup | 4 | 3/3 | 94.0 | CA×6, CH×6 | 6,198 / 9,672 | 1827 / 286 | 3/3 | 94.0 | CA×6, CH×6 | 2,323 / 2,531 | 897 / 376 |

## 5. 逐材料配对表

| 批次 | 材料 | 语义 | D-1 | D-2 | D-3 | E-1 | E-2 | E-3 | 相同次数 | D 正确 | E 正确 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| ho_conflict_dup | hc1.txt | 是 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_conflict_dup | hc2.txt | 否 | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | 3 | 3 | 3 |
| ho_conflict_dup | hc3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_duplicate | hd1.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_duplicate | hd2.txt | 否 | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | 3 | 3 | 3 |
| ho_duplicate | hd3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_duplicate | hd4.txt | 否 | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | 3 | 3 | 3 |
| ho_hold_dup | hh1.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_hold_dup | hh2.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_hold_dup | hh3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_hold_dup | hh4.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_insufficient | hi1.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_insufficient | hi2.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_insufficient | hi3.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_label_conflict | hl1.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_label_conflict | hl2.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_label_conflict | hl3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_mixed | hm1.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_mixed | hm2.txt | 是 | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | CA:hold | 3 | 3 | 3 |
| ho_mixed | hm3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_mixed | hm4.txt | 否 | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | CA:duplicate | 3 | 3 | 3 |
| ho_mixed | hm5.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_rule_mix | hr1.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_rule_mix | hr2.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_rule_mix | hr3.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_rule_mix | hr4.txt | 否 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_semantic_multi | hs1.txt | 是 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_semantic_multi | hs2.txt | 是 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_semantic_multi | hs3.txt | 是 | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | CA:archive | 3 | 3 | 3 |
| ho_semantic_multi | hs4.txt | 是 | CA:archive | CA:archive | CA:archive | archive_worthy_held | CA:archive | archive_worthy_held | 1 | 3 | 1 |

> 代码：`CA:archive`=正确归档，`CA:hold`=正确待核对，`CA:duplicate`=正确重复；`archive_worthy_held` 单独保留。只有 `hs4.txt` 出现 D/E 差异。

## 6. Qwen 归因

| 分支 | 材料 × trial | 说明 |
|---|---|---|
| 程序直接判定 | 60 | 确定性规则，无模型调用 |
| Qwen 正确解决，未升级 | 1 | Qwen 给出类别+证据，D 省掉一次 DeepSeek |
| Qwen 返回待核对，升级 | 26 | Qwen 有 usage 但无类别，DeepSeek 接管 |
| Qwen 超时，升级 | 0 | 本轮留出为 0；历史 C 组有 15 次 |
| Qwen 直接误判，未升级 | 0 | 本轮为 0；程序放行的 Qwen 错件单列 |
| 仅 DeepSeek | 3 | 来源冲突分支直接升级 |

| 批次 | Qwen 调用 | 直接解决 | 升级 DeepSeek |
|---|---|---|---|
| ho_insufficient | 9 | 0 | 9 |
| ho_mixed | 3 | 0 | 3 |
| ho_semantic_multi | 12 | 1 | 11 |
| ho_hold_dup | 3 | 0 | 3 |
| 合计 | 27 | 1 | 26 |

- Qwen 唯一直解例：`ho_semantic_multi` / `materials/hs4.txt`，repeat 2，结果 `correct_archive`；Qwen 7906 ms，未触发 DeepSeek。
- 典型 Qwen 待核对：`ho_insufficient` / `materials/hi1.txt`，Qwen 5671 ms → DeepSeek 1485 ms；最终 `correct_hold`。

- Qwen：27 次调用，27 次有 usage，超时 0 次；平均 4208.3 ms，P95 7906 ms。
- DeepSeek（D）：29 次调用，29 次有 usage；平均 2100.7 ms，P95 3579 ms。

## 7. D/E 差异拆解

| 指标 | D | E | 差值（D-E） |
|---|---|---|---|
| 严格通过 | 24/24 | 22/24 | 2 |
| 均分 | 97.45 | 96.33 | 1.12 |
| 正确归档 | 60 | 58 | 2 |
| 可归档却暂缓 | 0 | 2 | -2 |
| 误归档 | 0 | 0 | 0 |
| 平均耗时(ms) | 7,845.1 | 3,449.2 | +4,395.9 |
| P95(ms) | 22,188 | 12,187 | +10,001 |
| 总耗时(ms) | 188,282 | 82,781 | +105,501 |
| 总 Token | 22929 | 15405 | 7524 |
| DeepSeek 调用 | 29 | 30 | -1 |

- 配对总耗时差 105,501 ms / 正确归档增量 2 = **52,750.5 ms/份额外正确归档**。
- 这 2 份额外正确归档中，只有 `hs4` repeat 2 是 Qwen 直接解决；repeat 1/3 是 D 的 DeepSeek 解决、E 的 DeepSeek 暂缓，属于 DeepSeek 自身的运行差异。Qwen 可归因的质量增量约为 1 份（1/27 次调用）。

## 8. 开发探针

独立开发材料（非正式留出）上的 Qwen 单材料请求：

| 超时 | 材料 | 结果 | 耗时(ms) | Token |
|---|---|---|---|---|
| 60s | dev_meeting | needs_review（模型主动暂缓） | 8,297 | 304 / 13 |
| 60s | dev_ack | needs_review（模型主动暂缓） | 6,718 | 293 / 15 |
| 90s | dev_meeting | needs_review（模型主动暂缓） | 7,313 | 304 / 15 |
| 120s | dev_meeting | needs_review（模型主动暂缓） | 6,922 | 304 / 15 |
| 120s | dev_ack | needs_review（模型主动暂缓） | 4,687 | 293 / 15 |

- 探针无请求失败、无超时、无格式错误；5 次都在 4.7–8.3 秒返回合法 JSON，但都主动暂缓。
- 完整链路：D 14.6s（Qwen 2 次 + DeepSeek 2 次），E 3.8s（DeepSeek 2 次），两者最终结果相同（94 分）。
- 上一轮正式 C 的 15 次 Qwen 超时与本轮探针/留出的 0 次超时说明服务时段差异明显；本轮结论以留出批次为准。

## 9. 旧题 E 回归

- 现有 7 道 `material_archive` 旧题，`--no-worker` + 升级开：**7/7 通过**。
- 路由核对：`ma_direct`、`ma_label_conflict`、`ma_duplicate` 0 次模型调用；`ma_insufficient` 2 次、`ma_mixed` 1 次、`ma_conflict_duplicate` 1 次、`ma_semantic_worker` 2 次，全部为 DeepSeek `material_escalate`，没有 Qwen 调用。
- 原始结果：`e_regression_old/runs.jsonl`。

## 10. 决策建议

- **默认执行链用 E**：冻结流程 + 程序 + DeepSeek 直接处理判断材料。质量 22/24，均分 96.33，0 误归档/0 遗漏，平均 3.45s、P95 12.2s。
- **Qwen 不作为默认层**：27 次调用只有 1 次直接解决，26 次升级；节省 1 次 DeepSeek 调用，但增加 8,016/397 Token、约 4.2s 平均调用耗时和 105.5s 配对总耗时。质量增量约 1 份，且部分差异来自 DeepSeek 自身波动。
- 若任务对长尾质量极其敏感，可保留 D 作为可选分支：D 24/24，比 E 多 2 份正确归档、0 新增误归档；但需要接受平均/P95 变差和 Qwen 供应商依赖。
- D 的 P50/P95/平均都慢于 E（2,961 / 22,188 / 7,845 ms vs 2,320 / 12,187 / 3,449 ms），不存在“平均更快但长尾更差”的适用窗口；只有质量优先时才考虑 D。
- 重评条件：Qwen 直接解决率显著高于 1/27，或 Qwen 调用耗时降到 DeepSeek 同级，且能稳定减少 DeepSeek 调用；届时应重新跑配对批次。

## 11. 复跑与文件

```powershell
python "$R\run_pair.py" --out "$R\holdout\paired" --repeat 3 --timeout 600 --model-timeout 60 --worker-attempts 1 --teacher-attempts 1
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py -q
python -m pytest tests -q   # GoalTree-Benchmark
```

- 留出题库/验收器：`holdout/cases.json`、`holdout/verifier.json`；原始结果：`holdout/paired/runs.jsonl`；逐材料：`holdout/paired/per-material.csv`、`paired.csv`；汇总：`holdout/paired/summary.json`。
- 冻结流程：`frozen-workflow.json`；探针：`probe/PROBE.md`、`probe/results.json`；旧题 E 回归：`e_regression_old/runs.jsonl`。
- 测试：GoalTree 定向 33 passed；Benchmark 21 passed, 1 skipped, 24 subtests passed。
- 未推送 GitHub；密钥未写入报告或日志。

