# 03 · 演进路线（P2–P5）：Teacher、Skill、QLoRA、GRPO、路由

本文件只定义方向、接口与验收门槛，**不含已完成的训练结果**。P0/P1 的实际执行证据见
`01_small_model_baseline.md`、`02_harness_optimization.md`、`04_execution_report.md`。

P2 的三项最小接口已经落地（无训练、无外部 Teacher 调用）：

| P2 子项 | 状态 | 代码 |
|---|---|---|
| 失败分类 | ✅ 已实现并持久化 | `pico/failure_analysis.py`；`TaskState.failure_class` → `task_state.json` / `report.json` / trace |
| Teacher 契约 | ✅ 契约实现，默认关闭 | `pico/teacher.py`；无 provider/API key 时 `TeacherDisabled`；`core` 证据在发送前拒绝 |
| Skill 记录 schema | ✅ 校验与存储接入 | `pico/skill_schema.py`；`EvolutionStore.payload('skill', ...)` 与激活闸门 |
| Teacher 实际接管 / Skill 自动生成 | ❌ 未实现 | 需要显式 provider 与真实留出评测，不能在本轮伪造 |

P3 接口已落地并完成**首个短训练**（4 GB）：137 条 HumanEval train、24 条 holdout；
completion-only 1 epoch/18 步，holdout base **8/24** → adapter **14/24**。
GRPO 仍未训练；结果不外推。

## 0. 参考项目结论（MERA-Evolve，README 级审查）

来源：<https://github.com/yh-yao/MERA-Evolve>（README，2026-11 读取）。

- 目标：用 **verifier-grounded traces** 循环提升小模型；每轮从失败调用中挖掘
  “执行验证过的 teacher 示范”，更新 SkillBook，训练 student LoRA（SFT，可选 GRPO），
  再把学生模型放到**成本校准的路由器 + verifier 兜底**后面。
- 报告的主结果（论文口径，**不是本仓库结果**）：Qwen2.5-Coder-1.5B 在 HumanEval+MBPP
  582 个留出任务上 direct pass 28.7% → 49.7%，部署后 88.3%，成本为 always-large 的 60.8%；
  TAU-2 上 Qwen3.5-2B GRPO 14/35 → 18/35。
- 前置条件：Linux、Bash、NVIDIA GPU、vLLM、verl；训练与推理分离。
- 可借鉴的思想（不照搬架构）：失败→教师示范→**重新执行验证**→入经验池→Skill/SFT/GRPO→
  独立评测→通过才发布；路由器只在有 verifier 兜底时使用。

## 1. P2：Teacher Guidance + Skill 自学习

### 1.1 失败分类（基于现有 trace）

输入只用当前 run 的：任务指令、适用约束、已执行工具与返回、验证器结果、已尝试恢复。
分类枚举（固定字符串，便于统计）：

```
planning | tool_selection | tool_arguments | context_missing |
constraint_violation | output_format | insufficient_reasoning | capability_limit |
infrastructure | unknown
```

P1 的 `small_model_executor` 已在 trace 中记录其中三类：`output_format`（未产出文件）、
`insufficient_reasoning`（新文件但验证失败）、`capability_limit`（连续两轮相同文件）。
P2 的 `pico/failure_analysis.py` 把这张表固定为唯一枚举：从 trace 事件（model_failed、
executor round、stop_reason、tool_error_code、security/scientific）做确定性分类，
写入 `TaskState.failure_class`，并同时出现在 `report.json`、`run_finished`/`failure_classified`
trace 事件与评测行中。不做模型自评，也不把模型的解释当证据。
6 题 `small-executor` 复跑（`D:\1Bio_Soft\small_model_p2_classes\runs.jsonl`）汇总为
`{"capability_limit": 1, "none": 5}`，与 5/6 通过率一致。

### 1.2 Teacher 调用契约（最小）

```python
@dataclass(frozen=True)
class TeacherRequest:
    task_id: str
    failure_class: str
    goal_constraints: list[str]      # 来自 pico/goals.py + goaltree/scientific
    evidence: list[dict]             # 脱敏后的工具收据/验证结果
    allowed_level: str               # 复用 pico/privacy.py: public/general/sensitive/core
    max_output_tokens: int

@dataclass(frozen=True)
class TeacherResponse:
    hypothesis: str
    revised_actions: list[dict]
    verification_conditions: list[str]
    confidence: str                  # low/medium/high，仅记录，不作为正确性
```

实现状态：`pico/teacher.py` 只包含契约与校验，不含任何 provider、API key 读取或网络代码。
`TeacherService()` 默认 `enabled=False`；即使传入 client，也必须显式 `enabled=True`。
`max_level` 只能是 `public/general/sensitive`，`core` 在构造时被拒绝；请求中任何 `core` 证据在调用前
抛 `TeacherDenied`。返回体必须是结构化 JSON，非法响应直接 `ValueError`。

规则：
- 默认关闭；开启需显式配置 teacher provider 与 API key。
- `core` / 禁止外发的内容不得进入 `evidence`；由 `pico/privacy.py` 在传输前拦截。
- Teacher 输出**必须**经过真实执行验证才能进入经验池（见 1.3），不能直接当 Gold。

### 1.3 Skill 记录（复用 `pico/evolution.py` 的候选 + 证据闸门）

沿用现有 `EvolutionStore` 的“候选 → 宿主证据闸门 → 激活”模型，新增字段：

| 字段 | 说明 |
|---|---|
| `skill_id` / `version` | 稳定 ID + 递增版本 |
| `applicability` | 任务类型 / 文件模式 / 工具集合 |
| `preconditions` | 何时可用（例如“单文件修复 + unittest 可验证”） |
| `steps` | 可执行步骤（工具名 + 参数模板） |
| `verify` | 独立验证命令或检查 |
| `failure_conditions` | 何时必须放弃该 Skill |
| `source_trace` | 来源 run / task / verifier 结果 |
| `independent_test` | 该 Skill 在留出任务上的独立测试记录 |

实现状态：`pico/skill_schema.py` 校验上述字段（`steps` 只允许 `{tool, args}` 模板，不接受脚本文本），
`EvolutionStore.payload('skill', body)` 接受该 schema 并做 6000 字符预算检查；`activate` 对带
`independent_test` 的 Skill 额外要求 `passed=true`，并继续要求原有“不同任务的已通过 trial 证据”。
自动生成 Skill、真实留出评测与发布仍**未实现**。

激活门槛（建议）：在同一留出任务集上，开启 Skill 的通过率**不低于**关闭时，
且至少 1 个此前失败的任务转为通过；否则保留为候选，不发布。

## 2. P3：QLoRA SFT（外部 GPU，可选依赖）

实现状态：`training/sft_schema.json`（JSON Schema）、`training/build_sft_samples.py`（从评测输出构建）、
`training/validate_sft.py`（stdlib 校验 CLI）、`training/adapter_registry.py`（独立评测/非回退审批 + 回滚）已实现。
`training/` 不在 `pyproject.toml` 的打包范围内，不进入运行时依赖。
训练执行、Adapter 产出与 GPU 结果已发生一次（见下方短 SFT）；更大规模训练与 GRPO 未运行。

真实数据：从 `D:\1Bio_Soft\small_model_p2_classes`（6 题真实运行，5 题通过）构建
`train=3 / holdout=2` 共 5 条样本，`validate_sft.py` 输出 `samples=5, errors=[]`；
`--cohort train` 只输出 3 条训练样本，避免留出集泄漏。

训练计划：`training/qlora_config.json` + `training/train_qlora.py`。干跑 3 条 train 样本得到
`effective_batch=8, steps_per_epoch=1, total_steps=3, training_executed=false`。

本机 4 GB smoke（`training/smoke_qlora.py`，RTX 3050 Ti Laptop 4095.5 MiB）：
安装 `transformers/peft/trl/bitsandbytes` 后，4-bit QLoRA 1 步在 285 token 上成功
（loss 1.2404，allocated 2610.9 MiB / reserved 3112.0 MiB）；把样本重复到 1024 token 时
allocated 4021.8 MiB / reserved 4792.0 MiB，**超出 4 GB、依赖 Windows 共享内存**。
4 GB 档配置：`training/qlora_config_4gb.json`（`max_seq_len=512`、batch=1、grad_accum=8）。

短 SFT pipeline（已实际执行，结论有边界）：
- 尝试 1（full-text loss）：5 个 dev 任务 × 最多 3 次真实通过 run → 11 条 train；
  10 步、loss 0.9216；3 任务 holdout base **3/3**、adapter **2/3**；
  HumanEval holdout base **8/24**、adapter **4/24**；注册表拒绝（回退）
- 尝试 2（completion-only loss + HumanEval）：164 题转 161 条验证样本（137 train / 24 holdout）；
  1 epoch、18 步、loss 0.1895、seq 768；adapter `D:\tmp\qlora_adapter_he2`
- 独立评测：base **8/24（33.3%）** → adapter **14/24（58.3%）**；
  `AdapterRegistry` 以独立评测通过（14/24 ≥ 8/24），status=approved
- 跨任务检查：同一 adapter 在 `small_model_v1` repair holdout（3 题）上 base **3/3** → adapter **0/3**；
  说明它只适用于 HumanEval 风格生成，**不能直接接入 GoalTree repair executor**
- 边界：同属 HumanEval 分布、n=24、1 epoch、无 pass@k / 置信区间；**不声称 80% 相对能力**，
  也不外推到其他任务族。4 GB 训练依赖 Windows 共享内存（reserved 9434 MiB）
- 尝试 3（repair 格式，训练/评测 prompt 对齐）：`training/build_humaneval_repair_samples.py` 用确定性
  变异（`==`→`!=`、`+`→`-` 等）造 151 条“buggy → canonical”样本（128 train / 23 holdout），
  buggy 变体必须真实跑挂、canonical 必须通过才入库。首版训练只喂 `input.prompt`（文档字符串），
  而评测 prompt 含 buggy 代码 + 可见测试，**训练/评测输入不一致**；由此得到 adapter 23 题全 `no_complete_file`
  （首 token 即 `<|im_end|>`），该结果作废。修正后 `training/sft_format.py::task_prompt` 由训练与评测共用
  （单测 `test_repair_prompt_is_identical_for_training_and_evaluation` 锁定）
- 尝试 3 重训：101/128 条样本在 `max_seq_len=1024` 内（27 条超长跳过），1 epoch / 13 步、
  loss 0.0680、max seq 1011；adapter `D:\tmp\qlora_adapter_repair2`
  （allocated 4215.4 MiB / reserved 10682.0 MiB，**已超出 4 GB、依赖共享内存**，344 s）
- 尝试 3 独立评测：HumanEval repair holdout（23 题）base **17/23** → adapter **17/23**，无净收益；
  两者失败集互补（adapter 修好 base 失败的 6 题，但在另外 6 题上丢弃 `from typing import List` 导致 NameError）
- 尝试 3 跨任务：同一 adapter 在 `small_model_v1` repair holdout（3 题）base **3/3** → adapter **1/3**
  （`top_k` 排序方向错、`format_bytes` 内容错）。已在 `AdapterRegistry` 注册为 `qwen15-repair-aligned-1ep`
  （candidate），用该 3 题独立评测走审批：**拒绝**（`adapter approval would regress against its baseline`），
  approved 仍是 `qwen15-he-completion-only-1ep`
- 结论：prompt 对齐是必要条件，但“HumanEval 单算子变异”这一分布上的 repair SFT 既没有留出增益，
  也不外溢到 GoalTree 任务；下一步需要 **GoalTree 分布**的修复样本（当前已验证样本仅 5 条，train=3）。
  评测脚本已支持 `--max-prompt-tokens`（默认 1536），避免长测试文件被截断。

数据格式：

```json
{
  "task_id": "...",
  "source": {"run_id": "...", "trace_sha256": "...", "verifier": "..."},
  "input": {"prompt": "...", "files": {"...": "..."}},
  "target": {"editable_file": "...", "content": "..."},
  "verified": true,
  "cohort": "train"
}
```

硬性规则：
- 只收 `verified=true` 的样本；Teacher 输出未经执行验证不得入集。
- 训练/留出按任务 ID 隔离；同一任务的近重复变体不得跨集。
- Base 模型不改写；Adapter + 训练配置 + 数据版本 + 评测结果写入 `AdapterRegistry`。
- 无独立评测 → 不允许上线；支持回滚到上一个 approved adapter。
- 本机 4 GB 已执行 1 epoch 短训练（依赖 Windows 共享内存）；更大规模训练与 GRPO 仍需独立 GPU，标记为 Not Run。

## 3. P4：GRPO（仅在 P3 有效且奖励可靠后）

实现状态：`training/grpo_reward.py` 已实现奖励门禁（外部 verifier 0/1、scope 与冻结测试完整性、
Teacher 介入直接不合格、安全事件不合格）。用 `small_model_p2_classes` 的 6 条真实 run 评分：
6 条 eligible，mean reward 0.833；把任一通过样本标记为 Teacher 介入后变为 ineligible。
**GRPO 训练未运行。**

- 奖励来源：外部 verifier（测试通过、约束满足、无越权），**不以 Teacher 主观评分作唯一奖励**。
- 同一任务采样多条轨迹；记录奖励分布与失败模式，检测 reward hacking。
- 训练在 LoRA adapter 上进行；对比 SFT vs SFT+GRPO；同样经过留出评测与注册表审批。
- 没有可靠自动奖励的任务，不进入 GRPO。

## 4. P5：自进化策略与模型路由

实现状态：`pico/routing.py` 已实现确定性策略表（格式失败→重试/Skill；推理失败→SFT/GRPO；
host/contract 失败不训练；Teacher 介入不计入 Student；高价值连续失败才可 Teacher 接管）。
它是**纯函数接口，未接入自动执行**，默认不改变运行行为；真实路由效果需要 P3/P4 的 Adapter 与评测。

端到端汇总：`scripts/evolution_report.py` 把真实运行记录、P4 奖励和 P5 路由写进同一份 JSON。
6 条真实 run 的结果：`mean_reward=0.8333`，routes `{stop: 5, retry_prompt: 1}`
（`format_bytes` 为 `capability_limit`，单次失败先重试而非直接训练）。

路由输入（每条执行记录新增，均可本地计算）：
`task_type`、`student_success`、`failure_class`、`teacher_intervention`、`wall_ms`、
`tokens`、`verify_passed`。

策略候选与判定：
1. 提示/Goal 约束修复：失败集中在 `output_format/planning` 且留出集有同类样本。
2. Skill 更新：同类失败在 2+ 任务重复，且本地 Skill 可覆盖。
3. SFT：跨任务、非格式类失败持续存在，且有 ≥N 条验证样本。
4. GRPO：SFT 已上线且奖励稳定。
5. Teacher 接管：student 连续失败且任务高价值；接管必须记录，不能计入 student 独立成功率。

所有策略更新都必须通过独立留出评测；**LLM 自我判断不能直接触发发布**。

## 5. 与现有代码的对接点

| 能力 | 现有模块 | P2+ 需要的改动 |
|---|---|---|
| 执行记录 | `pico/run_store.py`、trace | 增加 failure_class、teacher 调用记录 |
| 经验/Skill | `pico/evolution.py`、`pico/knowledge.py` | 扩展 Skill 字段与独立测试记录 |
| 隐私 | `pico/privacy.py` | Teacher 传输前按 level/purpose 拦截（已具备机制） |
| 评测 | `pico/evaluation/`、`verify_pristine` | 增加 Student/Teacher/混合三种口径 |
| 模型 | `pico/providers/clients.py` | Teacher 客户端复用 OpenAI-compatible 接口 |
| 训练 | 无 | 新增独立 `training/`（不进入运行时依赖） |

## 6. 硬件与阻塞说明

- 本机：RTX 3050 Ti Laptop 4 GB，无 Linux/CUDA 训练栈。P3/P4 **不可在本机实际训练**。
- 可执行的部分：数据构建、格式校验、CPU 小规模 mock 流程、独立评测脚本。
- 未实测的训练/GRPO 结果一律标记 **Not Run**；已有 24 题短评测，不能外推为普遍提升。
