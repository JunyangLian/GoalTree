#!/usr/bin/env python
"""Replayable acceptance for workflow-plan drift during resume.

The first run classifies one semantic material as meeting_minutes with a
scripted model response, lands that archive, and rejects the manifest.  Resume
must reuse the persisted plan and must not call any model, even when the
scripted model is set up to answer differently on the next call.

Modes:
  --phase pre --scenarios 1,2      capture the old drift behaviour
  --phase post                     run plan reuse, restart, block, regression
  --worker-restart                 internal worker for the host-restart case
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODE = ROOT.parents[2]
BENCH = Path(os.environ.get(
    'GOALTREE_BENCHMARK', r'd:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark'))
sys.path.insert(0, str(CODE))
from pico.providers.clients import FakeModelClient
from pico.repeatable import WorkflowStore
from pico.web import RequestError, Workbench

MATERIAL = 'materials/s1.txt'
ARCHIVE_MM = 'archive/meeting_minutes/s1.txt'
ARCHIVE_MEMO = 'archive/memos/s1.txt'
MANIFEST = 'manifest.json'
BODY = '与会者就预算各抒己见，最终敲定下周提交。\n'
MEETING = json.dumps({'category': 'meeting_minutes', 'evidence': BODY.strip()},
                     ensure_ascii=False)
MEMO = json.dumps({'category': 'memos', 'evidence': BODY.strip()},
                  ensure_ascii=False)
HELD = json.dumps({'needs_review': True, 'reason': 'insufficient_evidence'})


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


class Controller:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.prompts = []

    def next(self, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        if not self.responses:
            raise RuntimeError('scripted model ran out of responses')
        return self.responses.pop(0)


class Scripted(FakeModelClient):
    def __init__(self, controller):
        super().__init__([])
        self.controller = controller
        self.model = 'fake:scripted'

    def complete(self, prompt, max_new_tokens, **kwargs):
        return self.controller.next(prompt)


def build_workspace(name, plan_dir_file=False):
    workspace = ROOT / ('drift_' + name)
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': 'batch\tsource\ttitle\tlabel\nDRIFT-1\t%s\t预算记录\t记录\n' % MATERIAL,
        MATERIAL: BODY,
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    frozen = WorkflowStore(workspace).freeze(
        load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json'),
        source={'verification': 'drift', 'scenario': name})
    if plan_dir_file:
        (workspace / '.pico/web').mkdir(parents=True, exist_ok=True)
        (workspace / '.pico/web/workflow_plans').write_text('not a directory',
                                                            encoding='utf-8')
    return workspace, frozen


def make_wb(workspace, controller):
    factory = lambda: Scripted(controller)
    return Workbench(workspace, model_factory=factory, model_timeout=30,
                     max_new_tokens=4096, harness_profile='workbench',
                     load_env=False, approval_timeout=30)


def submit(wb, frozen):
    return wb.submit({
        'prompt': '按冻结流程整理当前材料归档批次', 'policy': 'ask',
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']},
        'second_review': False,
    })


def drive(wb, task_id, decide, timeout=60):
    deadline = time.monotonic() + timeout
    approvals = []
    while time.monotonic() < deadline:
        view = wb.task(task_id).view()
        approval = view.get('approval')
        if approval:
            path = (approval.get('args') or {}).get('path', '')
            allowed = decide(path, len(approvals))
            approvals.append({'path': path, 'allowed': allowed})
            wb.approve(task_id, approval['id'], allowed)
        if view.get('status') in {'completed', 'failed', 'stopped'} and not view.get('approval'):
            return view, approvals
        time.sleep(0.05)
    raise RuntimeError('task did not reach a terminal state: ' + task_id)


def first_partial(workspace, frozen, controller):
    wb = make_wb(workspace, controller)
    task = submit(wb, frozen)
    view, approvals = drive(wb, task['id'], lambda path, index: path != MANIFEST)
    return wb, view, approvals


def writes_for(wb, view):
    run_id = view.get('run_id') or ''
    rows = wb.operations.for_run(run_id) if run_id else []
    result = {}
    for row in rows:
        if row.get('name') != 'write_file':
            continue
        try:
            path = json.loads(row.get('arguments') or '{}').get('path', '')
        except ValueError:
            path = ''
        entry = result.setdefault(path, {'attempts': 0, 'completed': 0, 'rejected': 0})
        entry['attempts'] += 1
        entry['completed'] += row.get('status') == 'completed'
        entry['rejected'] += row.get('status') == 'rejected'
    return rows, result


def manifest_entries(workspace):
    path = workspace / MANIFEST
    if not path.exists():
        return []
    return load(path).get('entries') or []


def scenario_1(pre):
    workspace, frozen = build_workspace('1')
    controller = Controller([MEETING])
    wb, first_view, first_approvals = first_partial(workspace, frozen, controller)
    first_calls = controller.calls
    controller.responses.append(MEMO)
    resumed = wb.resume(first_view['id'])
    second_view, second_approvals = drive(wb, resumed['id'], lambda path, index: True)
    second_rows, second_writes = writes_for(wb, second_view)
    summary = second_view.get('workflow_summary') or {}
    entries = manifest_entries(workspace)
    archive_mm = (workspace / ARCHIVE_MM).exists()
    archive_memo = (workspace / ARCHIVE_MEMO).exists()
    paths = [item.get('archive_path') for item in entries if item.get('status') == 'archived']
    evidence = {
        'scenario': 'reclassify_to_memo',
        'phase': 'pre' if pre else 'post',
        'workspace': str(workspace),
        'first_task': first_view.get('id'), 'first_approvals': first_approvals,
        'first_calls': first_calls,
        'resumed_task': second_view.get('id'), 'second_approvals': second_approvals,
        'total_calls': controller.calls,
        'status': second_view.get('status'), 'answer': second_view.get('answer'),
        'summary': summary,
        'plan': second_view.get('workflow_plan'),
        'disk': {'meeting_minutes': archive_mm, 'memos': archive_memo,
                 'manifest': (workspace / MANIFEST).exists()},
        'manifest_paths': paths,
        'second_writes': second_writes,
        'operations': second_rows,
    }
    if pre:
        evidence['checks'] = {
            'model_called_on_resume': controller.calls == 2,
            'both_archives_on_disk': archive_mm and archive_memo,
            'manifest_only_new_path': paths == [ARCHIVE_MEMO],
            'task_completed': second_view.get('status') == 'completed',
        }
    else:
        delivery = summary.get('delivery') or {}
        evidence['checks'] = {
            'no_model_call_on_resume': controller.calls == first_calls == 1,
            'only_original_archive': archive_mm and not archive_memo,
            'manifest_original_path': paths == [ARCHIVE_MM],
            'task_completed': second_view.get('status') == 'completed',
            'plan_id_present': bool((second_view.get('workflow_plan') or {}).get('plan_id')),
            'plan_id_stable': (second_view.get('workflow_plan') or {}).get('plan_id')
            == (first_view.get('workflow_plan') or {}).get('plan_id'),
            'existing_verified': delivery.get('existing_verified') == 1,
            'manifest_written_once': (second_writes.get(MANIFEST) or {}).get('completed') == 1,
            'no_archive_rewrite': (second_writes.get(ARCHIVE_MM) or {}).get('attempts', 0) == 0,
        }
    return evidence


def scenario_2(pre):
    workspace, frozen = build_workspace('2')
    controller = Controller([MEETING])
    wb, first_view, first_approvals = first_partial(workspace, frozen, controller)
    first_calls = controller.calls
    controller.responses.append(HELD)
    resumed = wb.resume(first_view['id'])
    second_view, second_approvals = drive(wb, resumed['id'], lambda path, index: True)
    second_rows, second_writes = writes_for(wb, second_view)
    summary = second_view.get('workflow_summary') or {}
    entries = manifest_entries(workspace)
    archive_mm = (workspace / ARCHIVE_MM).exists()
    statuses = {item.get('source'): item.get('status') for item in entries}
    evidence = {
        'scenario': 'reclassify_to_hold',
        'phase': 'pre' if pre else 'post',
        'workspace': str(workspace),
        'first_task': first_view.get('id'), 'first_approvals': first_approvals,
        'first_calls': first_calls,
        'resumed_task': second_view.get('id'), 'second_approvals': second_approvals,
        'total_calls': controller.calls,
        'status': second_view.get('status'), 'answer': second_view.get('answer'),
        'summary': summary,
        'plan': second_view.get('workflow_plan'),
        'disk': {'meeting_minutes': archive_mm,
                 'manifest': (workspace / MANIFEST).exists()},
        'manifest_statuses': statuses,
        'second_writes': second_writes,
        'operations': second_rows,
    }
    if pre:
        evidence['checks'] = {
            'model_called_on_resume': controller.calls == 2,
            'old_archive_still_on_disk': archive_mm,
            'manifest_marks_held': statuses.get(MATERIAL) == 'held',
            'task_completed': second_view.get('status') == 'completed',
        }
    else:
        delivery = summary.get('delivery') or {}
        evidence['checks'] = {
            'no_model_call_on_resume': controller.calls == first_calls == 1,
            'old_archive_still_on_disk': archive_mm,
            'manifest_keeps_archive': statuses.get(MATERIAL) == 'archived',
            'manifest_original_path': [
                item.get('archive_path') for item in entries
                if item.get('source') == MATERIAL] == [ARCHIVE_MM],
            'task_completed': second_view.get('status') == 'completed',
            'existing_verified': delivery.get('existing_verified') == 1,
            'plan_id_stable': (second_view.get('workflow_plan') or {}).get('plan_id')
            == (first_view.get('workflow_plan') or {}).get('plan_id'),
        }
    return evidence


def worker_restart():
    workspace, frozen = build_workspace('restart')
    controller = Controller([MEETING])
    wb = make_wb(workspace, controller)
    task = submit(wb, frozen)
    ready_path = ROOT / 'drift_restart_ready.json'
    if ready_path.exists():
        ready_path.unlink()
    deadline = time.monotonic() + 60
    approved_archive = False
    while time.monotonic() < deadline:
        view = wb.task(task['id']).view()
        approval = view.get('approval')
        if approval:
            path = (approval.get('args') or {}).get('path', '')
            if path.startswith('archive/') and not approved_archive:
                wb.approve(task['id'], approval['id'], True)
                approved_archive = True
            elif path == MANIFEST:
                ready_path.write_text(json.dumps({
                    'task_id': task['id'], 'approval_id': approval['id'],
                    'run_id': view.get('run_id'),
                    'plan_id': (wb.task(task['id']).workflow_plan or {}).get('plan_id'),
                    'workspace': str(workspace),
                }, ensure_ascii=False), encoding='utf-8')
                time.sleep(120)
        time.sleep(0.05)
    raise RuntimeError('worker did not reach the manifest approval')


def scenario_3():
    ready_path = ROOT / 'drift_restart_ready.json'
    if ready_path.exists():
        ready_path.unlink()
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                             '--worker-restart'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not ready_path.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise RuntimeError('restart worker exited early: %s %s' % (out, err))
        time.sleep(0.1)
    if not ready_path.exists():
        proc.kill()
        raise RuntimeError('restart worker did not become ready')
    ready = load(ready_path)
    proc.terminate()
    proc.wait(timeout=10)
    workspace = Path(ready['workspace'])
    snapshot_path = workspace / '.pico/web/tasks' / (ready['task_id'] + '.json')
    saved = load(snapshot_path) if snapshot_path.exists() else {}
    controller = Controller([MEMO])
    wb = make_wb(workspace, controller)
    recoverable_ids = list(wb.recoverable_ids)
    task = wb.task(ready['task_id'])
    before = task.view()
    old_approval_blocked = False
    try:
        wb.approve(ready['task_id'], ready['approval_id'], True)
    except Exception:
        old_approval_blocked = True
    rows_before = wb.operations.for_run(ready['run_id']) if ready.get('run_id') else []
    manifest_before = (workspace / MANIFEST).exists()
    completed_before = sum(row.get('status') == 'completed' for row in rows_before)
    resumed = wb.resume(ready['task_id'])
    second_view, second_approvals = drive(wb, resumed['id'], lambda path, index: True)
    _, second_writes = writes_for(wb, second_view)
    entries = manifest_entries(workspace)
    summary = second_view.get('workflow_summary') or {}
    evidence = {
        'scenario': 'host_restart', 'workspace': str(workspace),
        'ready': ready, 'before_resume': {
            'saved_status': saved.get('status'),
            'saved_stop_reason': saved.get('stop_reason'),
            'recoverable_ids': recoverable_ids,
            'status': before.get('status'), 'recoverable': ready['task_id'] in recoverable_ids,
            'manifest_exists': manifest_before,
            'archive_exists': (workspace / ARCHIVE_MM).exists(),
            'completed_operations': completed_before,
            'expired_approval': before.get('expired_approval'),
        },
        'old_approval_blocked': old_approval_blocked,
        'resumed_task': second_view.get('id'), 'approvals': second_approvals,
        'total_calls': controller.calls,
        'status': second_view.get('status'), 'answer': second_view.get('answer'),
        'summary': summary, 'plan': second_view.get('workflow_plan'),
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'manifest': (workspace / MANIFEST).exists()},
        'manifest_paths': [item.get('archive_path') for item in entries
                           if item.get('status') == 'archived'],
        'second_writes': second_writes,
    }
    evidence['checks'] = {
        'restart_did_not_backfill': not manifest_before,
        'restart_task_recoverable': evidence['before_resume']['recoverable'],
        'old_approval_blocked': old_approval_blocked,
        'same_plan': (second_view.get('workflow_plan') or {}).get('plan_id') == ready.get('plan_id'),
        'no_model_call': controller.calls == 0,
        'completed': second_view.get('status') == 'completed',
        'manifest_original_path': evidence['manifest_paths'] == [ARCHIVE_MM],
        'confirmed_archive_not_rewritten': (second_writes.get(ARCHIVE_MM) or {}).get('attempts', 0) == 0,
        'manifest_written_once': (second_writes.get(MANIFEST) or {}).get('completed') == 1,
    }
    return evidence


def blocked_resume(name, mutate, expected_fragment):
    workspace, frozen = build_workspace(name)
    controller = Controller([MEETING])
    wb, first_view, _ = first_partial(workspace, frozen, controller)
    mutate(workspace, first_view)
    task_count = len(wb.tasks)
    calls_before = controller.calls
    blocked = ''
    try:
        wb.resume(first_view['id'])
    except RequestError as exc:
        blocked = str(exc)
    entries = manifest_entries(workspace)
    evidence = {
        'scenario': name, 'workspace': str(workspace),
        'blocked': blocked, 'expected_fragment': expected_fragment,
        'calls_before': calls_before, 'calls_after': controller.calls,
        'task_count_before': task_count, 'task_count_after': len(wb.tasks),
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'memos': (workspace / ARCHIVE_MEMO).exists(),
                 'manifest': (workspace / MANIFEST).exists()},
        'manifest_entries': entries,
        'plan': first_view.get('workflow_plan'),
    }
    evidence['checks'] = {
        'blocked_with_reason': expected_fragment in blocked,
        'no_model_call': controller.calls == calls_before,
        'no_new_task': len(wb.tasks) == task_count,
        'no_manifest': not (workspace / MANIFEST).exists(),
        'user_file_preserved': (workspace / ARCHIVE_MM).read_text(encoding='utf-8') == '用户修改\n'
        if name == '4_file' else True,
    }
    return evidence


def scenario_4():
    def change_input(workspace, view):
        (workspace / MATERIAL).write_text('输入已变化\n', encoding='utf-8')

    def change_archive(workspace, view):
        (workspace / ARCHIVE_MM).write_text('用户修改\n', encoding='utf-8')

    def corrupt_plan(workspace, view):
        ref = view.get('workflow_plan') or {}
        path = workspace / ref['path']
        plan = load(path)
        plan['materials'][0]['category'] = 'memos'
        path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf-8')

    cases = [
        blocked_resume('4_input', change_input, '输入'),
        blocked_resume('4_file', change_archive, '不一致'),
        blocked_resume('4_plan', corrupt_plan, '完整性'),
    ]
    checks = {}
    for case in cases:
        for key, value in case['checks'].items():
            checks['%s.%s' % (case['scenario'], key)] = value
    return {'scenario': 'blocked_resume_cases', 'cases': cases, 'checks': checks}


def scenario_6():
    workspace, frozen = build_workspace('6', plan_dir_file=True)
    controller = Controller([MEETING])
    wb = make_wb(workspace, controller)
    task = submit(wb, frozen)
    view, approvals = drive(wb, task['id'], lambda path, index: True)
    evidence = {
        'scenario': 'plan_persist_failure', 'workspace': str(workspace),
        'status': view.get('status'), 'error': view.get('error'),
        'answer': view.get('answer'), 'approvals': approvals,
        'calls': controller.calls,
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'manifest': (workspace / MANIFEST).exists()},
        'plan': view.get('workflow_plan'),
    }
    evidence['checks'] = {
        'task_failed_before_writes': view.get('status') == 'failed',
        'error_mentions_plan': '计划' in (view.get('error') or ''),
        'no_archive': not evidence['disk']['meeting_minutes'],
        'no_manifest': not evidence['disk']['manifest'],
        'no_approval': not approvals,
    }
    return evidence


def scenario_5():
    result = subprocess.run(
        [sys.executable, str(ROOT / 'replay_delivery.py'),
         '--label', 'drift_regression'], capture_output=True, text=True)
    return {
        'scenario': 'existing_five_replays',
        'returncode': result.returncode,
        'stdout': result.stdout[-4000:], 'stderr': result.stderr[-2000:],
        'checks': {'five_replays_pass': result.returncode == 0},
    }


def scenario_7():
    """Two consecutive resumes must keep the same plan and never re-ask."""
    workspace, frozen = build_workspace('7')
    controller = Controller([MEETING])
    wb, first_view, _ = first_partial(workspace, frozen, controller)
    plan_path = workspace / first_view['workflow_plan']['path']
    plan_before = plan_path.read_bytes()
    first = wb.resume(first_view['id'])
    first_resume_view, first_resume_approvals = drive(
        wb, first['id'], lambda path, index: False)
    second = wb.resume(first_resume_view['id'])
    second_view, second_approvals = drive(
        wb, second['id'], lambda path, index: True)
    entries = manifest_entries(workspace)
    plan_ids = [
        (first_view.get('workflow_plan') or {}).get('plan_id'),
        (first_resume_view.get('workflow_plan') or {}).get('plan_id'),
        (second_view.get('workflow_plan') or {}).get('plan_id'),
    ]
    evidence = {
        'scenario': 'multiple_resumes', 'workspace': str(workspace),
        'plan_ids': plan_ids, 'calls': controller.calls,
        'first_resume': {'status': first_resume_view.get('status'),
                         'approvals': first_resume_approvals},
        'second_resume': {'status': second_view.get('status'),
                          'approvals': second_approvals,
                          'answer': second_view.get('answer')},
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'memos': (workspace / ARCHIVE_MEMO).exists(),
                 'manifest': (workspace / MANIFEST).exists()},
        'manifest_paths': [item.get('archive_path') for item in entries
                           if item.get('status') == 'archived'],
        'plan_unchanged': plan_path.read_bytes() == plan_before,
    }
    evidence['checks'] = {
        'no_model_call': controller.calls == 1,
        'same_plan_across_resumes': len(set(plan_ids)) == 1 and bool(plan_ids[0]),
        'first_resume_failed': first_resume_view.get('status') == 'failed',
        'second_resume_completed': second_view.get('status') == 'completed',
        'plan_file_unchanged': evidence['plan_unchanged'],
        'only_original_archive': (workspace / ARCHIVE_MM).exists()
        and not (workspace / ARCHIVE_MEMO).exists(),
        'manifest_original_path': evidence['manifest_paths'] == [ARCHIVE_MM],
    }
    return evidence


def scenario_8():
    """An unresolved operation for the plan run blocks resume without replay."""
    workspace, frozen = build_workspace('8')
    controller = Controller([MEETING])
    wb, first_view, _ = first_partial(workspace, frozen, controller)
    plan = load(workspace / first_view['workflow_plan']['path'])
    operation_id, _ = wb.operations.begin(
        'write_file', {'path': 'archive/uncertain.txt', 'content': 'x'},
        {}, '', plan['run_id'])
    with wb.operations.connect() as db:
        db.execute("UPDATE operations SET status='uncertain' WHERE id=?", (operation_id,))
    calls = controller.calls
    task_count = len(wb.tasks)
    blocked = ''
    try:
        wb.resume(first_view['id'])
    except RequestError as exc:
        blocked = str(exc)
    evidence = {
        'scenario': 'uncertain_operation', 'workspace': str(workspace),
        'blocked': blocked, 'calls_before': calls, 'calls_after': controller.calls,
        'task_count_before': task_count, 'task_count_after': len(wb.tasks),
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'uncertain': (workspace / 'archive/uncertain.txt').exists(),
                 'manifest': (workspace / MANIFEST).exists()},
    }
    evidence['checks'] = {
        'blocked_with_unresolved_reason': '未决操作' in blocked,
        'no_model_call': controller.calls == calls,
        'no_new_task': len(wb.tasks) == task_count,
        'no_replay': not evidence['disk']['uncertain'],
        'no_manifest': not evidence['disk']['manifest'],
    }
    return evidence


def scenario_9():
    """A historical workflow task without a persisted plan stays readable but
    cannot silently reclassify and backfill."""
    workspace, frozen = build_workspace('9')
    controller = Controller([MEETING])
    wb, first_view, _ = first_partial(workspace, frozen, controller)
    snapshot = workspace / '.pico/web/tasks' / (first_view['id'] + '.json')
    data = load(snapshot)
    data.pop('workflow_plan', None)
    snapshot.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n',
                        encoding='utf-8')
    wb.tasks.pop(first_view['id'], None)
    legacy = wb.task(first_view['id'])
    calls = controller.calls
    task_count = len(wb.tasks)
    blocked = ''
    try:
        wb.resume(first_view['id'])
    except RequestError as exc:
        blocked = str(exc)
    evidence = {
        'scenario': 'legacy_without_plan', 'workspace': str(workspace),
        'readable_prompt': legacy.view().get('prompt'),
        'readable_status': legacy.view().get('status'),
        'blocked': blocked, 'calls_before': calls, 'calls_after': controller.calls,
        'task_count_before': task_count, 'task_count_after': len(wb.tasks),
        'disk': {'meeting_minutes': (workspace / ARCHIVE_MM).exists(),
                 'memos': (workspace / ARCHIVE_MEMO).exists(),
                 'manifest': (workspace / MANIFEST).exists()},
    }
    evidence['checks'] = {
        'still_readable': bool(evidence['readable_prompt'])
        and evidence['readable_status'] == 'failed',
        'blocked_with_legacy_reason': '没有持久化计划' in blocked,
        'no_model_call': controller.calls == calls,
        'no_new_task': len(wb.tasks) == task_count,
        'no_new_archive': not evidence['disk']['memos'],
        'no_manifest': not evidence['disk']['manifest'],
    }
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', choices=('pre', 'post'), default='post')
    parser.add_argument('--scenarios', default='')
    parser.add_argument('--worker-restart', action='store_true')
    args = parser.parse_args(argv)
    if args.worker_restart:
        worker_restart()
        return 0
    for name in ('GOALTREE_TEACHER_MODEL', 'GOALTREE_TEACHER_BASE_URL',
                 'GOALTREE_TEACHER_KEY'):
        os.environ.pop(name, None)
    if args.phase == 'pre':
        names = ['1', '2']
    else:
        names = ['1', '2', '3', '4', '5', '6', '7', '8', '9']
    if args.scenarios:
        names = [name.strip() for name in args.scenarios.split(',') if name.strip()]
    result = {'phase': args.phase, 'scenarios': {}}
    failed = False
    for name in names:
        if name == '1':
            evidence = scenario_1(args.phase == 'pre')
        elif name == '2':
            evidence = scenario_2(args.phase == 'pre')
        elif name == '3':
            evidence = scenario_3()
        elif name == '4':
            evidence = scenario_4()
        elif name == '5':
            evidence = scenario_5()
        elif name == '6':
            evidence = scenario_6()
        elif name == '7':
            evidence = scenario_7()
        elif name == '8':
            evidence = scenario_8()
        elif name == '9':
            evidence = scenario_9()
        else:
            raise SystemExit('unknown scenario ' + name)
        result['scenarios'][name] = evidence
        checks = evidence['checks']
        ok = all(checks.values())
        failed = failed or not ok
        print(('PASS' if ok else 'FAIL'), 'scenario', name, flush=True)
        if not ok:
            print(json.dumps({key: value for key, value in checks.items()
                              if not value}, ensure_ascii=False), flush=True)
    out = ROOT / ('drift_%s.json' % args.phase)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n',
                   encoding='utf-8')
    print('written', out)
    return 0 if not failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
