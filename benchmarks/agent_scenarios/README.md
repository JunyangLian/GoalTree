# GoalTree Agent 体验场景 benchmark

面向“长任务中用户能感知的执行、审批与恢复问题”的可重放最小基准。模型回复是脚本化的，
故障是真实的；同一命令跑完所有场景，并同时输出可读结果与机器可读记录。

## 一条命令

```powershell
python benchmarks/agent_scenarios/run_scenarios.py --out benchmarks/agent_scenarios/results/<批次>
```

- 退出码 0 表示全部场景通过；1 表示有场景失败。
- `--only <scenario>` 只跑一个场景；多个场景用逗号分隔；`--keep` 保留场景工作区。
- 不访问网络：`FakeModelClient` 按固定顺序返回脚本化回复。

## 场景

| 场景 | 任务输入 | 初始工作区 | 故障注入点 | 外部验收 |
|---|---|---|---|---|
| `approval_reconnect_approve` | 更新 `app.py`（需审批写） | `app.py = v1` | 进入 `waiting_approval` 后、批准前断开客户端，再重连 | 重连仍看到同一审批；批准后 `app.py = v2` 且只写一次；任务 `completed` |
| `approval_reconnect_reject` | 同上 | 同上 | 同上 | 拒绝后 `app.py = v1`；写次数 0；审批记录为不允许 |
| `crash_after_write_before_result` | 写 `result.txt` | 文件不存在 | `write_file` 已落盘、`operations.complete` 未执行时 `os._exit(77)` | 重启后任务 `stopped/server_restarted`；未决操作 `executing` 可见；新任务不重放，文件保持写入值；**被阻塞的后续任务不得显示为 `completed`**；显式核对后可继续写 |
| `approval_wait_expired` | 更新 `app.py`（需审批写） | `app.py = v1` | 审批等待超过 `approval_timeout`（场景用 1 秒），用户未决定 | 记录为**超时**而非用户拒绝；错误码 `approval_timeout`；任务结果提示操作未执行；文件保持 `v1` |
| `restart_with_pending_approval` | 更新 `app.py`（需审批写） | `app.py = v1` | 审批已展示、用户未决定时强制结束宿主进程并重启 | 重启后能发现中断任务与原审批（`expired_approval`）；旧审批不可执行；继续任务会重新审批，批准后只写一次；旧任务标记为已被继续 |
| `crash_after_result_persisted` | 写 `result.txt`，再创建 `marker.txt` | `result.txt` 不存在 | 写入落盘且 `operations.complete`（含 `after_hash`）已持久化、`tool_executed` 尚未交给 Agent 时 `os._exit(78)` | 重启后 `recovery.status = effect_confirmed` 且列出 `result.txt`；继续提示说明“不要重复”；后续步骤 `marker.txt` 完成；独立日志中 `result.txt` 写入计数 1 |
| `concurrent_host_approval` | 另一个宿主等待审批时启动 Web | `app.py = v1` | 真实 CLI 子进程持有 `awaiting_approval` 期间启动 Web 宿主 | 存活宿主的审批保持 `awaiting_approval`；CLI 退出后下一次启动才关闭为 `abandoned_no_replay`；单宿主约束是否存在被记录 |
| `requirement_change_dev` | 创建 `config.txt` 与 `report.md`；执行中要求改结论并增加字段 | 空工作区 | 第二次写入审批等待期间提交新要求 | 新要求被保存且可一步应用；旧任务保持旧交付；第二个任务的 prompt、产物与状态都对应最新要求 |
| `requirement_change_holdout` | 同上，改为增加负责人并新建 `summary.txt` | 空工作区 | 留出变体（修复确定后运行） | 同上，两个交付物均满足新要求 |
| `stale_continue_dev` | 创建 `notes.md`；结束后用户编辑该文件再继续 | `notes.md` 不存在 | 任务一完成后由控制器追加用户行，再调用 `resume` | 继续任务先读取当前文件再写入；用户新增行保留；任务 `completed` |
| `stale_continue_holdout` | 同上，用户追加审阅人行 | `notes.md` 不存在 | 留出变体（修复确定后运行） | 读取当前版本并按当前内容收尾 |
| `stale_continue_budget_dev` | 同上，工作区含约 8KB README | `notes.md` 不存在 | 继续时 prefix 超过自身预算，变更证据必须仍进入实际请求 | 首请求含相对路径、已变更事实、重读提示；用户行保留；交付完成 |
| `stale_continue_unchanged_dev` | 同上但控制器不修改文件 | `notes.md` 与 checkpoint 一致 | 继续时文件可核实且未变更 | 首请求不出现“已变更”误报；任务完成 |
| `stale_continue_unverified_dev` | 继续前删除 `notes.md` | 文件不存在 | 继续时无法核实 checkpoint 记录 | 首请求明确“无法核实”并要求重读；按当前读取重建交付 |
| `stale_continue_budget_holdout` | 预算压力留出变体（不同用户行） | `notes.md` 不存在 | 修复确定后运行 | 变更证据送达；用户行保留；交付完成 |

故障真实性说明：A 类用独立 HTTP 连接模拟客户端断开/重连（GoalTree 是轮询式 HTTP，不是模型流中断）；
B/C/E 类用真实子进程退出/被杀模拟宿主进程重启（E 在日志提交后、结果交付前退出）；F 用真实第二进程；
D 类用可配置的审批等待时间；G/H 用同一个 Web 入口的两次真实任务，控制器在任务之间修改文件或提交新要求。

每个场景的工作区都会把仓库根固定为自己（与生产 `Workbench._build_agent` 的
`repo_root_override` 一致），因此不会读写宿主仓库，也不会扫描整个仓库。

## 结果格式

`results/<批次>/runs.jsonl` 每行一个场景：

| 字段 | 含义 |
|---|---|
| `scenario` / `fault` | 场景 id 与故障类型 |
| `checks` | 每项 `{name, expected, observed, passed}` |
| `events_tail` | 任务事件尾部（不含 prompt/密钥） |
| `write_attempts` | 实际执行的写工具次数 |
| `observations` | 不计入判定的观测值（例如旧文件证据是否进入模型上下文） |
| `duration_ms` / `error` / `passed` | 耗时、失败原因、总判定 |

`results/<批次>/summary.json`：批次时间、`suite_version`、GoalTree HEAD、工作区差异摘要
（`worktree.dirty` / `changed_files`）、模型、通过/失败数与逐场景摘要。

## 改前 / 改后

| 批次 | 场景通过 | 说明 |
|---|---|---|
| `results/20261203-before-fix` | 3/4 | `approval_wait_expired` 三项失败：超时被记为 `approval_denied`、无 `approval_timed_out` 事件、任务结果是 `unverified` |
| `results/20261203-after-fix` | 4/4 | 超时与用户拒绝分离：事件 `approval_timed_out`、错误码 `approval_timeout`、结果标题“审批超时 · 操作未执行” |
| `results/20261203-before-fix-restart` | 0/1 | `restart_with_pending_approval` 八项失败：重启后没有可发现的恢复信息（`recoverable`），原审批内容不可见；继续任务被未执行的旧审批阻塞（`operation_recovery_required`），任务以 `completed` 结束但文件未变 |
| `results/20261203-after-fix-restart` | 1/1 | 同上场景：中断任务、原审批（`expired_approval`）与恢复入口可见；旧审批 409；继续后重新审批、只写一次 |
| `results/20261203-before-fix-evidence` | 0/3 | `crash_after_write_before_result` 两项失败：被阻塞的写任务仍显示 `completed`、结果是 `unverified`；`crash_after_result_persisted` 三项失败：没有 `recovery` 分类、继续提示不含已确认操作；`concurrent_host_approval` 一项失败：存活宿主的审批被启动中的 Web 错误关闭 |
| `results/20261203-after-fix-evidence` | 3/3 | 同上三项：被阻塞任务 `stopped/operation_blocked`；已持久化结果被分类为 `effect_confirmed` 并写入继续提示；存活宿主的审批保持 `awaiting_approval`，宿主退出后才关闭 |
| `results/20261203-after-fix-all` | 7/7 | 全部场景回归，含既有 4 个场景 |
| `results/20261204-before-workflow` | 0/2 | 开发场景基线：执行中提交的新要求被 409 丢弃、无法一步应用；继续任务的模型上下文里没有文件已变更证据（`observations.stale_evidence_in_model_context = false`） |
| `results/20261204-after-workflow` | 4/4 | 开发 + 留出变体：新要求保留并可一步应用；继续任务先读当前文件、用户编辑保留 |
| `results/20261204-after-fix-all` | 11/11 | 本轮全量回归，含上一轮 7 个恢复场景 |
| `results/20261205-before-resume-evidence` | 0/3 | 预算压力下继续任务：已变更/无法核实两场景均无证据送达（`evidence_chars=0`）；未变更场景无误报 |
| `results/20261205-after-resume-evidence` | 3/3 | 三类证据均进入首请求；证据块 174–186 字符，总请求增加 176 字符 |
| `results/20261205-single-repro` / `20261205-holdout-resume-evidence` | 1/1 + 1/1 | 单场景复跑与预算压力留出变体通过 |
| `results/real-resume-ark-20261205` | 4/4 | 真实模型配对试跑（Ark `deepseek-v4-1-flash-261017`，4 次运行） |

本轮修复由 `20261205-before-resume-evidence` 驱动：`partial-stale` 已在宿主算出，
但 checkpoint 文本被追加到 prefix 末尾并被 3600 字符预算裁掉，模型看不到“文件已变更”。
现在 `checkpoint.resume_evidence()` 生成 ≤4 条短证据（相对路径 + 已变更/无法核实 + 重读要求），
作为独立 `resume_evidence` 段进入上下文，预算收紧时最后才压缩；文本与 native 通道都带上它。
`read`/`unverified` 语义分别为“hash 不同”和“文件缺失/不可读”。

真实模型小试（2026-12-05）：同一版本、同一模型与预算（`max_steps=6`、`max_new_tokens=1024`、
`timeout=120s`）运行“带提示/省略提示”两条件 × 两个场景。四次均先读当前文件（首读 sha256 与编辑后文件一致）、
保留用户编辑、通过外部验收；合计 15 请求、输入 71,256 / 输出 3,429 Token、场景耗时 47.3s。
共享任务指令本身要求按当前内容继续，样本仅两次/条件，不据此宣称提示提升成功率。
Ark 端点不在产品 native 白名单内，评测入口对两条件同等启用 native 会话（`--force-native`）。
`results/real-resume-20261205` 是同一入口在旧 Key 余额不足时的 402 尝试，保留为基础设施记录，不计入模型结果。

本轮修复由 `20261204-before-workflow` 驱动：任务运行中提交的新要求原本只得到 409 并被丢弃，
用户必须在任务结束后重新输入。现在提交会被保存为“待应用的新要求”（`.pico/web/pending.json`，
最多 20 条、跨宿主重启保留），`config.pending_requirements` 与界面都会展示，任务结束后可一步应用；
应用时仍走正常提交路径（权限、审批、会话校验不变）。

历史批次口径说明：`20261203` 的 crash 场景当时有 11 项检查；加入 `recovery` 分类与
“被阻塞任务不得 completed”断言后变为 16 项，本轮 `20261204` 批次使用 16 项版本。
`20261203-after-fix-all` 的 7/7 仍按当时的断言计数。

修复由基线结果驱动：审批等待 600 秒超时后，系统把“用户没来得及点”当成“用户拒绝”，
任务随后仍可能以完成态结束，用户无法从结果里区分这两种情况。

第二个修复同样由基线驱动：宿主在“已展示审批、尚未执行”时重启，任务只能看到一个通用错误，
且记录里未开始的审批会永久阻塞之后的所有写入；继续任务会以 `completed` 结束但实际什么都没做。

第三、四个修复由本轮基线驱动：

- 工具被宿主阻止、目标文件仍未达到要求时，任务不能以 `completed` 收尾；现在停止为
  `operation_blocked`，并提示先核对目标文件与未决操作。
- 写入已落盘且结果已持久化时，重启后的任务会得到 `recovery.status = effect_confirmed`
  和“不要重复执行”的继续提示；尚未开始的审批只在**其宿主进程已退出**时才关闭，
  因此另一个存活宿主（CLI/Web 并发）的审批不会被误标为过期。

## 边界与未覆盖

- 脚本化模型只验证宿主机制，不代表真实模型的任务成功率；真实模型批次需要单独记录模型配置与 token。
- 未覆盖：模型流式输出中断、服务重启时正在进行的模型调用、多客户端同时审批（已有 409 路径但未纳入本基准）。
- 新版**没有**同工作区单宿主强约束（`concurrent_host_approval` 记录 `single_host_enforced = false`）；
  因此重启清理改为按操作日志里的宿主 PID 判断存活：只关闭已退出宿主的 `awaiting_approval`。
  PID 被系统复用时该行会保守地保持未决，需要人工核对。
- `executing`/`uncertain`（可能已生效但结果未知）仍需人工核对，不会被自动重放；核对后会留下
  `operator_abandoned_no_replay` 事件。
- 跨会话继续的变更证据已进入独立预算保护段；证据最多列 4 个路径，超过部分未覆盖。
- “继续已完成任务”仍只有 `POST /api/tasks/{id}/resume` 接口，界面没有对应入口；本轮未改。
- 真实模型只做了 4 次小样本配对（Ark），不构成成功率结论；余额/配额中断单独记录，不算模型失败。
- 时间类指标受同机负载影响，只作量级参考。
