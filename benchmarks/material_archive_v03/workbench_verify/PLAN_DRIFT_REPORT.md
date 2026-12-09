# GoalTree 材料归档续跑计划漂移修复与宿主重启验收

日期：2026-12-07  
代码：`D:\1_yanjiusheng\实习项目\agent\CodeTrail`  
范围：首次审批前持久化批次计划、续跑只补原计划、宿主重启、阻塞条件、模拟模型响应验收。保留 E 默认路径、二次判定实验开关、工作区现有改动和历史评测；未改 Benchmark 题库/评分器，未推送 GitHub。

---

## 1. 结论

- 首次运行在**第一次写入审批出现前**把本批次计划写入独立文件 `.pico/web/workflow_plans/<plan_id>.json`，包含流程版本/哈希、输入摘要、逐材料分类与路径、每个待提交文件的精确内容和哈希、清单精确内容，以及计划自身 `plan_id`/`digest`。
- `/api/tasks/{id}/resume` 现在只加载原计划并核对，不再重新调用 DeepSeek、Qwen 或二次判定；多次续跑和宿主重启都绑定同一个 `plan_id`。
- 已确认且字节一致的归档记为 `existing_verified`，不产生写入；缺失文件按原计划重新审批；清单只在原计划归档全部确认后提交。
- 输入变化、归档被用户修改、计划损坏、存在未决操作、历史任务无计划，都会在创建新任务前产生明确阻塞，不重新分类、不补写。
- 模拟模型“下次改判为备忘录/待核对”时，续跑模型调用增量为 0；磁盘只有原归档，清单保持原分类。
- 真实浏览器验证“拒绝清单 → 显式继续 → 完成”，页面显示继续原计划、本次补写内容和模型调用 0 次。

---

## 2. 计划持久化设计

位置：`.pico/web/workflow_plans/<plan_id>.json`（工作区 `.pico` 内，不进入工作区差异）。

计划核心字段：

```text
version, plan_id, created_at, task_id, run_id
workflow: {name, version, sha256}
inputs_sha256
materials: 逐材料 branch/decider/status/category/reason/archive_path/evidence/duplicate_of...
writes: [{path, kind(archive|manifest), source, sha256, content}]
manifest: {path, sha256, content}
digest: sha256(canonical plan without digest)
```

- 文件只写一次，后续续跑不修改计划文件；写入进度放在任务摘要 `workflow_summary.writes/delivery` 与操作日志中。
- 首次运行：`runner.execute` 产出候选后，先持久化计划，再发 `workflow_planned` 事件持久化任务快照，然后才进入第一次写入审批。
- 计划持久化失败：直接抛出“无法持久化本批次计划，已停止在写入之前”，不会产生归档、清单或审批。
- 续跑：`resume` 先同步核对计划（不建任务、不调用模型），再创建新任务；`_execute_workflow` 再次校验计划并从 `writes` 取精确内容执行原写入链。

---

## 3. 改前复现

使用模拟模型：首次返回 `meeting_minutes`，第二次返回 `memos` 或 `needs_review`。真实 Workbench 入口、真实审批与操作日志。证据：`drift_pre.json`。

| 场景 | 改前结果 |
|---|---|
| 模型改判备忘录 | 续跑再次调用模型（总调用 2）；磁盘同时存在 `archive/meeting_minutes/s1.txt` 与 `archive/memos/s1.txt`；清单只列新路径 `archive/memos/s1.txt`；任务完成 |
| 模型改判待核对 | 续跑再次调用模型（总调用 2）；旧归档仍在磁盘；清单把该材料标为 `held`；任务完成 |

这正是“续跑重新问模型导致计划漂移”的失败证据。

---

## 4. 改后回归（9 个场景，全部 PASS）

证据：`drift_post.json`。

| # | 场景 | 关键结果 |
|---|---|---|
| 1 | 模型下次改判备忘录 | 续跑模型调用 0（总调用 1）；只保留原归档；清单原路径；`existing_verified=1`；清单只写 1 次；无归档二次写入 |
| 2 | 模型下次改判待核对 | 续跑模型调用 0（总调用 1）；旧归档保留；清单仍为 `archived` 原路径；`existing_verified=1` |
| 3 | 宿主重启 | 重启不补写；任务可恢复；旧审批 409；同一 `plan_id`；新进程模型调用 0；归档不重写；清单写 1 次 |
| 4 | 输入变化 / 归档被改 / 计划损坏 | 三种情况均同步阻塞；模型调用不增加；无新任务；无 manifest；用户文件保留 |
| 5 | 既有 5 个部分交付场景 | 5/5 PASS |
| 6 | 计划无法持久化 | 任务失败在写入之前；无归档、无清单、无审批；错误包含“计划” |
| 7 | 连续两次续跑 | 两次续跑 `plan_id` 相同；总模型调用 1；第一次拒绝清单失败，第二次完成；计划文件字节不变 |
| 8 | 存在未决操作 | 阻塞“存在未决操作”；无模型调用、无新任务、无重放、无清单 |
| 9 | 历史任务无持久化计划 | 任务仍可读；续跑阻塞“没有持久化计划”；无模型调用、无新归档、无清单 |

本轮实际计划标识/摘要示例：

| 场景 | plan_id | plan_digest | 模型调用 |
|---|---|---|---|
| 1 | `plan_e406ef1f6f0448cdca7d4a75` | `2b29dd9016871957aafc2ea2b5f8c2322324ac448669c064363dad618b9d332d` | 1（全部在首次运行） |
| 2 | `plan_77fa7a0c8ce55f7c380609a0` | `c2dc3e369d0b9972a0a06b09330f1bf9554e277afb6fcedf407b9f3d364ef590` | 1 |
| 3 | `plan_12430ab4c56c0b15c4521edd` | `87e972184d30c9a3bd1b6044235c982db6fb3587f8c66199456d6be088b30e54` | 新进程 0 |
| 7 | `plan_701785cfcd15535422a68ab4`（三次视图一致） | 计划文件字节不变 | 1 |

---

## 5. 宿主重启轨迹

`drift_acceptance.py --worker-restart` 在一个独立子进程中：

1. 首次运行归为会议纪要，批准归档；
2. 进入 `manifest.json` 审批等待，写 `drift_restart_ready.json`，保持运行；
3. 主进程确认 ready 后终止子进程（模拟宿主强制退出）。

新进程打开同一工作区：

- `saved_status = waiting_approval`；新 Workbench 将其标记为 `stopped/server_restarted`，并加入 `recoverable_tasks`；
- 旧审批 `expired_approval` 存在，`approve` 返回 409，不可执行；
- 重启本身没有写 manifest，没有新增完成写入；
- 用户点击继续后加载同一 `plan_id`，模型调用 0；归档 `existing_verified` 不重写；仅补写 manifest。

证据：`drift_post.json` 场景 3、`drift_restart_ready.json`、`drift_restart/`。

---

## 6. 阻塞与恢复规则

| 条件 | 行为 |
|---|---|
| 输入摘要变化 | `resume` 同步阻塞“续跑输入已变化…不会重新分类补写” |
| 已归档文件与计划不一致 | 同步阻塞“已归档文件与计划不一致…不会覆盖”，保留用户文件 |
| 计划文件缺失/损坏/摘要不符 | 同步阻塞“计划完整性校验失败” |
| 原计划运行存在 `executing/uncertain/awaiting_approval` | 阻塞“存在未决操作”，不自动关闭、不自动重放 |
| 历史任务无 `workflow_plan` | 任务可读，但续跑阻塞“没有持久化计划”，提示核对后重新运行 |
| 计划无法持久化 | 首次运行在写入前失败，无审批、无归档、无清单 |
| 用户选择“重新运行” | 走重复流程面板新建任务和计划，不使用旧计划 |

所有阻塞都发生在创建新任务之前：不调用模型、不产生新任务、不写入文件。

---

## 7. 真实浏览器验收

脚本：`browser_plan_acceptance.py`（Playwright + 本机 Microsoft Edge）。  
证据：`browser_plan_acceptance.json`、`browser_plan_partial.png`、`browser_plan_completed.png`。

流程：

1. 选择冻结版本 → 运行当前批次；模拟模型归为会议纪要。
2. 批准 `archive/meeting_minutes/s1.txt`，拒绝 `manifest.json`。
3. 页面显示“已落盘 1 份，清单未提交”，继续面板显示 `继续原计划 plan_…`。
4. 此时把模拟模型的下一次回答设为备忘录，点击“继续任务”。
5. 续跑只出现 manifest 审批；批准后完成。
6. 页面显示“继续原计划 … 本次补写 1 个文件 … 模型调用 0 次”“已落盘 1 份，清单已提交”。

断言 11/11 通过：只有原归档、无备忘录归档、清单原路径、同一计划、模型总调用 1、页面显示续跑原计划与补写内容。

---

## 8. 既有回归

- `replay_delivery.py --label drift_regression`：5/5 PASS（证据 `replay_drift_regression.json`）；首次拒绝、仅清单拒绝、正常完成状态保持正确。
- `browser_acceptance.py`：16/16 PASS，原“部分批准 → 继续 → 完成”浏览器路径仍正常。
- `run_verify.py`：成功路径归档 2、待核对 1，清单已提交，判断来源 `program:1/deepseek:2`。
- `run_denial.py`：全部拒绝仍无归档/清单，失败与日志一致。

---

## 9. 测试

```text
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py tests/test_web.py -q
57 passed
```

`python -m py_compile pico/web.py`、`node --check pico/web_assets/app.js` 通过。

---

## 10. 复跑命令

```powershell
cd "d:\1_yanjiusheng\实习项目\agent\CodeTrail"

# 改后 9 个计划漂移/重启/阻塞场景
python benchmarks/material_archive_v03/workbench_verify/drift_acceptance.py --phase post

# 浏览器：拒绝清单 → 继续原计划 → 完成
python benchmarks/material_archive_v03/workbench_verify/browser_plan_acceptance.py

# 既有 5 个部分交付场景
python benchmarks/material_archive_v03/workbench_verify/replay_delivery.py --label post

# 原有浏览器与成功/拒绝回归
python benchmarks/material_archive_v03/workbench_verify/browser_acceptance.py
$env:GOALTREE_TEACHER_KEY=[Environment]::GetEnvironmentVariable('GOALTREE_TEACHER_KEY','User')
$env:GOALTREE_TEACHER_MODEL='deepseek-v4-1-flash-261017'
$env:GOALTREE_TEACHER_BASE_URL='https://ark.cn-beijing.volces.com/api/v3'
python benchmarks/material_archive_v03/workbench_verify/run_verify.py
python benchmarks/material_archive_v03/workbench_verify/run_denial.py

# 测试
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py tests/test_web.py -q
```

---

## 11. 交付文件

| 内容 | 位置 |
|---|---|
| 改前复现 | `workbench_verify/drift_pre.json` |
| 改后 9 场景 | `workbench_verify/drift_post.json`、`drift_acceptance.py` |
| 重启证据 | `workbench_verify/drift_restart_ready.json`、`drift_restart/` |
| 浏览器计划续跑 | `workbench_verify/browser_plan_acceptance.json`、`browser_plan_partial.png`、`browser_plan_completed.png` |
| 既有 5 场景 | `workbench_verify/replay_drift_regression.json`、`workbench_verify/replay_post.json`、`replay_delivery.py` |
| 代码 | `pico/web.py`、`pico/web_assets/app.js` |

历史工作区、E/二次判定历史结果和旧批次保留；未推送 GitHub。

---

## 12. 限制

1. 计划文件保存材料的精确文本内容，便于续跑不再调用模型；这与现有运行产物同处 `.pico`，隐私策略沿用现有工作区边界。
2. 续跑不会重新读取模型或重新分类；如果用户希望采用新输入/新分类，必须显式点击“运行当前批次”新建计划。
3. 宿主重启验收使用独立子进程并强制终止，覆盖真实进程退出和审批失效；浏览器验收使用本机 Edge headless。
4. 历史任务没有计划时只保证可读和明确阻塞，不提供自动迁移；需要人工核对后重新运行。
