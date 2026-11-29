# 04 · 本轮执行报告（P0 + P1 第一版）

日期：2026-11-28。执行环境：Windows 11、Python 3.10.1、RTX 3050 Ti Laptop 4 GB、Ollama 本地服务。

## 1. 已完成并实际运行

| 项 | 结果 | 证据 |
|---|---|---|
| 本地小模型接入 | `qwen2.5-coder:1.5b-local`（Qwen2.5-Coder-1.5B-Instruct Q4_K_M，986 MB）可推理，100% GPU | `ollama list`、`ollama ps`、最小请求 43/8 token |
| 真实 GoalTree 任务 | Pico 主循环实际执行 3 个单文件修复任务（非单次聊天） | `runs/agent-*`、trace、session |
| 任务集 | 8 题（5 dev / 3 holdout），冻结任务 + 测试 + 参考解 | `benchmarks/small_model_v1/` |
| 预检 | 8/8 buggy 失败、8/8 reference 通过 | `verify_pristine` 输出 |
| one-shot 基线 | dev 3 题 **1/3**（clamp 通过；slugify/chunk 失败，均为模型内容错误） | `report.json`（工作区外） |
| `scaffold`（Harness 级回路） | dev 3 题 **3/3**，均值 59.7 s；clamp 1 轮、slugify/chunk 各 2 轮 | 同上 |
| `agent` / `agent-compact`（Pico 主循环） | `agent` **0/3**（均值 148.8 s，验证 1/3）；`agent-compact` **0/3**（均值 310.6 s，验证 2/3） | `D:\1Bio_Soft\small_model_agents\report.json` |
| `agent-repair`（Pico + 写盘后自动验证） | **0/3**（均值 312.1 s）；2 题 12 次模型调用内**无合法工具调用**，仅 1 题触发自动验证且未修对 | `D:\1Bio_Soft\small_model_repair\report.json` |
| `agent-structured`（Pico 内建结构化修复） | dev **1/3**（均值 237.6 s，3/3 自动验证）；holdout **2/3**（均值 235.1 s）；通过时均 2 次模型调用 | `D:\1Bio_Soft\small_model_structured\runs.jsonl` |
| `small-executor`（Pico 内建多轮执行器） | dev **3/3**（均值 50.7 s）、holdout **2/3**（均值 34.2 s）；通过题 1–2 轮、1–2 次模型调用；重复文件早停 | `D:\1Bio_Soft\small_model_executor\runs.jsonl` |
| holdout（独立留出，未调参） | `oneshot` **1/3**、`agent-structured` **2/3**、`scaffold` **2/3**（format_bytes 三条臂均失败） | `D:\1Bio_Soft\small_model_holdout\report.json`、`small_model_structured\runs.jsonl` |

## 1b. P2 最小接口（已实现，默认关闭）

| 项 | 实现 | 证据 |
|---|---|---|
| 失败分类持久化 | `pico/failure_analysis.py` 从 trace 做确定性分类；写入 `TaskState.failure_class`、`report.json` 和 `failure_classified` trace | 真机 `small-executor`：`format_bytes` 失败 → `capability_limit`（report/task_state/trace 三处一致）；`top_k` 成功 → 空 |
| Teacher 契约 | `pico/teacher.py`：默认 `enabled=False`；无显式 client 抛 `TeacherDisabled`；`core` 证据/等级在调用前抛 `TeacherDenied`；响应必须结构化 | `tests/test_teacher.py` 4 项；真实运行未配置 Teacher，因此无外发调用 |
| Skill 记录 schema | `pico/skill_schema.py`：`applicability/preconditions/steps/verify/failure_conditions/source_trace/independent_test`；`EvolutionStore.payload('skill', ...)` 接入并校验 | `tests/test_skill_schema.py` 5 项；`independent_test` 未通过时 `activate` 拒绝 |

真实运行证据：`D:\1Bio_Soft\small_model_p2\runs\small-executor-format_bytes-r0` 与
`...\small-executor-top_k-r0`（`report.json`、`task_state.json`、`trace.jsonl`）。
6 题复跑（`D:\1Bio_Soft\small_model_p2_classes\runs.jsonl`）：5 题通过且 `failure_class` 为空，
`format_bytes` 为 `capability_limit`；每行同时记录 `stop_reason`，汇总为
`{"capability_limit": 1, "none": 5}`。

## 1c. P3 接口与短训练（含首个正结果，边界很窄）

| 项 | 实现 | 证据 |
|---|---|---|
| SFT 数据构建 | `training/build_sft_samples.py`：只接受外部验证通过的 run，读取最终文件与真实 trace SHA256，按 dev→train / holdout 分集 | 从 `small_model_p2_classes` 构建 5 条（train 3 / holdout 2），`errors=[]`；`--cohort train` 输出 3 条 |
| SFT 数据 gate | `training/sft_schema.json` + `training/validate_sft.py`：校验 verified、字段、大小、重复与 train/holdout 泄漏 | 上述 5 条样本 → `samples=5, errors=[]` |
| 训练计划/执行 | `training/qlora_config.json` + `training/train_qlora.py`：只允许 `cohort=train`；干跑计算 steps；`--execute` 实际执行短 4-bit LoRA SFT | 3 条真实 train 样本 → `total_steps=3`；`--execute` 已在 11 条样本上跑 10 步 |
| 1-step QLoRA smoke（本机 4 GB） | `training/smoke_qlora.py`：4-bit NF4 + LoRA，1 步，记录真实显存/loss | RTX 3050 Ti 4095.5 MiB：285 token 成功，loss 1.2404，allocated 2610.9 MiB / reserved 3112.0 MiB；1024 token allocated 4021.8 MiB / reserved 4792.0 MiB（依赖共享内存） |
| 短 SFT 尝试 1（full-text loss） | 11 条 train、10 步，adapter `D:\tmp\qlora_adapter_11`；3 任务 holdout + HumanEval 24 题评测 | 3 任务 base 3/3 vs adapter 2/3；HumanEval base 8/24 vs adapter 4/24；注册表拒绝（回退） |
| 短 SFT 尝试 2（completion-only + HumanEval） | HumanEval 161 条验证样本（137 train / 24 holdout）；1 epoch、18 步、loss 0.1895、seq 768；adapter `D:\tmp\qlora_adapter_he2` | HumanEval holdout：base **8/24（33.3%）** → adapter **14/24（58.3%）**；`AdapterRegistry` 批准（独立评测 14/24 ≥ 8/24） |
| 跨任务检查 | 同一 adapter 在 `small_model_v1` repair holdout（3 题）上评测 | base **3/3** → adapter **0/3**：HumanEval adapter 不能直接用于 repair executor |
| Adapter 注册表 | `training/adapter_registry.py`：注册、独立评测审批、非回退检查、supersede、回滚、事件记录 | `tests/test_training_interfaces.py` 13 项（数据构建 + 多 run 样本 + 训练计划 + 4 GB 档 + 注册表 + 回滚） |
| GRPO / 更大规模 SFT | **未实现** | 首个 completion-only SFT 在 HumanEval 24 题 holdout 上 14/24 > base 8/24 并获注册表批准；n=24、1 epoch，不能外推，也未跑 GRPO |

## 1d. P4 奖励门禁（未训练）

| 项 | 实现 | 证据 |
|---|---|---|
| verifier-grounded reward | `training/grpo_reward.py`：通过=1.0、失败=0.0；改测试/越权/安全事件/计数不一致直接不合格 | 6 条真实 run：6 eligible，mean reward 0.833 |
| Teacher 排除 | `teacher_intervention=true` 直接 ineligible | 通过样本加 Teacher 标记后 → `teacher_intervention`，reward 0.0 |
| GRPO 训练 | **未运行** | 依赖 P3 SFT 与 GPU，本轮不训练 |

## 1e. P5 路由策略接口（未接入自动执行）

| 项 | 实现 | 证据 |
|---|---|---|
| 策略表 | `pico/routing.py`：格式失败→重试/Skill；推理失败→SFT/GRPO；host/contract 失败停止；高价值+连续失败+Teacher 可用才接管 | `tests/test_routing.py` 6 项 |
| Teacher 口径 | Teacher 介入的成功标记为 `teacher_assisted_not_student`，`counts_as_student=False` | 单测覆盖 |
| 端到端汇总 | `scripts/evolution_report.py`：真实运行 → failure_class → P4 reward → P5 route | 6 条真实 run：`mean_reward=0.8333`，`routes={stop:5, retry_prompt:1}` |
| 自动执行 | **未接入** | 纯函数接口，默认不改变运行行为 |

## 2. 已完成并实际运行的修正（本轮内部问题）

| 问题 | 现象 | 修正 |
|---|---|---|
| one-shot 抽取把两份文件拼在一起 | 模型回贴“模块 + 测试”于同一代码块，写盘后只发现 1 个测试 | `extract_code` 遇到 `import unittest` / `*Tests` 截断；单测覆盖 |
| runner 引用未定义的 `run_agent` | agent / agent-compact 3 题全部 `NameError`，`wall_ms=null` | 恢复函数定义后重跑；作废行不进入统计 |
| 1.5B 在完成拒绝后不按协议调用工具 | classic：10 次 patch、0 次验证；compact：9 次调用、0 次写盘 | compact 模式的拒绝消息给出**字面**验证调用（`pico/completion.py`） |
| Ollama token 重复 | `HTTP 500: prediction aborted, token repeat limit reached` | 新增 `repeat_penalty=1.15`、`repeat_last_n=128` |
| structured 首版丢失原有校验 | 请求只给文件名、不给文件内容，1.5B 凭记忆重写，`clamp` 丢掉 `low > high` 校验，测试 4 个只过 3 个 | 请求中携带“当前目标文件”；修正后 clamp 2 次调用通过（31.0 s） |
| structured 回贴测试段 | 模型在代码块后附 `# Test cases` + `assert`，写盘后模块导入失败 | 抽取时在 `import unittest` / `assert` / `# test` 处截断（单测覆盖） |
| structured 反复重写同一文件 | 代码与当前文件相同且已验证通过时仍继续写，直至步数耗尽 | 视为 final；未通过时保留重写，让真实失败继续可见 |
| 把可见测试也放进 structured 请求（v2） | 结果更差：slugify 772 s、merge_counts 由 ✅ 变 ❌、chunk 321 s | 已回退，保留“只给当前文件”的 v1 请求格式（见 `02`） |
| structured 在会话内反复重发同一答案 | 11 次模型调用后步数耗尽，slugify/chunk/format 均失败 | 新增 `small_model_executor`：每轮重建请求（任务 + 当前文件 + 可见测试 + 最新失败），连续两轮相同文件即早停 |
| repair SFT 训练/评测 prompt 不一致 | 训练只喂文档字符串，评测喂 buggy 代码 + 可见测试；adapter 首 token 直接 `<|im_end|>`，23 题全 `no_complete_file` | 抽出 `training/sft_format.py::task_prompt` 供训练与评测共用；重训后正常产出代码（该负结果作废） |
| 长测试文件被评测截断 | 最长 eval prompt 1064 token，`_generate` 硬编码 1024 截断会切掉结尾代码块 | `evaluate_adapter.py` 新增 `--max-prompt-tokens`（默认 1536） |
| 超 `max_seq_len` 样本静默截断目标 | 训练把 target 从中间切断，等于教模型输出半个文件 | `train_qlora.py` 跳过超长样本并报告 `used_samples/skipped_long_samples`（repair 重训：101/128 可用、27 条跳过） |

## 3. 仅通过单元测试 / 离线验证

- `tests/test_small_model_harness.py`：13 个用例（compact prompt、Ollama usage、代码抽取含测试段截断、字面验证调用、自动验证、纯代码块写盘、无 fence 代码、structured prompt 不含 `<tool>`、执行器 fresh-context 重试、重复输出早停、执行器参数校验、失败分类持久化、任务预检）。
- P2 新增：`test_failure_analysis.py` 7 项、`test_teacher.py` 4 项、`test_skill_schema.py` 7 项（含 rich skill 的激活/迁移证据闸门）。
- P3 接口：`test_training_interfaces.py` 17 项（数据构建、多 run 样本、HumanEval 转换/拼装、repair 变异、训练/评测 prompt 一致性、数据 gate、训练计划、4 GB 档、独立评测审批、回滚）。
- P4 接口：`test_grpo_reward.py` 5 项（pass/fail 奖励、Teacher 排除、越权/测试篡改、汇总）。
- P5 接口：`test_routing.py` 6 项（成功/Teacher/SFT/GRPO/host 失败/接管门槛）。
- 本轮回归（含 repair prompt 一致性）：7 个接口套件合计 **59 passed**（~17 s）；
  `test_pico + test_agent_loop + test_stepwise + test_learning* + test_extension_hub` → **143 passed**（~137 s）。
- 资产预检：8/8 buggy 失败、8/8 reference 通过（离线，无模型调用）。

## 4. 使用 Mock 验证

- 无。所有小模型调用都是真实本地推理（Ollama / transformers + CUDA）。
- 训练相关：P3 的短 QLoRA 在真实 CUDA 上执行过 3 次（full-text、HumanEval completion-only、repair completion-only），指标来自训练器输出；**未用 mock 冒充训练结果**。P4 GRPO 未运行。

## 5. 已设计但未实现

- Teacher 实际接管：provider/API key 配置、调用记录与“Teacher 不计入 Student 成功率”的评测口径。
- Skill 自动生成、真实留出集独立测试与发布闸门（schema 与存储校验已实现，自动流程未实现）。
- 更大规模 SFT 与 GRPO：已有 137 条 HumanEval 训练样本、18 步的 completion-only adapter（14/24 vs base 8/24），但样本量、epoch 与评测规模都不足，不能外推。
- GRPO 奖励设计。
- 路由器的能力/成本记录。
- 官方 80% 相对能力目标：需要 Teacher 基线 + 独立留出集 + 更大 n，本轮**未测量、不声称**。

## 6. 因硬件或外部依赖阻塞

- 本机 4 GB GPU（RTX 3050 Ti Laptop）：QLoRA 短训练可执行，但 `max_seq_len≥768` 时 reserved 已到 9.4–10.7 GB，
  **依赖 Windows 共享内存**，单次 13 步约 344 s；更长序列、更大 batch、GRPO 仍需独立 GPU。
- Ollama registry manifest 多次超时；已用本地 GGUF 导入绕过，模型来源以 blob SHA256 记录。
- 小模型工具协议遵循度低是模型能力边界，本轮只能通过 Harness 降低负担，不能消除。

## 7. 结论（只写证据支持的）

1. **P0 成立**：GoalTree 能实际驱动 1.5B 本地模型完成真实任务并保存完整轨迹、token、耗时与外部验证结果。
2. **A（one-shot）在简单单文件任务上并不弱**：3 题 1/3；失败是内容错误，不是执行框架问题。
3. **B（Pico classic）在当前 1.5B 上表现差**：dev 0/3，4 次工具调用内结束，只运行了 1/3 次验证；patch 循环与“不验证”是明确失败模式。
4. **C'（scaffold）**：dev 3/3、holdout 2/3——去掉工具协议负担 + 真实测试反馈在本模型上有效；但它不是 Pico 主循环，且 holdout 未满分，**不能据此说 GoalTree 本身变强，也不能说已稳定解决**。
5. **C（compact_profile）只解决了一部分**：验证命令执行率 1/3 → 2/3，但通过率仍 0/3，且模型调用次数增加到 10–12 次（协议重试），wall 翻倍。
5b. **把“写盘后自动验证”并进 Pico（agent-repair）仍是 0/3**：2 个任务在 12 次模型调用内没有产出任何合法工具调用，自动验证无从触发。**协议合规才是瓶颈，不是验证步骤。**
5c. **`agent-structured` 是 Pico 主循环内的第一个正向前进**：dev 1/3、holdout 2/3；通过时 2 次模型调用（clamp 31.0 s、top_k 22.7 s、merge_counts 146.6 s）。
   它证明“模型只输出完整文件、宿主写盘 + 真实验证”可以作为 Pico 的一个 profile 工作；但仍低于 `scaffold` 的 dev 3/3，
   失败模式是**模型收到真实失败后原样重发同一份错误代码**（slugify/chunk/format_bytes 均 11 次调用后步数耗尽），不是执行链故障。
5d. **`small_model_executor` 把 scaffold 的机制并入 Pico 后，达到 dev 3/3、holdout 2/3**（均值 50.7 s / 34.2 s），
   与 scaffold 通过率相同，但它是**真正的 Pico 主循环**（审批、写盘、完成门、trace 全在环内），且通过题只需 1–2 次模型调用。
   slugify 与 chunk 都在第 2 轮用真实失败输出修正成功；format_bytes 连续两轮相同后早停，不再空转。
   这支持“协议负担 + 会话内自我锚定是主要瓶颈”，但不能外推为稳定解决（3+3 题、k=1）。
6. 当前证据不足以宣称“不训练就让小模型更可靠”；能站住的是：**在这个模型与这 8 个单文件任务上，协议负担与会话内自我锚定是主要瓶颈；Pico 内建 `small_model_executor` 以“每轮重建上下文 + 真实验证”达到 dev 3/3、holdout 2/3，与 Harness 级 scaffold 持平，且通过时只需 1–2 次模型调用**。更大模型、更多任务、k>1 才能判断边界；`format_bytes` 仍是稳定失败点。
7. **P2 只完成了接口**：失败分类已持久化并真机验证；Teacher 契约默认关闭且隐私门禁有单测；Skill schema 已接入 `EvolutionStore`。这些不构成能力提升，也没有训练或真实 Teacher 接管；不能据此声称 P2 的目标（自学习）已经实现。
8. **P3 出现首个正结果，但边界很窄**：full-text loss 的 11 样本 adapter 回退并被注册表拒绝；改为 completion-only loss、137 条 HumanEval train、1 epoch/18 步后，24 题 holdout 上 base **8/24（33.3%）** → adapter **14/24（58.3%）**，注册表批准。但同一 adapter 在 repair holdout 上 **0/3**（base 3/3），说明收益不外溢到 GoalTree 修复任务；这是同分布、单次训练、无 pass@k 的结果，**不能外推为“小模型已解决”或 80% 相对能力**。
8b. **P3 的 repair 迁移实验为负，且第一次负结果是无效的**：首版 repair adapter 因训练只喂文档字符串、评测喂 buggy 代码 + 可见测试，23 题全部 `no_complete_file`（首 token `<|im_end|>`），不能作为证据；把 prompt 收敛到 `sft_format.task_prompt` 后重训（101/128 样本、13 步、loss 0.0680、max seq 1011、allocated 4215.4 MiB），在 23 题 repair holdout 上 base **17/23** → adapter **17/23**（失败集互补，adapter 有 6 题丢失 `from typing import List`），在 `small_model_v1` holdout（3 题）上 base **3/3** → adapter **1/3**。已把该 adapter 注册为 candidate，并用 3 题独立评测触发审批 → **真实拒绝**（回退），approved 仍为 HumanEval 生成 adapter。结论：**该分布上的 repair SFT 未产生净收益，且会伤害 GoalTree 任务，故不上线**；要推进必须换 GoalTree 分布的修复样本（当前仅 5 条已验证、train=3），否则不能声称修复能力提升。
9. **P4/P5 仍是接口与离线门禁**：奖励与路由策略测试通过，但没有用新 adapter 重跑 GRPO，也没有真实路由收益证据。
