# `material_archive` D/E 开发探针

- 日期：2026-12-07
- 目的：在正式留出批次前确认 Qwen 单材料请求与完整适配器链路是否能返回可解析决定，并定位超时层级。
- 材料：独立开发材料 `materials/dev_meeting.txt`（语义会议纪要）与 `materials/dev_ack.txt`（占位性收到确认），不属于正式留出题库。
- 原始记录：`results.json`、`dev_inputs.json`、`dev_verifier.json`、`dev_cases.json`。

## 1. Qwen 单材料请求

使用与产品 `_material_judge` 相同的提示词、`enable_thinking=false`、`max_transport_attempts=1`。

| 超时 | 材料 | 结果 | 分类 | 耗时 | 输入/输出 Token |
|---|---|---|---|---|---|
| 60s | dev_meeting | `needs_review / insufficient_evidence` | 模型主动暂缓 | 8,297 ms | 304 / 13 |
| 60s | dev_ack | `needs_review / insufficient_evidence` | 模型主动暂缓 | 6,718 ms | 293 / 15 |
| 90s | dev_meeting | `needs_review / insufficient_evidence` | 模型主动暂缓 | 7,313 ms | 304 / 15 |
| 120s | dev_meeting | `needs_review / insufficient_evidence` | 模型主动暂缓 | 6,922 ms | 304 / 15 |
| 120s | dev_ack | `needs_review / insufficient_evidence` | 模型主动暂缓 | 4,687 ms | 293 / 15 |

- 没有请求失败、没有超时、没有格式错误；5 次都在 4.7–8.3 秒返回合法 JSON。
- Qwen 在这批开发材料上主动选择 `needs_review`，没有给出类别。
- 与上一轮正式 C 组“15 次全部 60 秒超时”不同，说明 SiliconFlow 延迟存在明显的服务时段差异；不能把超时当成模型能力结论。

## 2. 完整适配器链路

D = 冻结流程 + Qwen + DeepSeek；E = 冻结流程 + `--no-worker` + DeepSeek。

| 组 | 总耗时 | 模型调用 | 材料结果 | 评分 |
|---|---|---|---|---|
| D | 14,594 ms | Qwen 2 次（6,734 / 3,828 ms）+ DeepSeek 2 次（2,172 / 1,297 ms） | meeting 归档、ack 待核对 | 94.0，strict |
| E | 3,844 ms | DeepSeek 2 次（1,797 / 1,485 ms） | meeting 归档、ack 待核对 | 94.0，strict |

- 关闭 Worker 后，语义材料确实进入 DeepSeek `material_escalate`，而不是直接暂缓；E 的最终结果与 D 相同。
- D 额外付出约 10.8 秒的 Qwen 时间，但这两个材料最终仍由 DeepSeek 决定。

## 3. 冻结参数

正式 D/E 使用以下固定参数，D/E 的 DeepSeek 设置与任务级时限相同：

- Qwen：60 秒超时、1 次 transport attempt、`enable_thinking=false`、输出上限 1200。
- DeepSeek：60 秒超时、1 次 attempt、teacher 输出上限 16384。
- 任务级：每次 adapter 调用 600 秒。
- 开关：D = Worker 开 + 升级开；E = `--no-worker` + 升级开。
- 理由：探针在 60 秒内得到合法响应；此前正式 C 的超时是服务时段问题，不是 60 秒预算必然不足。保持 60 秒可限制长尾，同时 D/E 使用同一 DeepSeek 预算，配对可比。

## 4. 超时层级区分

- **请求失败**：客户端抛出 HTTP/连接异常，`stage.status=failed`，usage 缺失。
- **超时**：调用耗时达到预算且无 usage；正式 C 组属于此类。
- **返回格式错误**：有 usage 但无法解析为 JSON；程序返回 `evidence_invalid` 并进入待核对/升级。
- **模型主动暂缓**：合法 JSON `{"needs_review":true}`；探针 5 次均属此类。

正式批次不会因为探针结果而挑选成功样本；若 Qwen 在正式批次仍超时，D 会按预定义条件升级到 DeepSeek，结果照常记录。
