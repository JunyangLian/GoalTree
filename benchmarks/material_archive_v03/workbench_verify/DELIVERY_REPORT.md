# GoalTree 材料归档部分交付修复与可重放验收

日期：2026-12-07  
代码：`D:\1_yanjiusheng\实习项目\agent\CodeTrail`  
范围：仅修复 Workbench 材料归档的部分交付状态、续跑与显示；保留 E 默认行为与二次判定实验开关；使用确定性材料，未重跑模型对照；未修改评分器，未推送 GitHub。

---

## 1. 结论

- 归档数与任务回答现在按**本轮实际落盘的归档文件**统计，并逐项关联来源材料；不再依赖成功写入的 manifest。
- 清单有独立提交状态；归档已落盘但清单未提交时，任务保持失败并显示“已落盘 N 份，清单未提交”，列出失败/拒绝/未尝试/冲突路径。
- 拒绝、尚未尝试、写入失败、内容冲突、语义待核对、重复主件是否落盘均可区分。
- 续跑复用现有 `/api/tasks/<id>/resume` 入口；已有相同归档被记录为 `existing_verified`，不产生第二次写入；用户改过的归档报冲突并保留用户内容；清单只在归档全部确认后提交。
- 真实浏览器（Playwright + 本机 Edge）完成“选择冻结版本 → 部分批准并拒绝 → 查看结果 → 显式继续 → 完成交付”，页面、磁盘、操作日志互相一致。

---

## 2. 根因与修复

**根因**：旧实现用成功写入的 `manifest.json` 的 `entries` 计算 `archived/duplicates/held`。部分批准或仅拒绝清单时 manifest 未写入，计数恒为 0；`committed` 已记录真实写入但未用于交付统计。

**修复**（[pico/web.py](file:///d:/1_yanjiusheng/实习项目/agent/CodeTrail/pico/web.py#L1439-L1690)）：

1. `pico/material_flow.py` 的归档 trace 增加 `archive_path`，把来源材料与计划写入路径关联。
2. `_execute_workflow` 逐路径记录状态：
   - `committed`：本轮新写入并校验磁盘内容一致；
   - `existing_verified`：续跑时磁盘已有完全相同内容，未再次写入；
   - `rejected`：审批被拒绝；
   - `failed`：写入失败或写入后校验不一致；
   - `not_attempted`：前面的归档未完成，未尝试；
   - `conflict`：现有归档内容与本次计划不同（用户修改或旧操作不确定），保留现有文件。
3. 新增 `workflow_summary` 字段（复用现有摘要结构）：
   - `archived`：本轮确认落盘的归档数；
   - `delivery`：`landed/written/existing_verified/rejected/failed/not_attempted/conflicts`；
   - `manifest`：`path/status/submitted/error/previous_present`；
   - `writes`：每个计划路径的 `path/source/status/error`；
   - `inputs_sha256`、`resume_of`。
4. `materials` 中归档项增加 `delivery`/`written`；重复项增加 `main_landed`。
5. 任务回答改为“已落盘 N 份，清单已提交/未提交”，并列出拒绝、未尝试、失败和冲突。
6. 清单规则：
   - 任一归档未确认时不再尝试清单；
   - 旧清单存在且内容不同，仍需审批后才能替换；拒绝时保留旧清单并标记 `previous_present`；
   - 旧清单内容与本次计划相同则 `existing_verified`，不重复写入。
7. 续跑：
   - `resume` 对 workflow 任务携带原 `name/version/sha256` 与 `resume_of`；
   - `_execute_workflow` 校验冻结版本/哈希与 `inputs_sha256`；
   - 已有归档逐字节比较；相同跳过，不同报冲突且不覆盖；
   - 历史任务快照加载补齐 `workflow_run`/`workflow_summary`，缺少新字段的旧快照按旧字段展示，不补造成功状态。
8. 浏览器详情（[app.js](file:///d:/1_yanjiusheng/实习项目/agent/CodeTrail/pico/web_assets/app.js#L336-L361)）显示实际交付、清单状态、逐材料交付状态、重复主件是否落盘；失败 workflow 任务显示“继续任务”入口（[index.html](file:///d:/1_yanjiusheng/实习项目/agent/CodeTrail/pico/web_assets/index.html#L43-L47)）。

---

## 3. 改前 / 改后复现（同一输入与断言）

证据：`replay_pre.json`（改前，场景 2/3）、`replay_post.json`（改后，场景 1–5）。

| 场景 | 改前 | 改后 |
|---|---|---|
| 2：批准第一份、拒绝第二份 | 磁盘 1 份；摘要归档 0；无 `writes`/`manifest`；回答“归档 0”；失败 | 磁盘 1 份；`archived=1`；`rejected=1`、`not_attempted=1`；清单 `not_attempted/submitted=false`；回答“已落盘 1 份，清单未提交” |
| 3：批准全部归档、拒绝清单 | 磁盘 3 份、旧清单保留；摘要归档 0；回答“归档 0” | 磁盘 3 份、旧清单保留；`archived=3`；清单 `rejected/submitted=false/previous_present=true`；回答“已落盘 3 份，清单未提交” |

改前保存的失败证据：`replay_pre.json`；改后同一断言全部通过：`replay_post.json`。

---

## 4. 五个可重放验收场景

运行：`python replay_delivery.py --label post` → **5/5 PASS**。

| 场景 | 关键断言 | 结果 |
|---|---|---|
| 1 全部批准 | 3 归档 + 清单落盘；摘要 3；清单已提交；原件不变；日志每个文件 1 次完成 | PASS |
| 2 第一份批准、第二份拒绝 | 落盘 1；`rejected=1`、`not_attempted=1`；清单未提交；回答正确 | PASS |
| 3 全部归档批准、仅拒绝清单 | 落盘 3；清单 `rejected`；旧清单逐字节保留；回答“已落盘 3 份，清单未提交” | PASS |
| 4 用户继续 | 第二次仅写缺失的 2 归档 + 清单；第一份 `existing_verified`；该文件续跑操作数 0 | PASS |
| 5 续跑前用户改动已归档文件 | 续跑请求被同步阻塞（“已归档文件与计划不一致”）；用户内容保留；清单未写；无新任务、无第二次写入 | PASS |

场景 4 逐文件写入次数：

- 第一次运行：`archive/memos/d2.txt` 1 次完成；`archive/receipts/d1.txt` 1 次被拒绝。
- 续跑：`archive/receipts/d1.txt`、`archive/reports/d3.txt`、`manifest.json` 各 1 次完成；`archive/memos/d2.txt` 0 次（`existing_verified`）。

场景 5：续跑前修改已归档文件时，`resume` 在创建新任务前同步阻塞，提示“已归档文件与计划不一致”，用户修改保留，未产生新任务或第二次写入。

---

## 5. 真实浏览器验收

脚本：`browser_acceptance.py`（Playwright，本机 Microsoft Edge 158，headless）。  
证据：`browser_acceptance.json`、`browser_partial.png`、`browser_completed.png`。

流程与页面/磁盘/日志核对：

1. 打开 Workbench，重复流程面板列出 `material-archive-executable v1`，选择后点击“运行当前批次”。
2. 第一次审批 `archive/memos/d2.txt` → 允许；第二次审批 `archive/receipts/d1.txt` → 拒绝。
3. 页面显示“已落盘 1 份，清单未提交”，出现“继续任务”；磁盘只有 `archive/memos/d2.txt`，无 manifest；日志：d2 完成 1，d1 拒绝 1，d3 未尝试。
4. 点击“继续任务”，依次批准 `archive/receipts/d1.txt`、`archive/reports/d3.txt`、`manifest.json`。
5. 页面显示“已落盘 3 份，清单已提交”；磁盘 3 归档 + manifest（3 条 entries）；续跑日志：d2 无操作，d1/d3/manifest 各完成 1 次；原件保持不变。

浏览器断言 16/16 通过（`browser_acceptance.json.checks`）。

---

## 6. 既有入口回归

- 成功路径 `run_verify.py`：任务 `completed`，manifest 写入，归档 2、待核对 1，判断来源 `program:1/deepseek:2`，审批 3、操作日志 3，原件保留；摘要新增 `manifest.submitted=true`、`delivery.landed=2`。
- 全部拒绝 `run_denial.py`：任务失败、无 manifest、无 archive、原件保留、`failures` 可见、`committed=[]`、回答说明未完成、操作日志有拒绝记录。

---

## 7. 测试

```text
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py tests/test_web.py -q
57 passed in 16.15s
```

另：`python -m py_compile pico/web.py pico/material_flow.py` 通过。

---

## 8. 复跑命令

```powershell
cd "d:\1_yanjiusheng\实习项目\agent\CodeTrail"

# 5 个可重放场景
python benchmarks/material_archive_v03/workbench_verify/replay_delivery.py --label post

# 真实浏览器（Playwright + 本机 Edge）
python benchmarks/material_archive_v03/workbench_verify/browser_acceptance.py

# 成功路径与全拒绝路径
$env:GOALTREE_TEACHER_KEY=[Environment]::GetEnvironmentVariable('GOALTREE_TEACHER_KEY','User')
$env:GOALTREE_TEACHER_MODEL='deepseek-v4-1-flash-261017'
$env:GOALTREE_TEACHER_BASE_URL='https://ark.cn-beijing.volces.com/api/v3'
python benchmarks/material_archive_v03/workbench_verify/run_verify.py
python benchmarks/material_archive_v03/workbench_verify/run_denial.py

# 测试
python -m pytest tests/test_material_flow.py tests/test_repeatable.py tests/test_ledger_flow.py tests/test_web.py -q
```

---

## 9. 交付文件

| 内容 | 位置 |
|---|---|
| 改前复现证据 | `workbench_verify/replay_pre.json` |
| 改后五场景 | `workbench_verify/replay_post.json`、`replay_delivery.py` |
| 浏览器证据 | `workbench_verify/browser_acceptance.json`、`browser_partial.png`、`browser_completed.png`、`browser_acceptance.py` |
| 成功/拒绝回归 | `workbench_verify/verification.json`、`denial.json` 及对应 workspace |
| 代码 | `pico/web.py`、`pico/material_flow.py`、`pico/web_assets/app.js`、`pico/web_assets/index.html` |

已有工作区、历史 `material_archive_v03` 批次和 E/二次判定报告保留；未推送 GitHub。

---

## 10. 限制

1. 续跑会重新执行同一冻结流程以重建候选计划；本轮使用确定性材料验证，不涉及语义材料的模型调用。语义材料续跑仍会再次调用 DeepSeek，但已有归档不会重复写入。
2. 冲突判断基于当前计划与磁盘内容逐字节比较；若用户修改后又恰好等于计划内容，会按 `existing_verified` 处理。
3. 浏览器验收使用本机 Edge + Playwright headless；截图与 JSON 为证据，未使用远程浏览器。
4. 旧任务快照没有 `writes/manifest/delivery` 时，界面继续显示旧字段，不推断或补造成功状态。
