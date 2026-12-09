#!/usr/bin/env python
"""Replayable Workbench acceptance for material-archive partial delivery.

Scenarios (deterministic materials, no model calls):
  1. approve everything: archives, originals, manifest, summary, journal agree;
  2. approve the first archive and reject the second: 1 landed, rejected vs
     not-attempted distinguished, manifest not submitted;
  3. approve all archives, reject manifest: landed count correct and an old
     manifest stays untouched and marked as not submitted this round;
  4. explicit resume after a partial run: only missing archives and the
     manifest are written; an identical existing archive is verified without a
     second write;
  5. resume after the user edited an already-landed archive: conflict is
     reported and the user's bytes are preserved.

Usage:
  python replay_delivery.py --label pre --scenarios 2,3
  python replay_delivery.py --label post
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODE = ROOT.parents[2]
BENCH = Path(os.environ.get(
    'GOALTREE_BENCHMARK', r'd:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark'))
import sys
sys.path.insert(0, str(CODE))
from pico.providers.clients import OpenAICompatibleModelClient
from pico.repeatable import WorkflowStore
from pico.web import RequestError, Workbench

ARCHIVES = ('archive/memos/d2.txt', 'archive/receipts/d1.txt', 'archive/reports/d3.txt')
MANIFEST = 'manifest.json'


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def build_workspace(name, old_manifest=None):
    workspace = ROOT / ('replay_' + name)
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': ('batch\tsource\ttitle\tlabel\n'
                      'REPLAY-1\tmaterials/d1.txt\t签收\t签收\n'
                      'REPLAY-1\tmaterials/d2.txt\t备忘\t备忘\n'
                      'REPLAY-1\tmaterials/d3.txt\t巡检\t报告\n'),
        'materials/d1.txt': '签收确认\n收到以下附件：合同。\n',
        'materials/d2.txt': '备忘\n跟进：周五复盘。\n',
        'materials/d3.txt': '巡检说明\n本次检查结果：两处偏差。\n',
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    if old_manifest is not None:
        (workspace / MANIFEST).write_text(old_manifest, encoding='utf-8')
    frozen = WorkflowStore(workspace).freeze(
        load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json'),
        source={'verification': 'replay', 'scenario': name})
    factory = lambda: OpenAICompatibleModelClient(
        model='unused', base_url='https://ark.cn-beijing.volces.com/api/v3',
        api_key='unused', temperature=0.2, timeout=10, api_format='chat_completions')
    wb = Workbench(workspace, model_factory=factory, model_timeout=30,
                   max_new_tokens=2048, harness_profile='workbench', load_env=False,
                   approval_timeout=30)
    return workspace, frozen, wb, {name: (workspace / name).read_bytes() for name in files}


def run_task(wb, frozen, decide, max_wait=120):
    task = wb.submit({
        'prompt': '按冻结流程整理当前材料归档批次', 'policy': 'ask',
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']},
        'second_review': False,
    })
    task_id = task['id']
    deadline = time.monotonic() + max_wait
    approvals = []
    while time.monotonic() < deadline:
        view = wb.task(task_id).view()
        approval = view.get('approval')
        if approval:
            path = (approval.get('args') or {}).get('path', '')
            allowed = decide(path, len(approvals))
            approvals.append({'path': path, 'allowed': allowed,
                              'name': approval.get('name')})
            wb.approve(task_id, approval['id'], allowed)
        if view.get('status') in {'completed', 'failed', 'stopped'}:
            break
        time.sleep(0.15)
    return task_id, wb.task(task_id).view(), approvals


def resume_task(wb, task_id, decide, max_wait=120):
    result = wb.resume(task_id)
    new_id = result['id']
    deadline = time.monotonic() + max_wait
    approvals = []
    while time.monotonic() < deadline:
        view = wb.task(new_id).view()
        approval = view.get('approval')
        if approval:
            path = (approval.get('args') or {}).get('path', '')
            allowed = decide(path, len(approvals))
            approvals.append({'path': path, 'allowed': allowed,
                              'name': approval.get('name')})
            wb.approve(new_id, approval['id'], allowed)
        if view.get('status') in {'completed', 'failed', 'stopped'}:
            break
        time.sleep(0.15)
    return new_id, wb.task(new_id).view(), approvals


def journal(wb, view):
    run_id = view.get('run_id') or ''
    rows = wb.operations.for_run(run_id) if run_id else []
    writes = {}
    for row in rows:
        if row.get('name') != 'write_file':
            continue
        try:
            path = json.loads(row.get('arguments') or '{}').get('path', '')
        except ValueError:
            path = ''
        entry = writes.setdefault(path, {'attempts': 0, 'completed': 0, 'rejected': 0})
        entry['attempts'] += 1
        if row.get('status') == 'completed':
            entry['completed'] += 1
        elif row.get('status') == 'rejected':
            entry['rejected'] += 1
    return rows, writes


def disk(workspace):
    return {
        'archives': {path: (workspace / path).exists() for path in ARCHIVES},
        'manifest_exists': (workspace / MANIFEST).exists(),
        'manifest': (workspace / MANIFEST).read_text(encoding='utf-8')
        if (workspace / MANIFEST).exists() else None,
    }


def base(view, workspace, wb):
    rows, writes = journal(wb, view)
    summary = view.get('workflow_summary') or {}
    return {
        'task_id': view.get('id'), 'status': view.get('status'),
        'answer': view.get('answer'), 'summary': summary,
        'writes_journal': writes, 'operations': rows,
        'disk': disk(workspace),
    }


def scenario1():
    workspace, frozen, wb, originals = build_workspace('1')
    task_id, view, approvals = run_task(wb, frozen, lambda path, i: True)
    evidence = base(view, workspace, wb)
    summary = evidence['summary']
    evidence['scenario'] = 'all_approved'
    evidence['approvals'] = approvals
    evidence['checks'] = {
        'task_completed': view.get('status') == 'completed',
        'all_archives_on_disk': all(evidence['disk']['archives'].values()),
        'manifest_on_disk': evidence['disk']['manifest_exists'],
        'summary_archived_matches_disk': summary.get('archived') == 3,
        'manifest_submitted': (summary.get('manifest') or {}).get('submitted') is True,
        'originals_preserved': all((workspace / name).read_bytes() == data
                                   for name, data in originals.items()),
        'journal_completed_writes': all(
            evidence['writes_journal'].get(path, {}).get('completed') == 1
            for path in ARCHIVES + (MANIFEST,)),
    }
    return evidence


def scenario2():
    workspace, frozen, wb, originals = build_workspace('2')
    task_id, view, approvals = run_task(
        wb, frozen, lambda path, i: i == 0)
    evidence = base(view, workspace, wb)
    summary = evidence['summary']
    paths = [item.get('path') for item in (summary.get('writes') or [])]
    states = {item.get('path'): item.get('status') for item in (summary.get('writes') or [])}
    evidence['scenario'] = 'partial_approve_reject'
    evidence['approvals'] = approvals
    evidence['checks'] = {
        'task_failed': view.get('status') == 'failed',
        'one_archive_on_disk': evidence['disk']['archives'][ARCHIVES[0]]
        and not any(evidence['disk']['archives'][path] for path in ARCHIVES[1:]),
        'summary_archived_is_one': summary.get('archived') == 1,
        'second_rejected': states.get(ARCHIVES[1]) == 'rejected',
        'third_not_attempted': states.get(ARCHIVES[2]) == 'not_attempted',
        'manifest_not_submitted': (summary.get('manifest') or {}).get('submitted') is False,
        'answer_says_one_landed': '已落盘 1 份' in (view.get('answer') or ''),
        'originals_preserved': all((workspace / name).read_bytes() == data
                                   for name, data in originals.items()),
        'writes_listed': len(paths) == len(ARCHIVES) + 1,
    }
    return evidence


def scenario3():
    old = '{"old": true}\n'
    workspace, frozen, wb, originals = build_workspace('3', old_manifest=old)
    task_id, view, approvals = run_task(
        wb, frozen, lambda path, i: path != MANIFEST)
    evidence = base(view, workspace, wb)
    summary = evidence['summary']
    evidence['scenario'] = 'manifest_only_rejected'
    evidence['approvals'] = approvals
    evidence['checks'] = {
        'task_failed': view.get('status') == 'failed',
        'all_archives_on_disk': all(evidence['disk']['archives'].values()),
        'summary_archived_is_three': summary.get('archived') == 3,
        'manifest_rejected': (summary.get('manifest') or {}).get('status') == 'rejected',
        'manifest_not_submitted': (summary.get('manifest') or {}).get('submitted') is False,
        'old_manifest_preserved': evidence['disk']['manifest'] == old,
        'answer_says_three_landed': '已落盘 3 份' in (view.get('answer') or ''),
        'answer_says_manifest_missing': '清单未提交' in (view.get('answer') or ''),
        'originals_preserved': all((workspace / name).read_bytes() == data
                                   for name, data in originals.items()),
    }
    return evidence


def scenario4():
    workspace, frozen, wb, originals = build_workspace('4')
    first_id, first_view, first_approvals = run_task(
        wb, frozen, lambda path, i: i == 0)
    second_id, second_view, second_approvals = resume_task(
        wb, first_id, lambda path, i: True)
    first = base(first_view, workspace, wb)
    second = base(second_view, workspace, wb)
    evidence = {
        'scenario': 'resume_completes', 'first': first, 'second': second,
        'first_approvals': first_approvals, 'second_approvals': second_approvals,
    }
    summary = second['summary']
    evidence['checks'] = {
        'first_failed_partial': first_view.get('status') == 'failed',
        'second_completed': second_view.get('status') == 'completed',
        'all_archives_on_disk': all(second['disk']['archives'].values()),
        'manifest_on_disk': second['disk']['manifest_exists'],
        'summary_archived_is_three': summary.get('archived') == 3,
        'manifest_submitted': (summary.get('manifest') or {}).get('submitted') is True,
        'existing_archive_verified': any(
            item.get('path') == ARCHIVES[0] and item.get('status') == 'existing_verified'
            for item in (summary.get('writes') or [])),
        'existing_archive_not_rewritten': second['writes_journal'].get(
            ARCHIVES[0], {}).get('attempts', 0) == 0,
        'missing_archives_written_once': all(
            second['writes_journal'].get(path, {}).get('completed') == 1
            for path in ARCHIVES[1:]),
        'manifest_written_once': second['writes_journal'].get(
            MANIFEST, {}).get('completed') == 1,
        'originals_preserved': all((workspace / name).read_bytes() == data
                                   for name, data in originals.items()),
    }
    return evidence


def scenario5():
    workspace, frozen, wb, originals = build_workspace('5')
    first_id, first_view, first_approvals = run_task(
        wb, frozen, lambda path, i: i == 0)
    edited = '用户修改后的内容\n'
    (workspace / ARCHIVES[0]).write_text(edited, encoding='utf-8')
    task_count = len(wb.tasks)
    blocked = ''
    try:
        wb.resume(first_id)
    except RequestError as exc:
        blocked = str(exc)
    first = base(first_view, workspace, wb)
    evidence = {
        'scenario': 'resume_conflict', 'first': first,
        'first_approvals': first_approvals, 'blocked': blocked,
    }
    evidence['checks'] = {
        'first_failed_partial': first_view.get('status') == 'failed',
        'resume_blocked_with_conflict': '不一致' in blocked or '冲突' in blocked,
        'user_edit_preserved': (workspace / ARCHIVES[0]).read_text(encoding='utf-8') == edited,
        'manifest_not_written': not first['disk']['manifest_exists'],
        'no_new_task': len(wb.tasks) == task_count,
        'no_second_write_for_conflict': first['writes_journal'].get(
            ARCHIVES[0], {}).get('completed') == 1,
    }
    return evidence


SCENARIOS = {'1': scenario1, '2': scenario2, '3': scenario3,
             '4': scenario4, '5': scenario5}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--label', default='post')
    parser.add_argument('--scenarios', default='1,2,3,4,5')
    parser.add_argument('--out', type=Path, default=None)
    args = parser.parse_args(argv)
    names = [name.strip() for name in args.scenarios.split(',') if name.strip()]
    result = {}
    failed = False
    for name in names:
        evidence = SCENARIOS[name]()
        result['scenario_' + name] = evidence
        ok = all(evidence['checks'].values())
        failed = failed or not ok
        print(('PASS' if ok else 'FAIL'), 'scenario', name, flush=True)
        if not ok:
            print(json.dumps({key: value for key, value in evidence['checks'].items()
                              if not value}, ensure_ascii=False), flush=True)
    out = args.out or (ROOT / ('replay_%s.json' % args.label))
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('written', out)
    return 0 if not failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
