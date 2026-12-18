# 面试案例：售后审核从“全量升级”到“按协议升级”

这是一个真实的 Agent 工程案例：同一套冻结流程、同一组模型、同一 12 道售后题，如何把 DeepSeek 升级从 12 次降到 0 次，同时保持 12/12 严格通过和 18/18 逐项正确。

## 1. 背景

GoalTree 的可执行流程把售后任务拆成两段：

- **程序**负责订单行、取消记录、客户身份、政策版本、时间窗口、数量、退款金额和证据引用；
- **模型**只负责把客户留言映射成 `{message_id, sku, action, quantity}`。

原 D 组用 Qwen 做抽取、DeepSeek 做失败升级。结果是 12/12、18/18，但每一题都升级：24 次模型调用、8,718 Token、P50 4.3 秒。质量达标，成本却接近“每道题都问一次强模型”。

## 2. 现象与定位

1. 打开 D 组的 `state/holdout-D/.kernel/repeat/<case>/stages.jsonl`，每题都是 `retail_extract`（Qwen）紧跟 `retail_escalate`（DeepSeek），不是超时，也不是业务冲突。
2. 用售后流程的 `extraction_prompt` 重放 3 道题，Qwen 的条目内容（message、SKU、动作、数量）都是对的，但外层形状是数组或带 Markdown 围栏的对象：
   - `[{ "items": [...] }]`
   - `json` 代码围栏包住的对象/数组
3. 当时的 `parse_extraction` 只接受单个 `{"items":[...]}`，于是把内容正确的回复判为无效，触发升级。
4. 结论：瓶颈不是“Qwen 不会做售后判断”，而是**输出协议不够宽容，校验粒度太粗**。整题升级把一个可逐条修复的问题放大成了整批成本。

## 3. 修复

### 3.1 输出归一化

[售后流程实现](../kernel/retail_flow.py) 的 `_normalize_extraction` 现在接受：

- 单个标准对象 `{"items":[...]}`；
- 单元素或多元素的包装对象数组 `[{"items":[...]}, ...]`；
- 同构条目数组 `[{message_id, sku, action, quantity}, ...]`；
- 以上任意一种被 Markdown `json` 围栏包裹；
- 拒绝混合结构、重复 JSON 键、任意前后缀和空条目。

归一化后仍逐条校验：消息编号存在、SKU 属于该订单、动作只能是 refund/exchange、数量为正整数、同一消息同一 SKU 不重复、每条消息至少有一个条目。校验失败才升级。

### 3.2 订单行消歧

同一 SKU 可能对应多条订单行（真实 UCI 发票 `573325` 就有两行 `84968A`，单价 1,275 与 1,095 便士）。修复后：

- 留言/源记录提供明确的结构化行号时，按行号定位；
- 没有唯一行号时，只暂缓受影响商品，退款为 0，并在证据中列出全部候选行；
- 同单其他明确商品继续处理，不因一个歧义条目拖住整批。

### 3.3 不放松验收

评分器没有改权重、没有降低严格通过条件。`after_sales_review.json` 仍要求逐项完全匹配；误批准上限 40、误拦截 70、格式/接口失败 0 保持不变。新增的输出形状与升级理由写入逐题记录，便于事后审计。

## 4. 验证

同一 12 题、同一冻结哈希 `9936569bb26feb22f61a1b744c4e3f01e9b00201ba01606699863d00b92f5d60`、同一模型 ID：

| 组 | 严格通过 | 逐项正确 | Qwen 独立条目 | DeepSeek 升级 | Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 原 D | 12/12 | 18/18 | 0/18 | 12 | 8,718 |
| 修复后 D | 12/12 | 18/18 | 18/18 | 0 | 3,561 |

- Token 减少 59.2%，以两组已上报 usage 的总和计算。
- 12 个回复的外层分布：包装数组 7、带围栏对象 4、带围栏包装数组 1；全部通过归一化与逐条校验。
- 修复后 D 的 P50 为 50.5 秒、P95 82.8 秒，反映 SiliconFlow 免费额度限流下的端到端体验；本轮 C 的 `retail_exchange_paraphrase` 和 `retail_policy_boundary_old` 因 DeepSeek 连接失败暂缓，单题连接诊断 2/2 通过。质量与升级次数不受限流影响，耗时数据需按该条件阅读。
- 订单行专项 4 题（无行号暂缓、交换候选顺序、明确第 2 行、部分歧义）全部通过，完整产物逐项核对。

关键证据：

- [修复报告](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/retail-after-sales-repair.md)（本地 `GoalTree-Benchmark/docs/evidence/retail-after-sales-repair.md`）
- [逐题产物核对](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/retail-after-sales-repair-verified-comparison.json)（本地同名 JSON）
- [修复后 D 原始运行](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/docs/evidence/retail-after-sales-repair-holdout-D-runs.jsonl)
- [Benchmark 评分器](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/retail_scoring.py)（本地 `GoalTree-Benchmark/retail_scoring.py`）
- [零售流程回归测试](../tests/test_retail_flow.py)
- [Benchmark 售后测试](https://github.com/JunyangLian/GoalTree-Benchmark/blob/main/tests/test_retail_after_sales.py)

## 5. 面试可讲的点

1. **先判断是能力问题还是协议问题。** D 的 100% 升级看起来像小模型能力不足；把每题的 `stages.jsonl` 和原始回复拉出来，才发现是数组/围栏形状。这个区分决定了修 Agent 还是换模型。
2. **修复要可证伪。** 归一化后仍逐条校验，新增形状与升级理由落盘；同一冻结哈希、同一题目、同一模型对照，指标是升级次数、Token 和严格通过率，而不是“看起来变好了”。
3. **不要用放宽评分换指标。** 评分器不变；修复只改变“如何接受合法回复”，不改变“什么算正确交付”。
4. **收益与限制一起报告。** Token 降 59.2%，但免费额度限流把 P50 拉到 50.5 秒；C 组还遇到连接失败，单独诊断保留。结论按样本范围、服务条件和已上报 usage 说明。
5. **下一步看协议鲁棒性，而不是继续加提示词。** 用真实回复做形状回放，覆盖围栏、包装数组、重复键、混合结构；把“逐条修复”优先于“整题升级”。
