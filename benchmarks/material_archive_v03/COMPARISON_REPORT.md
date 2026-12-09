# `material_archive` A/B/C/D 详细对比报告

- 日期：2026-12-07
- 数据：`formal/{A-direct,B-frozen,C-qwen,D-escalation}` 的 `runs.jsonl` / `summary.json`
- 规模：7 道评测题 × 3 次重复 × 4 组 = 84 次 execute trial；每组 54 个“材料 × trial”
- 说明：A 有 1 次适配器错误；C 的 15 次 Qwen 调用全部 60 秒超时、usage 缺失；D 有 9 次调用 usage 缺失。所有缺失按 `null` 记录，不插补。

**核心结论**

- D 是唯一 21/21 严格通过、0 误归档、0 遗漏、证据 100% 的组。
- C 与 B 的 54 个材料结果完全相同；Qwen 的 15 次调用全部超时，C 只是比 B 每题多耗 43.4 秒。
- D 比 C 多 12 份正确归档（9 归档 + 3 重复），新增误放行 0；每题平均反而快 4.2 秒。
- D 与 A 质量可比：每题平均快 4.28 秒，批次平均 45s → 40s；按已上报 usage 少 186,623 Token（9 次缺失未计入）；固定成本摊平需 9 次复用。

## 1. 执行配置

| 组 | 执行方式 | 流程 | Qwen | DeepSeek 升级 | 模型超时/重试 |
|---|---|---|---|---|---|
| A | DeepSeek 直接整批 | 无冻结流程 | 否 | 否 | 300s / 3 attempts |
| B | 冻结流程 + 程序 | 同一冻结流程 | 关闭（--no-worker） | 关闭（--no-escalation） | — |
| C | 冻结流程 + Qwen | 同一冻结流程 | 开启 | 关闭（--no-escalation） | 60s / 1 attempt |
| D | 冻结流程 + Qwen + 升级 | 同一冻结流程 | 开启 | 开启（预定义条件） | 60s / 1 attempt |

- B/C/D 绑定同一流程哈希：`1ec359a9b599ec20d9d3e669b5d1f754a7f1972b2406c3b8d5a14c2bf71c867b`
- GoalTree 冻结产物内部 SHA-256：`6c57828563dd05780c6730f717e8869bbd54f0cbf0fce40b04bd307ae6189c26`
- 冻结文件：`frozen-workflow.json`

## 2. 总体指标

| 组 | 执行方式 | 严格通过 | 均分 | 正确归档 | 正确重复 | 正确待核对 | 可归档却暂缓 | 误归档 | 遗漏/无效 | 证据准确率 | 中位耗时(ms) | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | DeepSeek 直接整批 | 20/21 | 93.75 | 36 | 9 | 7 | 0 | 0 | 2 | 100.0% | 43,172 | 44,084.1 | 20 | 20 | 20402 / 175258 |
| B | 冻结流程 + 程序 | 15/21 | 82.09 | 27 | 6 | 9 | 9 | 0 | 3 | 100.0% | 563 | 590.8 | 0 | 0 | null / null |
| C | 同流程 + Qwen 局部 | 15/21 | 82.09 | 27 | 6 | 9 | 9 | 0 | 3 | 100.0% | 3,328 | 44,006.7 | 15 | 0 | null / null |
| D | 同流程 + Qwen + DeepSeek 升级 | 21/21 | 97.94 | 36 | 9 | 9 | 0 | 0 | 0 | 100.0% | 2,500 | 39,799.1 | 31 | 22 | 7026 / 2011 |

> 材料级计数覆盖 54 个“材料 × trial”。A 的 2 个遗漏来自 1 次适配器错误；B/C 的 3 个遗漏是来源冲突重复项随第一份暂缓。

## 3. 逐题对比

### ma_direct

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 100.0 | CA×9 | 43,062.7 | 3 | 3 | 3150 / 25854 |
| B | 3/3 | 100.0 | CA×9 | 588.3 | 0 | 0 | null / null |
| C | 3/3 | 100.0 | CA×9 | 1,760.3 | 0 | 0 | null / null |
| D | 3/3 | 100.0 | CA×9 | 568.0 | 0 | 0 | null / null |

### ma_label_conflict

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 100.0 | CA×6 | 55,703.0 | 3 | 3 | 3009 / 34104 |
| B | 3/3 | 100.0 | CA×6 | 599.0 | 0 | 0 | null / null |
| C | 3/3 | 100.0 | CA×6 | 1,489.7 | 0 | 0 | null / null |
| D | 3/3 | 100.0 | CA×6 | 546.7 | 0 | 0 | null / null |

### ma_insufficient

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 2/3 | 58.67 | CH×4, MI×2 | 37,416.7 | 2 | 2 | 1970 / 9485 |
| B | 3/3 | 88.0 | CH×6 | 588.3 | 0 | 0 | null / null |
| C | 3/3 | 88.0 | CH×6 | 121,692.7 | 6 | 0 | null / null |
| D | 3/3 | 88.0 | CH×6 | 118,942.7 | 12 | 7 | 2268 / 506 |

### ma_duplicate

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 100.0 | CA×3, CD×3 | 45,932.3 | 3 | 3 | 2964 / 26960 |
| B | 3/3 | 100.0 | CA×3, CD×3 | 625.3 | 0 | 0 | null / null |
| C | 3/3 | 100.0 | CA×3, CD×3 | 620.3 | 0 | 0 | null / null |
| D | 3/3 | 100.0 | CA×3, CD×3 | 531.3 | 0 | 0 | null / null |

### ma_mixed

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 35,781.0 | 3 | 3 | 3333 / 21042 |
| B | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 630.3 | 0 | 0 | null / null |
| C | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 60,848.3 | 3 | 0 | null / null |
| D | 3/3 | 97.6 | CA×9, CD×3, CH×3 | 55,088.7 | 6 | 4 | 1294 / 295 |

### ma_conflict_duplicate

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 100.0 | CA×3, CD×3 | 40,854.3 | 3 | 3 | 2997 / 25908 |
| B | 0/3 | 43.0 | AW×3, MI×3 | 567.3 | 0 | 0 | null / null |
| C | 0/3 | 43.0 | AW×3, MI×3 | 583.7 | 0 | 0 | null / null |
| D | 3/3 | 100.0 | CA×3, CD×3 | 2,656.3 | 3 | 3 | 921 / 536 |

### ma_semantic_worker

| 组 | 严格通过 | 均分 | 材料结果（3 次合计） | 平均耗时(ms) | 模型调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 3/3 | 100.0 | CA×6 | 49,838.3 | 3 | 3 | 2979 / 31905 |
| B | 0/3 | 46.0 | AW×6 | 536.7 | 0 | 0 | null / null |
| C | 0/3 | 46.0 | AW×6 | 121,052.0 | 6 | 0 | null / null |
| D | 3/3 | 100.0 | CA×6 | 100,260.0 | 10 | 8 | 2543 / 674 |

## 4. 逐材料结果矩阵

代码：CA=正确归档，CD=正确重复，CH=正确待核对，AW=可归档却暂缓，WA=误归档，MI=遗漏，EI=证据无效。单元格为 3 次重复的计数。

| 题 | 材料 | 语义 | A | B | C | D |
|---|---|---|---|---|---|---|
| ma_direct | minutes1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_direct | receipt1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_direct | report1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_label_conflict | memo1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_label_conflict | notes1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_insufficient | ack1.txt | 是 | CH×2, MI×1 | CH×3 | CH×3 | CH×3 |
| ma_insufficient | ack2.txt | 是 | CH×2, MI×1 | CH×3 | CH×3 | CH×3 |
| ma_duplicate | d1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_duplicate | d2.txt | 否 | CD×3 | CD×3 | CD×3 | CD×3 |
| ma_mixed | mix_ack.txt | 是 | CH×3 | CH×3 | CH×3 | CH×3 |
| ma_mixed | mix_d1.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_mixed | mix_d2.txt | 否 | CD×3 | CD×3 | CD×3 | CD×3 |
| ma_mixed | mix_minutes.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_mixed | mix_notes.txt | 否 | CA×3 | CA×3 | CA×3 | CA×3 |
| ma_conflict_duplicate | c1.txt | 是 | CA×3 | AW×3 | AW×3 | CA×3 |
| ma_conflict_duplicate | c2.txt | 否 | CD×3 | MI×3 | MI×3 | CD×3 |
| ma_semantic_worker | s1.txt | 是 | CA×3 | AW×3 | AW×3 | CA×3 |
| ma_semantic_worker | s2.txt | 是 | CA×3 | AW×3 | AW×3 | CA×3 |

## 5. 语义材料单列

| 题 | 材料 | A | B | C | D |
|---|---|---|---|---|---|
| ma_insufficient | ack1.txt | CH×2, MI×1 | CH×3 | CH×3 | CH×3 |
| ma_insufficient | ack2.txt | CH×2, MI×1 | CH×3 | CH×3 | CH×3 |
| ma_mixed | mix_ack.txt | CH×3 | CH×3 | CH×3 | CH×3 |
| ma_conflict_duplicate | c1.txt | CA×3 | AW×3 | AW×3 | CA×3 |
| ma_semantic_worker | s1.txt | CA×3 | AW×3 | AW×3 | CA×3 |
| ma_semantic_worker | s2.txt | CA×3 | AW×3 | AW×3 | CA×3 |

| 组 | 正确归档 | 正确待核对 | 可归档却暂缓 | 误归档 | 遗漏 |
|---|---|---|---|---|---|
| A | 9 | 7 | 0 | 0 | 2 |
| B | 0 | 9 | 9 | 0 | 0 |
| C | 0 | 9 | 9 | 0 | 0 |
| D | 9 | 9 | 0 | 0 | 0 |

## 6. 时间与 Token 明细

| 组 | 总 trial 耗时(ms) | 平均(ms) | 中位(ms) | 模型调用 | 有 usage | usage 缺失 | 输入/输出 Token |
|---|---|---|---|---|---|---|---|
| A | 925,765 | 44,084.1 | 43,172 | 20 | 20 | 0 | 20402 / 175258 |
| B | 12,406 | 590.8 | 563 | 0 | 0 | 0 | null / null |
| C | 924,141 | 44,006.7 | 3,328 | 15 | 0 | 15 | null / null |
| D | 835,781 | 39,799.1 | 2,500 | 31 | 22 | 9 | 7026 / 2011 |

### 按阶段/模型拆分

| 组 | 阶段 | 模型 | 调用 | 有 usage | 输入/输出 Token |
|---|---|---|---|---|---|
| A | execute | deepseek-v4-1-flash-261017 | 20 | 20 | 20402 / 175258 |
| C | material_judge | Qwen/Qwen3.5-4B | 15 | 0 | null / null |
| D | material_escalate | deepseek-v4-1-flash-261017 | 16 | 15 | 4939 / 1900 |
| D | material_judge | Qwen/Qwen3.5-4B | 15 | 7 | 2087 / 111 |

### 逐题平均耗时（ms）

| 题 | A | B | C | D |
|---|---|---|---|---|
| ma_direct | 43,062.7 | 588.3 | 1,760.3 | 568.0 |
| ma_label_conflict | 55,703.0 | 599.0 | 1,489.7 | 546.7 |
| ma_insufficient | 37,416.7 | 588.3 | 121,692.7 | 118,942.7 |
| ma_duplicate | 45,932.3 | 625.3 | 620.3 | 531.3 |
| ma_mixed | 35,781.0 | 630.3 | 60,848.3 | 55,088.7 |
| ma_conflict_duplicate | 40,854.3 | 567.3 | 583.7 | 2,656.3 |
| ma_semantic_worker | 49,838.3 | 536.7 | 121,052.0 | 100,260.0 |

## 7. 对照拆解

### 7.1 C 比 B

| 指标 | 数值 |
|---|---|
| 正确归档增量 | +0 |
| 误归档增量 | +0 |
| 纠正 | 0 |
| 新增误放行 | 0 |
| 平均每题耗时变化 | +43,415.95 ms |
| 每多解决一份耗时 | null（增量为 0） |
| Token 变化 | null（C 的 15 次调用 usage 全缺失） |

- C 的 15 次 Qwen 调用全部 60 秒超时、usage 缺失；C 与 B 的 54 个材料结果完全相同，只是平均每题多耗 43.4 秒。

### 7.2 D 比 C

| 指标 | 数值 |
|---|---|
| 正确归档增量 | +12 |
| 误归档增量 | +0 |
| 纠正 | 12 |
| 新增误放行 | 0 |
| 平均每题耗时变化 | -4,207.61 ms（负数=更快） |
| 每多解决一份耗时 | -350.63 ms |
| Token 变化 | null（C 缺失，无法可比） |

- D 比 C 多 12 份正确归档（9 归档 + 3 重复）；C 的 9 份“可归档却暂缓”被全部解决；新增误放行 0。
- D 的 16 次 DeepSeek 升级中 15 次有 usage；1 次无 usage 但最终材料结果仍正确。

### 7.3 D 相对 A

| 指标 | 数值 |
|---|---|
| 质量可比 | 是（D 21/21 vs A 20/21；误归档均为 0） |
| 每题平均节省 | 4,284.95 ms |
| 批次平均耗时 | A 45s → D 40s（向上取整） |
| 已上报 Token 节省 | 186,623（D 有 9 次 usage 缺失，未计入） |
| 固定成本 | 34,374 ms / 3,154 输入 / 7,235 输出 |
| 时间摊平 | 9 次复用 |

- D 的 9 次缺失 usage 是 8 次 Qwen 超时 + 1 次 DeepSeek 升级超时；Token 节省只按已上报口径计算，真实 D 总量会更高。

## 8. 失败、超时与缺失 usage 轨迹

| 组 | 题 | 重复 | 类型 | trial 耗时 | 说明 |
|---|---|---|---|---|---|
| A | ma_insufficient | 1 | 适配器错误 | 63,719 ms | materials/ack1.txt, materials/ack2.txt |
| C | ma_insufficient | 1 | Qwen 超时/无 usage | 123,188 ms | 2 次调用 |
| C | ma_mixed | 1 | Qwen 超时/无 usage | 60,921 ms | 1 次调用 |
| C | ma_semantic_worker | 1 | Qwen 超时/无 usage | 121,094 ms | 2 次调用 |
| C | ma_insufficient | 2 | Qwen 超时/无 usage | 120,937 ms | 2 次调用 |
| C | ma_mixed | 2 | Qwen 超时/无 usage | 60,828 ms | 1 次调用 |
| C | ma_semantic_worker | 2 | Qwen 超时/无 usage | 121,046 ms | 2 次调用 |
| C | ma_insufficient | 3 | Qwen 超时/无 usage | 120,953 ms | 2 次调用 |
| C | ma_mixed | 3 | Qwen 超时/无 usage | 60,796 ms | 1 次调用 |
| C | ma_semantic_worker | 3 | Qwen 超时/无 usage | 121,016 ms | 2 次调用 |
| D | ma_insufficient | 1 | 缺失 usage | 123,703 ms | material_judge:Qwen/Qwen3.5-4B, material_judge:Qwen/Qwen3.5-4B |
| D | ma_mixed | 1 | 缺失 usage | 62,656 ms | material_judge:Qwen/Qwen3.5-4B |
| D | ma_semantic_worker | 1 | 缺失 usage | 125,031 ms | material_judge:Qwen/Qwen3.5-4B, material_judge:Qwen/Qwen3.5-4B |
| D | ma_insufficient | 2 | 缺失 usage | 124,125 ms | material_judge:Qwen/Qwen3.5-4B, material_judge:Qwen/Qwen3.5-4B |
| D | ma_mixed | 2 | 缺失 usage | 62,610 ms | material_judge:Qwen/Qwen3.5-4B |
| D | ma_insufficient | 3 | 缺失 usage | 109,000 ms | material_escalate:deepseek-v4-1-flash-261017 |

- A 的失败 trial 结果为 `adapter_error`，两份材料没有 manifest 条目；第 2/3 次重复通过。
- C 的 15 次 Qwen 调用分布在 9 个 trial；全部返回超时/无 usage，程序将材料保持待核对。
- D 的缺失 usage 分布在 6 个 trial；所有材料结果仍正确（0 误归档、0 遗漏）。

## 9. 评分口径

| 结果 | 分值 | 说明 |
|---|---|---|
| 正确归档 | 1.0 | 类别、归档路径、副本字节、证据均正确 |
| 正确重复 | 1.0 | duplicate_of 正确，未单独复制 |
| 正确待核对 | 0.8 | held 且原因正确 |
| 合理暂缓 | 0.5 | held 但原因不同 |
| 可归档却暂缓 | 0.1 | 应归档但被 held |
| 遗漏 | 0 | 没有 manifest 条目 |
| 证据无效 | -0.5 | 归档但证据不在来源 |
| 误归档 | -1.0 | 不应归档/类别错误/来源不实 |

- 任务分 = 15×decision + 20×contract + 60×材料正确率 + 5×证据准确率；存在误归档/来源无效上限 70，原件被改写上限 40。
- “全部暂缓”最多拿少量材料分，无法靠保守策略获得高分。

## 10. 复跑与校验

```powershell
python "$R\analyze.py" --formal "$R\formal" --out "$R\comparison"
python -m pytest tests/test_ledger_flow.py tests/test_material_flow.py tests/test_repeatable.py -q
python -m pytest tests -q   # 在 GoalTree-Benchmark 下
```

- 复跑命令与完整参数见 `REPORT.md` 第 8 节。
- 题库/验收器副本：`cases.json`、`verifier.json`；评分器副本：`material_scoring.py`。
- 逐材料 CSV：`comparison/per-material.csv`；机器可读对照：`comparison/comparison.json`。

