#!/usr/bin/env python
"""Run one frozen material-archive flow through the normal Workbench entry.

This uses ``Workbench.submit`` (the same backend as POST /api/tasks), the
existing approval gate and operation journal, and keeps the verification
workspace, task view and operation rows as evidence.
"""
from __future__ import annotations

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
from pico.web import Workbench


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main():
    workspace = ROOT / 'workspace'
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': ('batch\tsource\ttitle\tlabel\n'
                      'VERIFY-1\tmaterials/v1_minutes.txt\t预算会议\t会议记录\n'
                      'VERIFY-1\tmaterials/v1_semantic.txt\t预算记录\t记录\n'
                      'VERIFY-1\tmaterials/v1_ack.txt\t签收信息\t其他\n'),
        'materials/v1_minutes.txt': '与会人员讨论了预算，会议决定：下月启动试点。\n',
        'materials/v1_semantic.txt': '与会者就预算各抒己见，最终敲定下周提交。\n',
        'materials/v1_ack.txt': '见附件。\n',
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    before = {name: (workspace / name).read_bytes() for name in files}

    frozen_workflow = load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json')
    frozen = WorkflowStore(workspace).freeze(
        frozen_workflow, source={'verification': 'workbench', 'frozen_from': 'material_archive_v03'})
    model = os.environ.get('GOALTREE_TEACHER_MODEL', 'deepseek-v4-1-flash-261017')
    base = os.environ.get('GOALTREE_TEACHER_BASE_URL', 'https://ark.cn-beijing.volces.com/api/v3')
    key = os.environ['GOALTREE_TEACHER_KEY']
    factory = lambda: OpenAICompatibleModelClient(
        model=model, base_url=base, api_key=key, temperature=0.2, timeout=120,
        api_format='chat_completions')
    wb = Workbench(workspace, model_factory=factory, model_timeout=120,
                   max_new_tokens=16384, harness_profile='workbench', load_env=False,
                   approval_timeout=120)
    config = wb.config()
    catalog = [item for item in config.get('workflows', [])
               if item['name'] == frozen['name'] and item['version'] == frozen['version']]
    if not catalog:
        raise SystemExit('frozen workflow was not listed by the Workbench catalog')
    task = wb.submit({
        'prompt': '按冻结流程整理当前材料归档批次',
        'policy': 'ask',
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']},
        'second_review': False,
    })
    task_id = task['id']
    deadline = time.monotonic() + 300
    approvals = []
    while time.monotonic() < deadline:
        view = wb.task(task_id).view()
        approval = view.get('approval')
        if approval:
            approvals.append({'name': approval.get('name'), 'args': approval.get('args')})
            wb.approve(task_id, approval['id'], True)
        if view.get('status') in {'completed', 'failed', 'stopped'}:
            break
        time.sleep(0.4)
    view = wb.task(task_id).view()
    summary = view.get('workflow_summary') or {}
    manifest_path = workspace / 'manifest.json'
    manifest = load(manifest_path) if manifest_path.exists() else {}
    operations = wb.operations.for_run(view.get('run_id') or '') if view.get('run_id') else []
    originals = {name: (workspace / name).read_bytes() == before[name] for name in files}
    archived = {
        name: (workspace / name).exists()
        for name in ('archive/meeting_minutes/v1-minutes.txt',
                     'archive/meeting_minutes/v1-semantic.txt')}
    checks = {
        'task_status': view.get('status'),
        'manifest_written': manifest_path.exists(),
        'archived_expected': all(archived.values()),
        'held_ack': any(item.get('source') == 'materials/v1_ack.txt'
                        and item.get('status') == 'held'
                        for item in manifest.get('entries', [])),
        'originals_preserved': all(originals.values()),
        'decision_sources_include_deepseek': 'deepseek' in (summary.get('decision_sources') or {}),
        'approvals_observed': len(approvals),
        'operations_completed': sum(item.get('status') == 'completed' for item in operations),
    }
    evidence = {
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']},
        'catalog': catalog,
        'task_id': task_id,
        'task_status': view.get('status'),
        'answer': view.get('answer'),
        'workflow_summary': summary,
        'approvals': approvals,
        'manifest': manifest,
        'archived': archived,
        'originals': originals,
        'operations': operations,
        'checks': checks,
        'passed': all(value is True for key, value in checks.items()
                      if key in {'manifest_written', 'archived_expected', 'held_ack',
                                 'originals_preserved', 'decision_sources_include_deepseek'}),
    }
    (ROOT / 'verification.json').write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (ROOT / 'task-view.json').write_text(
        json.dumps(view, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (ROOT / 'operations.json').write_text(
        json.dumps(operations, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:4000])
    return 0 if evidence['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
