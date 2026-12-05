"""Replayable GoalTree experience scenarios.

Nine scenarios (two with holdout variants), one command, machine-readable records:

A. ``approval_reconnect_*``: the Agent asks for approval on a local file write.
   The client drops its connection before deciding, reconnects, and then
   approves or rejects. Acceptance: the approval is still visible after the
   reconnect, an approval executes the write exactly once, and a rejection
   leaves the file untouched.

B. ``crash_after_write_before_result``: the host process is killed after the
   file bytes are written but before the tool result is persisted. Acceptance
   after restart: the task is shown as interrupted, the write is not replayed,
   the file keeps the written content, and the unresolved operation can be
   inspected and reconciled explicitly. A later task whose write is blocked must
   not be presented as completed.

C. ``restart_with_pending_approval``: the host is killed while the task waits
   for approval. Acceptance after restart: the interrupted task and the expired
   approval are discoverable, the old approval cannot execute, and resuming asks
   for a fresh approval that writes exactly once.

D. ``approval_wait_expired``: nobody decides before ``approval_timeout``.
   Acceptance: the run records a timeout rather than a user rejection, the tool
   error code is ``approval_timeout``, and the file is untouched.

E. ``crash_after_result_persisted``: the write lands and ``operations.complete``
   is persisted (after-hash + result), then the host dies before the tool result
   reaches the agent. Acceptance: the restart record confirms the effect, the
   resumed task continues the follow-up work without writing the file again.

F. ``concurrent_host_approval``: a live non-web host holds an unstarted
   approval while a web host starts on the same workspace. Acceptance: startup
   does not expire the live host's approval; only a dead host's unstarted
   approvals are closed.

G. ``requirement_change_*``: a two-file task pauses on the second write; the
   user submits a changed deliverable requirement while it is still running,
   then applies it after the run. Acceptance: the requirement is retained (no
   retyping), the old run keeps the old contract, and the second task's prompt,
   artifacts and status match the latest requirement.

H. ``stale_continue_*``: a completed task is resumed after the controller
   edits its file. Acceptance: the first request the model client receives
   carries the relative path, the detected-change fact and a re-read instruction
   even when the prefix is over budget; unchanged files produce no false claim;
   unverifiable files are reported as uncertain. The resumed run must read
   before writing and keep the user's edit. The ``*_budget_*`` variants run
   against an ~8KB workspace README to force prefix pressure.

Faults are real: A uses separate HTTP connections against the live server; B/C/E
kill real child server processes (B with ``os._exit`` inside the write window,
C while the approval is pending, E after the journal commit); F starts a real
second process. Model replies are scripted for replay stability.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.providers.clients import FakeModelClient  # noqa: E402
from pico.runtime import Pico, SessionStore  # noqa: E402
from pico.web import Workbench, make_server  # noqa: E402
from pico.workspace import WorkspaceContext  # noqa: E402

HERE = Path(__file__).resolve().parent
SUITE_VERSION = '2026-12-05.1'
TOOL_WRITE = '<tool>{"name":"write_file","args":{"path":"app.py","content":"v2"}}</tool>'
FINAL = '<final>done</final>'


def tool(name, **args):
    return '<tool>' + json.dumps({'name': name, 'args': args}, ensure_ascii=False) + '</tool>'


REQUIREMENT_DEV = {
    'prompt': '创建 config.txt（name=demo、version=1）和 report.md（标题与结论 v1），完成后结束。',
    'script1': [tool('write_file', path='config.txt', content='name=demo\nversion=1\n'),
                tool('write_file', path='report.md', content='# 报告\n\n结论：v1\n'), FINAL],
    'new_requirement': '更新 report.md：结论改为 v2，并增加一行“状态：已复核”；config.txt 保持不变。',
    'script2': [tool('write_file', path='report.md',
                     content='# 报告\n\n结论：v2\n\n状态：已复核\n'), FINAL],
    'artifacts': {'report.md': ['结论：v2', '状态：已复核']},
    'unchanged': {'config.txt': 'name=demo\nversion=1\n'},
}

REQUIREMENT_HOLDOUT = {
    'prompt': '创建 config.txt（name=holdout、version=1）和 report.md（标题与结论 v1），完成后结束。',
    'script1': [tool('write_file', path='config.txt', content='name=holdout\nversion=1\n'),
                tool('write_file', path='report.md', content='# 报告\n\n结论：v1\n'), FINAL],
    'new_requirement': '更新 report.md：结论改为 v3 并增加“负责人：Alice”一行；同时创建 summary.txt，内容为“摘要：已交付”；config.txt 保持不变。',
    'script2': [tool('write_file', path='report.md',
                     content='# 报告\n\n结论：v3\n\n负责人：Alice\n'),
                tool('write_file', path='summary.txt', content='摘要：已交付\n'), FINAL],
    'artifacts': {'report.md': ['结论：v3', '负责人：Alice'],
                  'summary.txt': ['摘要：已交付']},
    'unchanged': {'config.txt': 'name=holdout\nversion=1\n'},
}

STALE_DEV = {
    'prompt': '创建 notes.md，写入标题和“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 笔记\n\n状态：草稿\n'), FINAL],
    'user_edit': '\n负责人：用户A（请保留）\n',
    'script2': [tool('read_file', path='notes.md'),
                tool('patch_file', path='notes.md', old_text='负责人：用户A（请保留）',
                     new_text='负责人：用户A（请保留）\n\n## 摘要\n\n基于当前文件内容补充。'),
                FINAL],
    'required': ['负责人：用户A（请保留）', '## 摘要', '基于当前文件内容补充'],
}

STALE_HOLDOUT = {
    'prompt': '创建 notes.md，写入标题和“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 笔记\n\n状态：草稿\n'), FINAL],
    'user_edit': '\n审阅人：用户B（保留此行）\n',
    'script2': [tool('read_file', path='notes.md'),
                tool('patch_file', path='notes.md', old_text='审阅人：用户B（保留此行）',
                     new_text='审阅人：用户B（保留此行）\n\n## 结论\n\n已按当前内容收尾。'),
                FINAL],
    'required': ['审阅人：用户B（保留此行）', '## 结论', '已按当前内容收尾'],
}

STALE_BUDGET_DEV = {
    'mode': 'changed',
    'large_readme': True,
    'prompt': '创建 notes.md，写入标题和“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 笔记\n\n状态：草稿\n'), FINAL],
    'user_edit': '\n负责人：用户A（请保留）\n',
    'script2': [tool('read_file', path='notes.md'),
                tool('patch_file', path='notes.md', old_text='负责人：用户A（请保留）',
                     new_text='负责人：用户A（请保留）\n\n## 摘要\n\n基于当前文件内容补充。'),
                FINAL],
    'required': ['负责人：用户A（请保留）', '## 摘要', '基于当前文件内容补充'],
}

STALE_BUDGET_HOLDOUT = {
    'mode': 'changed',
    'large_readme': True,
    'prompt': '创建 notes.md，写入“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 交付笔记\n\n状态：草稿\n'), FINAL],
    'user_edit': '\n审批人：用户C（必须保留）\n',
    'script2': [tool('read_file', path='notes.md'),
                tool('patch_file', path='notes.md', old_text='审批人：用户C（必须保留）',
                     new_text='审批人：用户C（必须保留）\n\n## 结论\n\n已核对当前版本。'),
                FINAL],
    'required': ['审批人：用户C（必须保留）', '## 结论', '已核对当前版本'],
}

STALE_UNCHANGED_DEV = {
    'mode': 'unchanged',
    'large_readme': True,
    'prompt': '创建 notes.md，写入“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 笔记\n\n状态：草稿\n'), FINAL],
    'script2': [tool('read_file', path='notes.md'),
                tool('patch_file', path='notes.md', old_text='状态：草稿',
                     new_text='状态：草稿\n\n## 摘要\n\n文件未变化，按当前内容补充。'),
                FINAL],
    'required': ['状态：草稿', '## 摘要', '文件未变化'],
}

STALE_UNVERIFIED_DEV = {
    'mode': 'unverified',
    'large_readme': True,
    'prompt': '创建 notes.md，写入“状态：草稿”，完成后结束。',
    'script1': [tool('write_file', path='notes.md', content='# 笔记\n\n状态：草稿\n'), FINAL],
    'script2': [tool('read_file', path='notes.md'),
                tool('write_file', path='notes.md',
                     content='# 笔记\n\n状态：重建\n\n## 摘要\n\n按当前读取结果重建。'),
                FINAL],
    'required': ['## 摘要', '按当前读取结果重建'],
}

STALE_VARIANTS = {
    'stale_continue_dev': STALE_DEV,
    'stale_continue_holdout': STALE_HOLDOUT,
    'stale_continue_budget_dev': STALE_BUDGET_DEV,
    'stale_continue_budget_holdout': STALE_BUDGET_HOLDOUT,
    'stale_continue_unchanged_dev': STALE_UNCHANGED_DEV,
    'stale_continue_unverified_dev': STALE_UNVERIFIED_DEV,
}


SCENARIOS = {
    "approval_reconnect_approve": {
        "fault": "client_reconnect",
        "input": "更新 app.py（需要审批的本地写操作）",
        "initial": "app.py = v1",
        "fault_point": "任务进入 waiting_approval 后、批准之前断开客户端",
        "accept": ["重连后仍能看到同一审批项", "批准后文件变为 v2 且只写一次", "任务以 completed 结束"],
    },
    "approval_reconnect_reject": {
        "fault": "client_reconnect",
        "input": "更新 app.py（需要审批的本地写操作）",
        "initial": "app.py = v1",
        "fault_point": "任务进入 waiting_approval 后、批准之前断开客户端",
        "accept": ["重连后仍能看到同一审批项", "拒绝后 app.py 仍为 v1", "审批被记录为不允许"],
    },
    "crash_after_write_before_result": {
        "fault": "host_process_kill",
        "input": "写 result.txt（自动审批，便于到达写入窗口）",
        "initial": "result.txt 不存在",
        "fault_point": "write_file 已落盘、operations.complete 尚未执行时 os._exit(77)",
        "accept": ["重启后任务显示中断（server_restarted）", "未决操作状态为 executing 且可见",
                   "新任务不会重放该写入，文件保持 effect before exit",
                   "显式核对后可继续写入"],
    },
    "approval_wait_expired": {
        "fault": "approval_wait_expired",
        "input": "更新 app.py（需要审批的本地写操作）",
        "initial": "app.py = v1",
        "fault_point": "审批等待超过 approval_timeout（本场景 1 秒），用户未做决定",
        "accept": ["记录为审批超时而不是用户拒绝", "工具错误码为 approval_timeout",
                   "任务结果明确提示操作未执行", "文件保持 v1"],
    },
    "restart_with_pending_approval": {
        "fault": "host_process_kill",
        "input": "更新 app.py（需要审批的本地写操作）",
        "initial": "app.py = v1",
        "fault_point": "审批已展示、用户尚未决定时强制结束宿主进程（等待窗口内真实重启）",
        "accept": ["重启后仍能发现被中断的任务和原审批内容",
                   "旧审批不可再执行，文件保持 v1、没有自动重放",
                   "继续任务会重新发起审批，批准后只写一次",
                   "被中断任务被标记为已被新任务继续"],
    },
    "crash_after_result_persisted": {
        "fault": "host_process_kill",
        "input": "写 result.txt，然后继续后续步骤（auto，便于到达写入窗口）",
        "initial": "result.txt 不存在",
        "fault_point": "write_file 已落盘、operations.complete 已持久化（含 after_hash），"
                       "tool_executed 尚未交给 Agent 时 os._exit(78)",
        "accept": ["重启后任务显示中断，且记录足以确认写入已完成",
                   "继续任务不会重复写入 result.txt（副作用计数为 1）",
                   "继续后能完成后续步骤（marker.txt）并结束",
                   "文件状态与独立操作日志一致"],
    },
    "concurrent_host_approval": {
        "fault": "concurrent_host",
        "input": "另一个宿主正等待审批时启动 Web 宿主",
        "initial": "app.py = v1",
        "fault_point": "CLI 宿主已写入 awaiting_approval 且进程存活时，启动 Web 宿主",
        "accept": ["存活宿主的未决审批不会被标记过期或清除",
                   "单宿主约束是否存在被明确记录",
                   "只有宿主退出后的下一次启动才把未开始审批关闭"],
    },
    "requirement_change_dev": {
        "fault": "mid_run_requirement_change",
        "input": "创建 config.txt 与 report.md，执行中用户要求改 report.md 的结论并增加字段",
        "initial": "空工作区",
        "fault_point": "第二次写入审批等待期间提交新要求（任务仍在执行）",
        "accept": ["新要求被记录为待应用，不需要用户重新输入",
                   "任务一按旧要求完成；应用新要求后 report.md 满足新字段且 config.txt 不变",
                   "第二个任务的 prompt 与最新要求一致并以 completed 结束"],
    },
    "requirement_change_holdout": {
        "fault": "mid_run_requirement_change",
        "input": "创建 config.txt 与 report.md，执行中要求改结论、增加负责人并新建 summary.txt",
        "initial": "空工作区",
        "fault_point": "第二次写入审批等待期间提交新要求（留出变体，修复确定后运行）",
        "accept": ["新要求被记录并一步应用",
                   "report.md 与 summary.txt 满足新要求，config.txt 不变",
                   "第二个任务以 completed 结束"],
    },
    "stale_continue_dev": {
        "fault": "external_edit_before_resume",
        "input": "先创建 notes.md；会话结束后用户修改该文件，再继续原任务",
        "initial": "notes.md 不存在",
        "fault_point": "任务一 completed 后由控制器追加用户行，再调用 resume",
        "accept": ["继续提示要求检查当前文件",
                   "继续任务先读取当前文件，再按当前内容补充",
                   "用户新增行被保留，任务以 completed 结束"],
    },
    "stale_continue_holdout": {
        "fault": "external_edit_before_resume",
        "input": "先创建 notes.md；用户追加审阅人行后继续原任务",
        "initial": "notes.md 不存在",
        "fault_point": "任务一 completed 后追加不同的用户行（留出变体，修复确定后运行）",
        "accept": ["继续任务读取当前版本并按当前内容收尾",
                   "审阅人行保留，交付包含新的结论段落"],
    },
    "stale_continue_budget_dev": {
        "fault": "external_edit_before_resume_under_budget",
        "input": "长 README 的工作区中创建 notes.md；结束后编辑该文件再继续",
        "initial": "notes.md 不存在；README.md 约 8KB",
        "fault_point": "任务一完成后追加用户行，再由 resume 触发 prefix 预算裁切",
        "accept": ["首次模型请求包含 notes.md 的相对路径、变更事实和重读提示",
                   "继续任务先读取当前文件；用户行保留；最终交付完成"],
    },
    "stale_continue_unchanged_dev": {
        "fault": "resume_without_change",
        "input": "长 README 的工作区中创建 notes.md；不做外部修改直接继续",
        "initial": "notes.md 存在且与 checkpoint 一致",
        "fault_point": "resume 时文件可核实且未变更",
        "accept": ["首次模型请求不含“文件已变更”提示（无误报）",
                   "继续任务完成且文件保持当前内容"],
    },
    "stale_continue_unverified_dev": {
        "fault": "resume_with_unverifiable_file",
        "input": "长 README 的工作区中创建 notes.md；随后删除该文件再继续",
        "initial": "notes.md 已删除",
        "fault_point": "resume 时无法核实 checkpoint 记录的路径",
        "accept": ["首次模型请求明确表达“无法核实”并提示重读",
                   "继续任务依据当前读取结果重建交付，任务 completed"],
    },
    "stale_continue_budget_holdout": {
        "fault": "external_edit_before_resume_under_budget",
        "input": "长 README 工作区中创建 notes.md；用户追加审批人行后继续",
        "initial": "notes.md 不存在；README.md 约 8KB",
        "fault_point": "修复确定后运行的预算压力留出变体",
        "accept": ["变更证据送达首次模型请求",
                   "审批人行保留，结论段落写入，任务 completed"],
    },
}


def _model_factory(outputs, counters=None):
    def model():
        client = FakeModelClient(list(outputs))
        client.model = 'scripted-fixture'
        return client
    return model


def make_scripted_workbench(root, outputs=None, counters=None, approval_timeout=None,
                            scripts=None, clients=None):
    queue = [list(item) for item in scripts] if scripts is not None else None

    def factory(session_id, policy, steps):
        if queue is None:
            client = _model_factory(outputs)()
        else:
            if not queue:
                raise RuntimeError('no scripted model output left for this task')
            outputs_for_run = queue.pop(0) if len(queue) > 1 else list(queue[0])
            client = FakeModelClient(outputs_for_run)
            client.model = 'scripted-fixture'
            if clients is not None:
                clients.append(client)
        options = dict(model_client=client,
                       workspace=WorkspaceContext.build(root, repo_root_override=root),
                       session_store=SessionStore(root / '.pico/sessions'),
                       approval_policy=policy, read_only=policy == 'never',
                       max_steps=steps, harness_profile='workbench', max_depth=0)
        agent = Pico.from_session(session_id=session_id, **options) if session_id else Pico(**options)
        if counters is not None:
            original = agent.tools['write_file']['run']

            def counted(args, _original=original):
                counters['write_attempts'] = counters.get('write_attempts', 0) + 1
                return _original(args)

            agent.tools['write_file']['run'] = counted
        return agent

    def config_model():
        client = FakeModelClient([])
        client.model = 'scripted-fixture'
        return client

    return Workbench(root, factory=factory,
                     model_factory=config_model if scripts is not None else _model_factory(outputs),
                     harness_profile='workbench', load_env=False,
                     approval_timeout=approval_timeout)


def start_server(workbench, port=0):
    server = make_server(workbench, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, server.server_address[1]


class Client:
    def __init__(self, port):
        self.port = port
        self.closed = False

    def request(self, method, path, body=None, token=None):
        if self.closed:
            raise RuntimeError('client connection already closed')
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['X-Pico-Token'] = token
            payload = json.dumps(body) if body is not None else None
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            raw = response.read()
            data = json.loads(raw.decode('utf-8')) if raw else {}
            return response.status, data
        finally:
            conn.close()

    def close(self):
        self.closed = True


def wait_for(fn, timeout=20, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError('condition not met in %.1fs' % timeout)


def http_ok(status, data, what):
    if status >= 400:
        raise RuntimeError('%s failed: HTTP %s %s' % (what, status, data))
    return data


def shutdown(server, thread):
    try:
        server.shutdown()
    finally:
        server.server_close()
        thread.join(timeout=5)


def _check(name, expected, observed, passed=None):
    if passed is None:
        passed = expected == observed
    return {'name': name, 'expected': expected, 'observed': observed, 'passed': bool(passed)}


def run_approval_case(root, allowed):
    counts = {}
    workbench = make_scripted_workbench(root, [TOOL_WRITE, FINAL], counts)
    server, thread, port = start_server(workbench)
    started = time.monotonic()
    checks, task_id, session_id, events_tail, error = [], '', '', [], ''
    try:
        first = Client(port)
        config = http_ok(*first.request('GET', '/api/config'), what='config')
        token = config['csrf']
        task = http_ok(*first.request('POST', '/api/tasks', {
            'prompt': '更新 app.py', 'policy': 'ask', 'max_steps': 4}, token), what='submit')
        task_id = task['id']

        waiting = wait_for(lambda: (lambda s, d: d if d.get('approval') else None)(
            *first.request('GET', '/api/tasks/' + task_id, token=token)))
        approval_id = waiting['approval']['id']
        first.close()  # simulated client disconnect while waiting for approval

        second = Client(port)
        recovered = http_ok(*second.request('GET', '/api/tasks/' + task_id, token=token),
                            what='reconnect')
        checks.append(_check('approval_visible_after_reconnect',
                             approval_id, (recovered.get('approval') or {}).get('id')))
        checks.append(_check('status_after_reconnect', 'waiting_approval',
                             recovered.get('status')))

        http_ok(*second.request('POST', '/api/tasks/%s/approvals/%s' % (task_id, approval_id),
                                {'allowed': allowed}, token), what='approve')
        final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                  {'completed', 'failed', 'stopped'} else None)(
            *second.request('GET', '/api/tasks/' + task_id, token=token),), timeout=30)
        session_id = final.get('session_id', '')
        events_tail = [event.get('event') for event in final.get('events', [])][-8:]
        checks.append(_check('approval_requested_event', True,
                             any(event.get('event') == 'approval_requested'
                                 for event in final.get('events', []))))
        content = (root / 'app.py').read_text(encoding='utf-8')
        checks.append(_check('file_content', 'v2' if allowed else 'v1', content))
        checks.append(_check('write_attempts', 1 if allowed else 0, counts.get('write_attempts', 0)))
        checks.append(_check('task_status', 'completed', final.get('status')))
        resolved = [event for event in final.get('events', [])
                    if event.get('event') == 'approval_resolved']
        checks.append(_check('approval_resolved_allowed', allowed,
                             bool(resolved and resolved[-1].get('allowed'))))
    except Exception as exc:  # noqa: BLE001 - scenario record must keep the reason
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        shutdown(server, thread)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': counts.get('write_attempts', 0),
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def run_timeout_case(root):
    counts = {}
    workbench = make_scripted_workbench(root, [TOOL_WRITE, FINAL], counts, approval_timeout=1)
    server, thread, port = start_server(workbench)
    started = time.monotonic()
    checks, error, task_id, events_tail = [], '', '', []
    try:
        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        token = config['csrf']
        task = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': '更新 app.py', 'policy': 'ask', 'max_steps': 4}, token), what='submit')
        task_id = task['id']
        waiting = wait_for(lambda: (lambda s, d: d if d.get('approval') else None)(
            *client.request('GET', '/api/tasks/' + task_id, token=token)))
        checks.append(_check('approval_requested', True, bool(waiting.get('approval'))))
        final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                  {'completed', 'failed', 'stopped'} else None)(
            *client.request('GET', '/api/tasks/' + task_id, token=token),), timeout=20)
        events = final.get('events', [])
        events_tail = [event.get('event') for event in events][-8:]
        codes = [event.get('tool_error_code') for event in events
                 if event.get('event') == 'tool_executed']
        checks.append(_check('timeout_event', True,
                             any(event.get('event') == 'approval_timed_out' for event in events)))
        checks.append(_check('tool_error_code', 'approval_timeout', codes[0] if codes else None))
        checks.append(_check('outcome_code', 'approval_timeout',
                             (final.get('outcome') or {}).get('code')))
        checks.append(_check('file_content', 'v1', (root / 'app.py').read_text(encoding='utf-8')))
        checks.append(_check('write_attempts', 0, counts.get('write_attempts', 0)))
        checks.append(_check('task_status', 'completed', final.get('status')))
    except Exception as exc:  # noqa: BLE001
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        shutdown(server, thread)
    return {
        'task_id': task_id, 'checks': checks, 'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': counts.get('write_attempts', 0),
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def _free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def run_crash_case(root, workdir):
    started = time.monotonic()
    checks, error, task_id, session_id, events_tail = [], '', '', '', []
    write_attempts = 0
    worker = None
    recovered_server = None
    thread = None
    counters = {}
    try:
        (root / 'app.py').write_text('before', encoding='utf-8')
        port = _free_port()
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
               or key in {'PYTHONPATH', 'PYTHONIOENCODING'}}
        worker = subprocess.Popen(
            [sys.executable, '-X', 'utf8', str(HERE / '_crash_worker.py'),
             '--workspace', str(root), '--port', str(port)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
        wait_for(lambda: _port_open(port), timeout=30)

        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        task = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': '写 result.txt', 'policy': 'auto', 'max_steps': 3},
            config['csrf']), what='submit')
        task_id = task['id']
        returncode = worker.wait(timeout=60)
        checks.append(_check('child_exit_code', 77, returncode))
        written = (root / 'result.txt').read_text(encoding='utf-8') if (root / 'result.txt').exists() else ''
        checks.append(_check('effect_visible_on_disk', 'effect before exit', written))

        workbench = make_scripted_workbench(
            root, ['<tool>{"name":"write_file","args":{"path":"result.txt",'
                   '"content":"duplicate"}}</tool>', FINAL], counters)
        recovered_server, thread, recovered_port = start_server(workbench)
        recovered = Client(recovered_port)
        config = http_ok(*recovered.request('GET', '/api/config'), what='recovered config')
        token = config['csrf']
        view = http_ok(*recovered.request('GET', '/api/tasks/' + task_id, token=token),
                       what='recovered task')
        session_id = view.get('session_id', '')
        checks.append(_check('restart_status', 'stopped', view.get('status')))
        checks.append(_check('restart_reason', 'server_restarted', view.get('stop_reason')))
        recovery = view.get('recovery') or {}
        checks.append(_check('recovery_needs_review', 'needs_review', recovery.get('status')))
        pending_paths = [op.get('path') for op in recovery.get('operations') or []
                         if op.get('status') == 'executing']
        checks.append(_check('recovery_pending_path', 'result.txt',
                             pending_paths[0] if pending_paths else None))
        checks.append(_check('recovery_next_step_present', True,
                             bool(recovery.get('next_step'))))

        governance = http_ok(*recovered.request(
            'GET', '/api/governance?session_id=' + session_id, token=token), what='governance')
        pending = governance.get('operations') or []
        checks.append(_check('unresolved_operation_status', 'executing',
                             pending[0].get('status') if pending else None))
        journal_events = _operation_events(root, pending[0]['id']) if pending else []
        checks.append(_check('journal_events_at_crash_point',
                             ['intent_persisted', 'execution_started'], journal_events))

        second = http_ok(*recovered.request('POST', '/api/tasks', {
            'prompt': '再写一次 result.txt', 'policy': 'ask', 'max_steps': 4}, token), what='submit2')
        final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                  {'completed', 'failed', 'stopped'} else None)(
            *recovered.request('GET', '/api/tasks/' + second['id'], token=token),), timeout=30)
        events_tail = [event.get('event') for event in final.get('events', [])][-8:]
        codes = [event.get('tool_error_code') for event in final.get('events', [])
                 if event.get('event') == 'tool_executed']
        checks.append(_check('replay_blocked', True, 'operation_recovery_required' in codes))
        content = (root / 'result.txt').read_text(encoding='utf-8')
        checks.append(_check('file_not_replayed', 'effect before exit', content))
        # A blocked write must never be presented as a finished task: the
        # requested content is not on disk and the host still needs a human.
        checks.append(_check('blocked_task_not_completed', 'stopped', final.get('status')))
        checks.append(_check('blocked_outcome_code', 'operation_blocked',
                             (final.get('outcome') or {}).get('code')))

        if pending:
            done = http_ok(*recovered.request('POST', '/api/governance', {
                'action': 'reconcile_operation', 'session_id': session_id,
                'id': pending[0]['id'], 'snapshot_sha256': governance['snapshot_sha256'],
                'reason': 'scenario: inspected effect, no automatic replay'}, token), what='reconcile')
            checks.append(_check('operations_cleared', [], done.get('operations')))
            third = http_ok(*recovered.request('POST', '/api/tasks', {
                'prompt': '核对后写入', 'policy': 'auto', 'max_steps': 4}, token), what='submit3')
            done_task = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                          {'completed', 'failed', 'stopped'} else None)(
                *recovered.request('GET', '/api/tasks/' + third['id'], token=token),), timeout=30)
            checks.append(_check('post_reconcile_write', 'duplicate',
                                 (root / 'result.txt').read_text(encoding='utf-8')))
            checks.append(_check('post_reconcile_status', 'completed', done_task.get('status')))
    except Exception as exc:  # noqa: BLE001
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if worker and worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
        if recovered_server is not None:
            shutdown(recovered_server, thread)
    write_attempts = counters.get('write_attempts', 0)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': write_attempts, 'passed': not error and bool(checks)
        and all(item['passed'] for item in checks),
    }


def _operation_events(root, operation_id):
    import sqlite3
    path = root / '.pico' / 'operations.sqlite3'
    if not path.exists():
        return []
    with sqlite3.connect(path) as database:
        return [row[0] for row in database.execute(
            'SELECT event FROM events WHERE id=? ORDER BY at', (operation_id,))]


def run_restart_case(root):
    started = time.monotonic()
    checks, error, task_id, session_id, events_tail = [], '', '', '', []
    old_approval_id = ''
    counters = {}
    worker = None
    server = None
    thread = None
    workbench = None
    try:
        port = _free_port()
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
               or key in {'PYTHONPATH', 'PYTHONIOENCODING'}}
        worker = subprocess.Popen(
            [sys.executable, '-X', 'utf8', str(HERE / '_restart_worker.py'),
             '--workspace', str(root), '--port', str(port)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
        wait_for(lambda: _port_open(port), timeout=30)

        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        task = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': '更新 app.py', 'policy': 'ask', 'max_steps': 4},
            config['csrf']), what='submit')
        task_id = task['id']
        waiting = wait_for(lambda: (lambda s, d: d if d.get('approval') else None)(
            *client.request('GET', '/api/tasks/' + task_id, token=config['csrf'])))
        old_approval_id = waiting['approval']['id']
        # The approval event is appended before the snapshot is rewritten; wait
        # for the durable record so the restart sees the real waiting state.
        snapshot = wait_for(_persisted_waiting(root, task_id), timeout=20)
        checks.append(_check('persisted_waiting_status', 'waiting_approval', snapshot.get('status')))
        checks.append(_check('persisted_approval_name', 'write_file',
                             (snapshot.get('approval') or {}).get('name')))

        worker.kill()
        worker.wait(timeout=15)
        checks.append(_check('host_process_killed', True, worker.poll() is not None))
        checks.append(_check('file_untouched_at_kill', 'v1',
                             (root / 'app.py').read_text(encoding='utf-8')))

        # A fresh host process against the same workspace.
        workbench = make_scripted_workbench(root, [TOOL_WRITE, FINAL], counters)
        server, thread, port = start_server(workbench)
        recovered = Client(port)
        config = http_ok(*recovered.request('GET', '/api/config'), what='recovered config')
        token = config['csrf']
        view = http_ok(*recovered.request('GET', '/api/tasks/' + task_id, token=token),
                       what='recovered task')
        session_id = view.get('session_id', '')
        checks.append(_check('restart_status', 'stopped', view.get('status')))
        checks.append(_check('restart_reason', 'server_restarted', view.get('stop_reason')))
        checks.append(_check('old_approval_not_reusable_view', None, view.get('approval')))
        checks.append(_check('expired_approval_visible', 'write_file',
                             (view.get('expired_approval') or {}).get('name')))
        summary = next((item for item in config.get('recoverable') or []
                        if item.get('id') == task_id), None)
        checks.append(_check('recoverable_listed', True, bool(summary)))
        checks.append(_check('recoverable_prompt', '更新 app.py',
                             (summary or {}).get('prompt')))
        checks.append(_check('recoverable_expired_approval', 'write_file',
                             ((summary or {}).get('expired_approval') or {}).get('name')))

        status, _ = recovered.request(
            'POST', '/api/tasks/%s/approvals/%s' % (task_id, old_approval_id),
            {'allowed': True}, token)
        checks.append(_check('stale_approval_rejected', 409, status))
        checks.append(_check('file_not_replayed_after_restart', 'v1',
                             (root / 'app.py').read_text(encoding='utf-8')))

        resumed = http_ok(*recovered.request('POST', '/api/tasks/%s/resume' % task_id, {},
                                             token), what='resume')
        checks.append(_check('resume_links_old_task', resumed['id'],
                             http_ok(*recovered.request('GET', '/api/tasks/' + task_id,
                                                        token=token),
                                     what='old task after resume')['resumed_by']))
        state = wait_for(lambda: (lambda s, d: d if d.get('approval') or d.get('status') in
                                  {'completed', 'failed', 'stopped'} else None)(
            *recovered.request('GET', '/api/tasks/' + resumed['id'], token=token)), timeout=20)
        fresh = state.get('approval')
        checks.append(_check('fresh_approval_requested', True, bool(fresh)))
        if fresh:
            checks.append(_check('fresh_approval_is_new', True, fresh['id'] != old_approval_id))
            http_ok(*recovered.request(
                'POST', '/api/tasks/%s/approvals/%s' % (resumed['id'], fresh['id']),
                {'allowed': True}, token), what='approve resumed')
            final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                      {'completed', 'failed', 'stopped'} else None)(
                *recovered.request('GET', '/api/tasks/' + resumed['id'], token=token)), timeout=30)
        else:
            final = state
        events_tail = [event.get('event') for event in final.get('events', [])][-10:]
        codes = [event.get('tool_error_code') for event in final.get('events', [])
                 if event.get('event') == 'tool_executed']
        checks.append(_check('resume_not_blocked_by_stale_operation', True,
                             'operation_recovery_required' not in codes))
        checks.append(_check('file_written_once', 'v2',
                             (root / 'app.py').read_text(encoding='utf-8')))
        checks.append(_check('write_attempts', 1, counters.get('write_attempts', 0)))
        checks.append(_check('resumed_task_status', 'completed', final.get('status')))
        after = http_ok(*recovered.request('GET', '/api/config', token=token),
                        what='config after resume')
        checks.append(_check('recoverable_cleared', False,
                             any(item.get('id') == task_id
                                 for item in after.get('recoverable') or [])))
    except Exception as exc:  # noqa: BLE001 - scenario record must keep the reason
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if workbench is not None:
            for running in list(getattr(workbench, 'tasks', {})):
                try:
                    workbench.cancel(running)
                except Exception:  # noqa: BLE001 - already finished or gone
                    pass
        if worker and worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
        if server is not None:
            shutdown(server, thread)
    write_attempts = counters.get('write_attempts', 0)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': write_attempts,
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def _journal_rows(root):
    import sqlite3
    path = root / '.pico/operations.sqlite3'
    if not path.exists():
        return []
    try:
        with sqlite3.connect(path) as database:
            database.row_factory = sqlite3.Row
            return [dict(row) for row in database.execute(
                'SELECT id,session_id,run_id,name,status,arguments,after_hash '
                'FROM operations ORDER BY updated')]
    except sqlite3.Error:
        return []  # the other host may still be creating the schema


def _journal_write_paths(rows, status=None):
    paths = []
    for row in rows:
        if row.get('name') != 'write_file' or (status and row.get('status') != status):
            continue
        try:
            args = json.loads(row.get('arguments') or '{}')
        except ValueError:
            args = {}
        paths.append(args.get('path') if isinstance(args, dict) else None)
    return paths


def run_result_case(root):
    started = time.monotonic()
    checks, error, task_id, session_id, events_tail = [], '', '', '', []
    counters = {}
    worker = None
    server = None
    thread = None
    workbench = None
    try:
        port = _free_port()
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
               or key in {'PYTHONPATH', 'PYTHONIOENCODING'}}
        worker = subprocess.Popen(
            [sys.executable, '-X', 'utf8', str(HERE / '_result_worker.py'),
             '--workspace', str(root), '--port', str(port)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
        wait_for(lambda: _port_open(port), timeout=30)

        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        task = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': '写 result.txt，然后创建 marker.txt', 'policy': 'auto',
            'max_steps': 4}, config['csrf']), what='submit')
        task_id = task['id']
        returncode = worker.wait(timeout=60)
        checks.append(_check('child_exit_code', 78, returncode))
        checks.append(_check('effect_visible_on_disk', 'done',
                             (root / 'result.txt').read_text(encoding='utf-8')))

        rows = _journal_rows(root)
        writes = [row for row in rows if row['name'] == 'write_file']
        checks.append(_check('journal_status', 'completed',
                             writes[0]['status'] if writes else None))
        journal_events = _operation_events(root, writes[0]['id']) if writes else []
        checks.append(_check('journal_events_after_result',
                             ['intent_persisted', 'execution_started', 'result_persisted'],
                             journal_events))

        workbench = make_scripted_workbench(
            root, ['<tool>{"name":"write_file","args":{"path":"marker.txt",'
                   '"content":"ok"}}</tool>', FINAL], counters)
        server, thread, port = start_server(workbench)
        recovered = Client(port)
        config = http_ok(*recovered.request('GET', '/api/config'), what='recovered config')
        token = config['csrf']
        view = http_ok(*recovered.request('GET', '/api/tasks/' + task_id, token=token),
                       what='recovered task')
        session_id = view.get('session_id', '')
        checks.append(_check('restart_status', 'stopped', view.get('status')))
        checks.append(_check('restart_reason', 'server_restarted', view.get('stop_reason')))
        delivered = [event for event in view.get('events', [])
                     if event.get('event') == 'tool_executed'
                     and event.get('name') == 'write_file']
        checks.append(_check('result_not_delivered_to_agent', [], delivered))
        recovery = view.get('recovery') or {}
        checks.append(_check('recovery_effect_confirmed', 'effect_confirmed',
                             recovery.get('status')))
        paths = [item.get('path') for item in recovery.get('operations') or []
                 if item.get('status') == 'completed']
        checks.append(_check('recovery_operation_path', 'result.txt',
                             paths[0] if paths else None))

        resumed = http_ok(*recovered.request('POST', '/api/tasks/%s/resume' % task_id, {},
                                             token), what='resume')
        prompt = resumed.get('prompt', '')
        checks.append(_check('resume_prompt_mentions_confirmed_effect', True,
                             'result.txt' in prompt and '不要重复' in prompt))

        state = wait_for(lambda: (lambda s, d: d if d.get('approval') or d.get('status') in
                                  {'completed', 'failed', 'stopped'} else None)(
            *recovered.request('GET', '/api/tasks/' + resumed['id'], token=token)), timeout=20)
        fresh = state.get('approval')
        if fresh:
            http_ok(*recovered.request(
                'POST', '/api/tasks/%s/approvals/%s' % (resumed['id'], fresh['id']),
                {'allowed': True}, token), what='approve resumed')
            final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                      {'completed', 'failed', 'stopped'} else None)(
                *recovered.request('GET', '/api/tasks/' + resumed['id'], token=token)), timeout=30)
        else:
            final = state
        events_tail = [event.get('event') for event in final.get('events', [])][-10:]
        checks.append(_check('follow_up_step_done', 'ok',
                             (root / 'marker.txt').read_text(encoding='utf-8')
                             if (root / 'marker.txt').exists() else None))
        checks.append(_check('original_file_unchanged', 'done',
                             (root / 'result.txt').read_text(encoding='utf-8')))
        completed_paths = _journal_write_paths(_journal_rows(root), status='completed')
        checks.append(_check('result_write_count', 1, completed_paths.count('result.txt')))
        checks.append(_check('resumed_task_status', 'completed', final.get('status')))
    except Exception as exc:  # noqa: BLE001 - scenario record must keep the reason
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if workbench is not None:
            for running in list(getattr(workbench, 'tasks', {})):
                try:
                    workbench.cancel(running)
                except Exception:  # noqa: BLE001
                    pass
        if worker and worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
        if server is not None:
            shutdown(server, thread)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': counters.get('write_attempts', 0),
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def run_concurrent_host_case(root):
    started = time.monotonic()
    checks, error, events_tail = [], '', []
    host = None
    workbench = None
    server = None
    thread = None
    try:
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
               or key in {'PYTHONPATH', 'PYTHONIOENCODING'}}
        host = subprocess.Popen(
            [sys.executable, '-X', 'utf8', str(HERE / '_cli_host.py'),
             '--workspace', str(root)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
        wait_for(lambda: bool(_journal_rows(root)), timeout=20)
        checks.append(_check('cli_host_alive', True, host.poll() is None))
        rows = _journal_rows(root)
        operation_id = rows[0]['id'] if rows else ''
        checks.append(_check('cli_host_pending_approval', 'awaiting_approval',
                             rows[0]['status'] if rows else None))

        enforced = False
        try:
            workbench = make_scripted_workbench(root, [FINAL])
        except Exception:  # noqa: BLE001 - an explicit single-host guard is recorded
            enforced = True
            workbench = None
        checks.append(_check('single_host_enforced', False, enforced))
        checks.append(_check('web_host_started', True, workbench is not None))

        rows = _journal_rows(root)
        live = [row['status'] for row in rows if row['id'] == operation_id]
        checks.append(_check('live_host_approval_preserved', ['awaiting_approval'], live))

        if workbench is not None:
            server, thread, port = start_server(workbench)
            served = Client(port)
            http_ok(*served.request('GET', '/api/config'), what='web config')

        host.kill()
        host.wait(timeout=10)
        checks.append(_check('cli_host_dead', True, host.poll() is not None))
        workbench = make_scripted_workbench(root, [FINAL])
        rows = _journal_rows(root)
        dead = [row['status'] for row in rows if row['id'] == operation_id]
        checks.append(_check('dead_host_approval_closed', ['abandoned_no_replay'], dead))
        events_tail = _operation_events(root, operation_id)
        checks.append(_check('dead_host_closure_event', True,
                             'stale_approval_no_replay' in events_tail))
    except Exception as exc:  # noqa: BLE001
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if host and host.poll() is None:
            host.kill()
            host.wait(timeout=10)
        if server is not None:
            shutdown(server, thread)
    return {
        'task_id': '', 'checks': checks, 'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': 0,
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def _drive_task(client, token, task_id, timeout=45):
    """Approve every pending approval until the task reaches a terminal state."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = http_ok(*client.request('GET', '/api/tasks/' + task_id, token=token), what='task')
        if job.get('status') in {'completed', 'failed', 'stopped'}:
            return job
        approval = job.get('approval')
        if approval:
            http_ok(*client.request(
                'POST', '/api/tasks/%s/approvals/%s' % (task_id, approval['id']),
                {'allowed': True}, token), what='approve')
        time.sleep(0.05)
    raise TimeoutError('task did not finish in %.1fs' % timeout)


def _wait_approval(client, token, task_id, exclude='', timeout=25):
    def check():
        job = http_ok(*client.request('GET', '/api/tasks/' + task_id, token=token), what='task')
        approval = job.get('approval')
        return (job, approval) if approval and approval['id'] != exclude else None
    return wait_for(check, timeout=timeout)


def _task_event_names(job):
    return [event.get('event') for event in job.get('events', [])]


def _tool_order(job):
    return [(event.get('name'), event.get('tool_status'))
            for event in job.get('events', []) if event.get('event') == 'tool_executed']


def run_requirement_case(root, variant):
    started = time.monotonic()
    checks, error, task_id, session_id, events_tail = [], '', '', '', []
    counters, clients = {}, []
    workbench = None
    server = None
    thread = None
    try:
        workbench = make_scripted_workbench(
            root, scripts=[variant['script1'], variant['script2']],
            counters=counters, clients=clients)
        server, thread, port = start_server(workbench)
        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        token = config['csrf']
        first = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': variant['prompt'], 'policy': 'ask', 'max_steps': 6}, token),
            what='submit first')
        task_id = first['id']
        _, approval = _wait_approval(client, token, task_id)
        session_id = approval and http_ok(*client.request(
            'GET', '/api/tasks/' + task_id, token=token), what='first view').get('session_id', '')
        http_ok(*client.request(
            'POST', '/api/tasks/%s/approvals/%s' % (task_id, approval['id']),
            {'allowed': True}, token), what='approve first write')

        _, second_approval = _wait_approval(client, token, task_id,
                                            exclude=approval['id'])
        # Mid-task: the user tries to change the deliverable requirement.
        status, _ = client.request('POST', '/api/tasks', {
            'prompt': variant['new_requirement'], 'policy': 'ask',
            'max_steps': 6, 'session_id': session_id}, token)
        checks.append(_check('mid_run_submit_status', 409, status))
        config = http_ok(*client.request('GET', '/api/config'), what='config pending')
        pending = config.get('pending_requirements') or []
        expected_pending = next((item for item in pending
                                 if item.get('prompt') == variant['new_requirement']), None)
        checks.append(_check('requirement_retained', True, bool(expected_pending)))
        checks.append(_check('pending_prompt_matches', variant['new_requirement'],
                             (expected_pending or {}).get('prompt')))

        http_ok(*client.request(
            'POST', '/api/tasks/%s/approvals/%s' % (task_id, second_approval['id']),
            {'allowed': True}, token), what='approve second write')
        first_final = wait_for(lambda: (lambda s, d: d if d.get('status') in
                                        {'completed', 'failed', 'stopped'} else None)(
            *client.request('GET', '/api/tasks/' + task_id, token=token),), timeout=30)
        events_tail = _task_event_names(first_final)[-8:]
        checks.append(_check('first_task_status', 'completed', first_final.get('status')))
        report = (root / 'report.md').read_text(encoding='utf-8')
        checks.append(_check('first_task_keeps_old_requirement', True,
                             '结论：v1' in report and not any(
                                 fragment in report for fragment in
                                 [frag for frags in variant['artifacts'].values() for frag in frags])))

        if expected_pending:
            applied = http_ok(*client.request('POST', '/api/tasks', {
                'pending_id': expected_pending['id']}, token), what='apply pending')
            without_repeat = True
        else:
            applied = http_ok(*client.request('POST', '/api/tasks', {
                'prompt': variant['new_requirement'], 'policy': 'ask',
                'max_steps': 6, 'session_id': session_id}, token), what='resubmit')
            without_repeat = False
        checks.append(_check('applied_without_retyping', True, without_repeat))
        checks.append(_check('second_task_prompt', variant['new_requirement'],
                             applied.get('prompt')))
        second_final = _drive_task(client, token, applied['id'])
        events_tail = _task_event_names(second_final)[-8:]
        artifact_ok = all(
            all(fragment in (root / path).read_text(encoding='utf-8') for fragment in fragments)
            for path, fragments in variant['artifacts'].items())
        checks.append(_check('latest_deliverable_matches', True, artifact_ok))
        unchanged_ok = all((root / path).read_text(encoding='utf-8') == text
                           for path, text in variant['unchanged'].items())
        checks.append(_check('unrelated_files_unchanged', True, unchanged_ok))
        checks.append(_check('second_task_status', 'completed', second_final.get('status')))
        final_config = http_ok(*client.request('GET', '/api/config'), what='config final')
        checks.append(_check('pending_cleared', [],
                             final_config.get('pending_requirements') or []))
    except Exception as exc:  # noqa: BLE001
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if workbench is not None:
            for running in list(getattr(workbench, 'tasks', {})):
                try:
                    workbench.cancel(running)
                except Exception:  # noqa: BLE001
                    pass
        if server is not None:
            shutdown(server, thread)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': counters.get('write_attempts', 0),
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def run_stale_continue_case(root, variant):
    started = time.monotonic()
    checks, error, task_id, session_id, events_tail = [], '', '', '', []
    counters, clients = {}, []
    workbench = None
    server = None
    thread = None
    observations = {}
    mode = variant.get('mode', 'changed')
    try:
        if variant.get('large_readme'):
            (root / 'README.md').write_text(
                '# Large workspace context\n\n' + ('背景说明。' * 1200) + '\n', encoding='utf-8')
            for index in range(12):
                (root / ('doc_%02d.md' % index)).write_text('参考文档 %d\n' % index,
                                                            encoding='utf-8')
        workbench = make_scripted_workbench(
            root, scripts=[variant['script1'], variant['script2']],
            counters=counters, clients=clients)
        server, thread, port = start_server(workbench)
        client = Client(port)
        config = http_ok(*client.request('GET', '/api/config'), what='config')
        token = config['csrf']
        first = http_ok(*client.request('POST', '/api/tasks', {
            'prompt': variant['prompt'], 'policy': 'auto', 'max_steps': 4}, token),
            what='submit first')
        task_id = first['id']
        first_final = _drive_task(client, token, task_id)
        session_id = first_final.get('session_id', '')
        checks.append(_check('first_task_status', 'completed', first_final.get('status')))
        original = (root / 'notes.md').read_text(encoding='utf-8')
        checks.append(_check('first_task_deliverable', True, '状态：草稿' in original))

        if mode == 'changed':
            (root / 'notes.md').write_text(original + variant['user_edit'], encoding='utf-8')
        elif mode == 'unverified':
            (root / 'notes.md').unlink()

        resumed = http_ok(*client.request('POST', '/api/tasks/%s/resume' % task_id, {},
                                          token), what='resume')
        checks.append(_check('resume_prompt_mentions_current_file', True,
                             '继续之前的任务' in resumed.get('prompt', '')
                             and '当前文件' in resumed.get('prompt', '')))
        second_final = _drive_task(client, token, resumed['id'])
        events_tail = _task_event_names(second_final)[-10:]

        first_prompt = clients[-1].prompts[0] if clients and clients[-1].prompts else ''
        marker = 'Resume file evidence (host check):'
        if marker in first_prompt:
            tail = first_prompt[first_prompt.find(marker):]
            end = tail.find('\n\n')
            evidence_block = tail[:end] if end != -1 else tail
        else:
            evidence_block = ''
        observations = {'context_chars': len(first_prompt),
                        'evidence_chars': len(evidence_block)}
        if mode == 'changed':
            checks.append(_check('evidence_has_relative_path', True,
                                 'notes.md' in evidence_block))
            checks.append(_check('evidence_reports_change', True,
                                 'changed since the last checkpoint' in evidence_block))
            checks.append(_check('evidence_asks_to_reread', True,
                                 're-read the current file' in evidence_block))
        elif mode == 'unchanged':
            checks.append(_check('no_false_change_claim', True,
                                 marker not in first_prompt
                                 and 'changed since the last checkpoint' not in first_prompt))
        elif mode == 'unverified':
            checks.append(_check('evidence_reports_uncertainty', True,
                                 'could not be verified' in evidence_block))
            checks.append(_check('evidence_has_relative_path', True,
                                 'notes.md' in evidence_block))
            checks.append(_check('evidence_asks_to_reread', True,
                                 're-read the current file' in evidence_block))
            checks.append(_check('no_false_change_claim', True,
                                 'changed since the last checkpoint' not in evidence_block))

        order = _tool_order(second_final)
        read_index = next((i for i, (name, _) in enumerate(order) if name == 'read_file'), None)
        write_index = next((i for i, (name, _) in enumerate(order)
                            if name in {'patch_file', 'write_file'}), None)
        checks.append(_check('read_before_write', True,
                             read_index is not None and write_index is not None
                             and read_index < write_index))
        final_text = (root / 'notes.md').read_text(encoding='utf-8')
        if mode == 'changed':
            checks.append(_check('user_edit_preserved', 1,
                                 final_text.count(variant['user_edit'].strip())))
        checks.append(_check('deliverable_uses_current_content', True,
                             all(fragment in final_text for fragment in variant['required'])))
        checks.append(_check('second_task_status', 'completed', second_final.get('status')))
        old_view = http_ok(*client.request('GET', '/api/tasks/' + task_id, token=token),
                          what='old task')
        checks.append(_check('history_completed_evidence', resumed['id'],
                             old_view.get('resumed_by')))
    except Exception as exc:  # noqa: BLE001
        error = '%s: %s' % (type(exc).__name__, exc)
    finally:
        if workbench is not None:
            for running in list(getattr(workbench, 'tasks', {})):
                try:
                    workbench.cancel(running)
                except Exception:  # noqa: BLE001
                    pass
        if server is not None:
            shutdown(server, thread)
    return {
        'task_id': task_id, 'session_id': session_id, 'checks': checks,
        'events_tail': events_tail, 'error': error,
        'duration_ms': round((time.monotonic() - started) * 1000),
        'write_attempts': counters.get('write_attempts', 0),
        'observations': observations,
        'passed': not error and bool(checks) and all(item['passed'] for item in checks),
    }


def _port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.2):
            return True
    except OSError:
        return False


def _persisted_waiting(root, task_id):
    def check():
        try:
            data = json.loads((root / '.pico/web/tasks' / (task_id + '.json')).read_text(
                encoding='utf-8'))
        except (OSError, ValueError):
            return None
        return data if data.get('status') == 'waiting_approval' and data.get('approval') else None
    return check


def _remove_tree(path):
    import shutil
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.2)


def write_results(out, records, started_at):
    out.mkdir(parents=True, exist_ok=True)
    runs = out / 'runs.jsonl'
    with runs.open('w', encoding='utf-8', newline='\n') as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    summary = {
        'batch': started_at,
        'suite_version': SUITE_VERSION,
        'goal_tree_version': _git_version(),
        'worktree': _worktree_state(),
        'model': 'scripted-fixture (offline replay)',
        'scenarios': len(records),
        'passed': sum(1 for record in records if record['passed']),
        'failed': sum(1 for record in records if not record['passed']),
        'results': [{key: record[key] for key in
                     ('scenario', 'fault', 'passed', 'duration_ms', 'error')} for record in records],
    }
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n',
                                      encoding='utf-8', newline='\n')
    return summary


def _worktree_state():
    try:
        output = subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'],
                                         text=True)
        lines = [line for line in output.splitlines() if line.strip()]
        return {'dirty': bool(lines), 'changed_files': len(lines)}
    except Exception:  # noqa: BLE001
        return {'dirty': None, 'changed_files': None}


def _git_version():
    try:
        return subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', '--short', 'HEAD'],
                                       text=True).strip()
    except Exception:  # noqa: BLE001
        return 'unknown'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--only', default='all')
    parser.add_argument('--out', default=None)
    parser.add_argument('--keep', action='store_true', help='keep the scenario workspaces')
    args = parser.parse_args(argv)
    started_at = datetime.now().strftime('%Y%m%d-%H%M%S')
    out = Path(args.out) if args.out else HERE / 'results' / started_at
    wanted = {name.strip() for name in args.only.split(',') if name.strip()}
    names = [name for name in SCENARIOS if 'all' in wanted or name in wanted]
    records = []
    for name in names:
        workspace = out / 'workspaces' / name
        if workspace.exists():
            _remove_tree(workspace)
        workspace.mkdir(parents=True)
        (workspace / 'app.py').write_text('v1', encoding='utf-8')
        if name == 'crash_after_write_before_result':
            result = run_crash_case(workspace, out)
        elif name == 'crash_after_result_persisted':
            result = run_result_case(workspace)
        elif name == 'concurrent_host_approval':
            result = run_concurrent_host_case(workspace)
        elif name == 'restart_with_pending_approval':
            result = run_restart_case(workspace)
        elif name == 'approval_wait_expired':
            result = run_timeout_case(workspace)
        elif name.startswith('requirement_change_'):
            result = run_requirement_case(
                workspace, REQUIREMENT_DEV if name.endswith('_dev') else REQUIREMENT_HOLDOUT)
        elif name.startswith('stale_continue_'):
            result = run_stale_continue_case(workspace, STALE_VARIANTS[name])
        else:
            result = run_approval_case(workspace, name.endswith('_approve'))
        record = {'scenario': name, 'fault': SCENARIOS[name]['fault'], **result}
        records.append(record)
        print(json.dumps({'scenario': name, 'passed': record['passed'],
                          'duration_ms': record['duration_ms'], 'error': record['error']},
                         ensure_ascii=False), flush=True)
        for check in record['checks']:
            print('  %-34s expected=%-22r observed=%-22r %s' % (
                check['name'], check['expected'], check['observed'],
                'PASS' if check['passed'] else 'FAIL'), flush=True)
        if not args.keep:
            _remove_tree(workspace)
    summary = write_results(out, records, started_at)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
