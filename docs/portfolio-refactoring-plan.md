# GoalTree & GoalTree-Benchmark 面试冲刺版完整改进方案

> **适用目标**：实习 / 秋招 AI Agent 工程岗作品集与深度技术面试  
> **核心策略**：**做减法、立主线、补闭环、消硬伤**——聚焦为“底座干净无硬伤 + Agent-to-Workflow 闭环严谨 + 评测公平无泄漏”的工程作品集。

---

## 0. 定位重塑与最终目标架构

### 0.1 核心叙事
> **GoalTree 是一个本地优先、可验证的 Agent-to-Workflow 编译与安全执行工作台**：
> - **0 → 1 探索态（通用 Agent）**：面对全新重复性本地任务，由强模型 Agent 使用通用工具完成探索与示范，并**自主编译**出零业务硬编码的沙箱确定性脚本、小模型抽取契约与高风险审计规则；
> - **准入态（真实回放门禁）**：宿主使用**真实小模型**在正向、边界与负例回放集上验证编译产物，通过后才冻结为版本化 Workflow；
> - **1 → N 执行态（Workflow + 小模型 + 关键过程大模型审计）**：后续同类任务由确定性代码执行计算与校验、小模型处理局部模糊语义，并对高风险结果、不变量冲突及抽检样本执行**大模型语义复核**，遇到分布漂移时回落 Teacher Agent 修复升级。

### 0.2 取舍原则
- **保留并强化**：WAL 写前日志与 TOCTOU 审批绑定（`kernel/operations.py`）、确定性命令验收门禁（`kernel/completion.py`）、Fail-Closed SSE 流式恢复（`kernel/providers/streaming.py`）、SSRF 防护（`kernel/web_tools.py`）、`qualify` 反向自检与资产哈希锁定。
- **核心重构**：通用 Agent 底座协议与 KV-Cache；零业务硬编码的 Teacher Workflow 编译器；防静默错误的语义审计门禁；真小模型准入回放；公平无泄漏 Benchmark。
- **降级/瘦身**：既有 10 套手写 `kernel/*_flow.py` 定位为确定性参考引擎/历史对照，不再冒充 Teacher 通用蒸馏产物；边缘实验特性清晰标注边界。

---

## 1. 阶段一（P0）：Agent 通用底座止血与达标

1. **通用原生 Tool Calling（`kernel/providers/clients.py`、`kernel/providers/streaming.py`）**
   - `supports_native_tools` 改为按协议能力配置驱动（默认对标准 `chat_completions` 开启，允许显式关闭），移除对 3 个特定 host/model 的硬编码锁死；
   - 补齐 HTTP 429 `Retry-After` 退避重试与线程安全取消锁；
   - 流式工具调用索引超出 `batch_limit` 时转为可恢复协议错误，修正 `native_tools.py` 报错提示。
2. **Prefix-Stable 上下文与预算量纲修复（`kernel/providers/native_tools.py`、`kernel/agent_loop.py`、`kernel/native_context.py`、`kernel/context_tokens.py`）**
   - 禁止修改 `messages[2]` 与在历史消息前插 `context_state`/`context_memory`/`context_rules`；保持 `[system, initial_user, history...]` 严格 append-only，把动态运行时状态统一放至尾部以保障 KV-Cache 命中；
   - `native` 模式下跳过旧版 12,000 字符 `ContextManager` 硬上限与每步重复 `git` 探测；
   - 默认预算计算改用 `ensure_ascii=False` 并统一换算为估算 Token，消除字节减 Token 量纲错误；修复 `GLMTokenCounter.count()` 遇图片分片崩溃。
3. **快照性能、编辑与死循环保护（`kernel/workspace.py`、`kernel/workbench.py`、`kernel/runtime.py`）**
   - `IGNORED_PATH_NAMES` 补全 `node_modules`/`dist`/`build`/`target`/`artifacts`/`.venv`/`__pycache__`；
   - `legacy_edit` 保留原始 `\r\n` 换行符；
   - 死循环检测升级为滑动窗口（拦截 A-B-A-B 周期循环）。

---

## 2. 阶段二（P0-P1）：零业务硬编码的通用 Workflow 编译器 + 四层语义审计 + 真小模型准入

1. **通用 Workflow 包规范（`compiled_workflow_v1`）**
   - `kernel/workflow_sandbox.py`：AST 白名单静态校验 + 受限纯函数执行环境；
   - `kernel/workflow_compiler.py`：Teacher Agent 输出领域无关的 Workflow 包（`pipeline.py` + `extract_contract.json` + `audit_policy.json` + `replay_suite.json`），零手写业务分支；
   - `kernel/compiled_runner.py`：统一执行器，支持四层门禁：
     - **L1 协议与结构门禁**（解析/Schema/重复键失败触发重试或升级）
     - **L2 业务不变量交叉报警**（确定性不变量冲突自动升级大模型复核）
     - **L3 高风险/不可逆结果非对称语义审核**（大模型对照原文 + 小模型抽取字段做轻量 `PASS / OVERRIDE` 复核）
     - **L4 可配置随机抽检审计**（监控线上静默不一致率，超阈值报警并触发漂移回落）
   - 遇到 Schema/政策哈希漂移时，安全 `hold` 并回落 Teacher Agent 编译 `v2`。
2. **重构准入回放门禁（干掉假人抽取器）**
   - 修复 `kernel/retail_admission.py` 并在通用编译器中强制接入真实小模型抽取器执行回放题（正向 + 边界 + 负样本），并用破坏性规则做负向单测证明门禁 100% 拦住坏规则。
3. **跨 3 个任务族（含 1 个全新零代码盲测族）端到端验证 + 静默错误注入实验**。

---

## 3. 阶段三（P1）：重构科学、公平、抗质疑的 Benchmark

1. **修复评分器与统计层 5 个 Bug（`GoalTree-Benchmark`）**
   - `retail_scoring.py`：强校验 `set(actual) == set(wanted)` 堵住多余伪造退款键漏洞，接入 `unique_object` 拦截重复键，统一 `score_retail` 与 `retail_grade` 的 `evidence` 比较口径；
   - `repeat_benchmark.py`：将 `retail_scoring.py` 纳入 `assets_for()`；修复 `telemetry()` 读取 `calls[*].model_calls`；动态化 `checkpoint_inputs()`；
   - `material_scoring.py`：收紧 `archive/` 白名单为 manifest 引用文件，禁止单字符退化证据。
2. **消除 Holdout 污染 & 建立公平强基线**
   - 将已调优的 12 题降级为 `dev_regression`，新建 50–60 题全新盲测 `holdout_v2`（含多商品、干扰噪声、无请求负样本）；
   - 同口径对照 `G1 (ReAct+Python 强基线)`、`G2 (Compiled+Small 无审核)`、`G3 (Compiled+Small+L2/L3 语义审核)`、`G4 (Compiled+Strong)` 与 `S1 (20% 静默错误注入)`，跑 `repeat=3`，在 `compare_repeat.py` 输出 95% Wilson CI、McNemar 检验与真实 `cost_usd`。
