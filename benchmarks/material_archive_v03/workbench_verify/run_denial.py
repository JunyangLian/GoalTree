#!/usr/bin/env python
"""Verify the Workbench denial path: no manifest, visible partial delivery.

All materials are deterministic, so this run makes no model calls.  With
``policy='never'`` every risky write is rejected by the existing approval gate.
The task must fail, keep originals, leave no manifest, and expose the actual
committed/failed writes in ``workflow_summary``.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODE = ROOT.parents[2]
BENCH = Path(__import__('os').environ.get(
    'GOALTREE_BENCHMARK', r'd:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark'))
import sys
sys.path.insert(0, str(CODE))
from pico.providers.clients import OpenAICompatibleModelClient
from pico.repeatable import WorkflowStore
from pico.web import Workbench


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main():
    workspace = ROOT / 'workspace_denial'
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': ('batch\tsource\ttitle\tlabel\n'
                      'DENY-1\tmaterials/d1.txt\t签收\t签收\n'
                      'DENY-1\tmaterials/d2.txt\t备忘\t备忘\n'
                      'DENY-1\tmaterials/d3.txt\t巡检\t报告\n'),
        'materials/d1.txt': '签收确认\n收到以下附件：合同。\n',
        'materials/d2.txt': '备忘\n跟进：周五复盘。\n',
        'materials/d3.txt': '巡检说明\n本次检查结果：两处偏差。\n',
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    before = {name: (workspace / name).read_bytes() for name in files}
    frozen = WorkflowStore(workspace).freeze(
        load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json'),
        source={'verification': 'workbench-denial'})
    factory = lambda: OpenAICompatibleModelClient(
        model='unused', base_url='https://ark.cn-beijing.volces.com/api/v3',
        api_key='unused', temperature=0.2, timeout=10, api_format='chat_completions')
    wb = Workbench(workspace, model_factory=factory, model_timeout=30,
                   max_new_tokens=2048, harness_profile='workbench', load_env=False,
                   approval_timeout=30)
    task = wb.submit({
        'prompt': '按冻结流程整理当前材料归档批次', 'policy': 'never',
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']},
        'second_review': False,
    })
    task_id = task['id']
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        view = wb.task(task_id).view()
        if view.get('status') in {'completed', 'failed', 'stopped'}:
            break
        time.sleep(0.3)
    view = wb.task(task_id).view()
    summary = view.get('workflow_summary') or {}
    operations = wb.operations.for_run(view.get('run_id') or '') if view.get('run_id') else []
    checks = {
        'task_failed': view.get('status') == 'failed',
        'manifest_absent': not (workspace / 'manifest.json').exists(),
        'no_archive_written': not (workspace / 'archive').exists(),
        'originals_preserved': all((workspace / name).read_bytes() == before[name]
                                   for name in files),
        'failures_visible': bool(summary.get('failures')),
        'nothing_committed': summary.get('committed') == [],
        'answer_states_incomplete': '写入未完成' in (view.get('answer') or '')
        or '未完成' in (view.get('answer') or ''),
        'operations_rejected': sum(item.get('status') in {'rejected', 'failed'}
                                   for item in operations) >= 1,
    }
    evidence = {'task_id': task_id, 'status': view.get('status'),
                'answer': view.get('answer'), 'workflow_summary': summary,
                'operations': operations, 'checks': checks,
                'passed': all(checks.values())}
    (ROOT / 'denial.json').write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0 if evidence['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
