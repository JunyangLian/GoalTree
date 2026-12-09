#!/usr/bin/env python
"""Real-browser acceptance for partial delivery and explicit resume.

The script starts the real Workbench HTTP server on an isolated deterministic
workspace, drives Microsoft Edge through Playwright, approves the first write,
rejects the second, reads the partial result, clicks "继续任务", approves the
remaining writes, and compares the page, disk and operation journal.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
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
from pico.web import Workbench, make_server
from playwright.sync_api import sync_playwright

ARCHIVES = ('archive/memos/d2.txt', 'archive/receipts/d1.txt', 'archive/reports/d3.txt')
MANIFEST = 'manifest.json'


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def build_workspace():
    workspace = ROOT / 'browser_workspace'
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': ('batch\tsource\ttitle\tlabel\n'
                      'BROWSER-1\tmaterials/d1.txt\t签收\t签收\n'
                      'BROWSER-1\tmaterials/d2.txt\t备忘\t备忘\n'
                      'BROWSER-1\tmaterials/d3.txt\t巡检\t报告\n'),
        'materials/d1.txt': '签收确认\n收到以下附件：合同。\n',
        'materials/d2.txt': '备忘\n跟进：周五复盘。\n',
        'materials/d3.txt': '巡检说明\n本次检查结果：两处偏差。\n',
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    frozen = WorkflowStore(workspace).freeze(
        load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json'),
        source={'verification': 'browser'})
    originals = {name: (workspace / name).read_bytes() for name in files}
    return workspace, frozen, originals


def journal(app, run_id):
    rows = app.operations.for_run(run_id) if run_id else []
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


def latest_task(app):
    return max(app.tasks.values(), key=lambda task: task.started)


def wait_terminal(app, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = latest_task(app).view()
        if view.get('status') in {'completed', 'failed', 'stopped'} and not view.get('approval'):
            return view
        time.sleep(0.1)
    raise RuntimeError('task did not reach a terminal state')


def approval_path(page):
    raw = page.text_content('#approval-args') or ''
    try:
        return json.loads(raw).get('path', '')
    except ValueError:
        return ''


def _drive(page, app, workspace, originals, result):
    page.goto(result['url'] + '/')
    page.wait_for_selector('#repeat-detail select', timeout=30000)
    option_value = page.eval_on_selector(
        '#repeat-detail select', 'el=>el.options[0] && el.options[0].value')
    page.eval_on_selector(
        '#repeat-detail select',
        '(el,value)=>{el.value=value;el.dispatchEvent(new Event("change",{bubbles:true}))}',
        option_value)
    page.click('button:has-text("运行当前批次")')

    first_paths = []
    page.wait_for_selector('#approval:not(.hidden)', timeout=30000)
    first_paths.append(approval_path(page))
    page.click('#approve')
    page.wait_for_selector('#approval', state='hidden', timeout=30000)
    page.wait_for_selector('#approval:not(.hidden)', timeout=30000)
    first_paths.append(approval_path(page))
    page.click('#deny')
    page.wait_for_selector('#approval', state='hidden', timeout=30000)

    page.wait_for_selector('#workflow-continue:not(.hidden)', timeout=60000)
    partial_view = wait_terminal(app)
    first_task = latest_task(app)
    partial_rows, partial_writes = journal(app, partial_view.get('run_id') or '')
    partial_text = page.inner_text('body')
    page.screenshot(path=str(ROOT / 'browser_partial.png'), full_page=True)

    result['partial'] = {
        'task_id': partial_view.get('id'), 'status': partial_view.get('status'),
        'answer': partial_view.get('answer'),
        'summary': partial_view.get('workflow_summary'),
        'approval_paths': first_paths,
        'page_has_one': '已落盘 1 份' in partial_text,
        'page_has_manifest_missing': '清单未提交' in partial_text,
        'continue_visible': page.is_visible('#workflow-continue'),
        'disk': {path: (workspace / path).exists() for path in ARCHIVES},
        'manifest_exists': (workspace / MANIFEST).exists(),
        'writes_journal': partial_writes,
    }

    page.click('#workflow-continue-button')
    previous_id = partial_view['id']
    wait_deadline = time.monotonic() + 30
    while time.monotonic() < wait_deadline and latest_task(app).id == previous_id:
        time.sleep(0.1)
    deadline = time.monotonic() + 180
    approvals = []
    while time.monotonic() < deadline:
        try:
            page.wait_for_selector('#approval:not(.hidden)', timeout=1500)
        except Exception:
            page.wait_for_timeout(200)
        else:
            approvals.append(approval_path(page))
            page.click('#approve')
            page.wait_for_selector('#approval', state='hidden', timeout=30000)
            continue
        view = latest_task(app).view()
        if view.get('status') in {'completed', 'failed', 'stopped'}:
            break
    completed_view = wait_terminal(app)
    second_task = latest_task(app)
    second_rows, second_writes = journal(app, completed_view.get('run_id') or '')
    completed_text = page.inner_text('body')
    page.screenshot(path=str(ROOT / 'browser_completed.png'), full_page=True)
    manifest = load(workspace / MANIFEST) if (workspace / MANIFEST).exists() else {}
    result['completed'] = {
        'task_id': completed_view.get('id'), 'status': completed_view.get('status'),
        'answer': completed_view.get('answer'),
        'summary': completed_view.get('workflow_summary'),
        'approvals': approvals,
        'page_has_three': '已落盘 3 份' in completed_text,
        'page_has_manifest_submitted': '清单已提交' in completed_text,
        'disk': {path: (workspace / path).exists() for path in ARCHIVES},
        'manifest_exists': (workspace / MANIFEST).exists(),
        'manifest_entries': len(manifest.get('entries') or []),
        'writes_journal': second_writes,
    }
    result['first_run_id'] = partial_view.get('run_id')
    result['second_run_id'] = completed_view.get('run_id')
    result['first_task_id'] = first_task.id
    result['second_task_id'] = second_task.id
    result['operations_first'] = partial_rows
    result['operations_second'] = second_rows

    checks = {
        'partial_failed': result['partial']['status'] == 'failed',
        'partial_one_landed': result['partial']['summary'].get('archived') == 1,
        'partial_rejected_and_not_attempted': (
            (result['partial']['summary'].get('delivery') or {}).get('rejected') == 1
            and (result['partial']['summary'].get('delivery') or {}).get('not_attempted') == 1),
        'partial_manifest_not_submitted': not (
            result['partial']['summary'].get('manifest') or {}).get('submitted', True),
        'partial_page_matches': result['partial']['page_has_one']
        and result['partial']['page_has_manifest_missing'],
        'partial_disk_one': sum(result['partial']['disk'].values()) == 1
        and not result['partial']['manifest_exists'],
        'continue_visible': result['partial']['continue_visible'],
        'completed_status': result['completed']['status'] == 'completed',
        'completed_three_landed': result['completed']['summary'].get('archived') == 3,
        'completed_manifest_submitted': (
            result['completed']['summary'].get('manifest') or {}).get('submitted') is True,
        'completed_page_matches': result['completed']['page_has_three']
        and result['completed']['page_has_manifest_submitted'],
        'completed_disk': all(result['completed']['disk'].values())
        and result['completed']['manifest_entries'] == 3,
        'existing_archive_not_rewritten': (
            result['completed']['writes_journal'].get(ARCHIVES[0], {}).get('attempts', 0) == 0),
        'missing_files_written_once': all(
            result['completed']['writes_journal'].get(path, {}).get('completed') == 1
            for path in ARCHIVES[1:] + (MANIFEST,)),
        'originals_preserved': all((workspace / name).read_bytes() == data
                                   for name, data in originals.items()),
        'operations_visible': bool(result['operations_first'])
        and bool(result['operations_second']),
    }
    result['checks'] = checks
    result['passed'] = all(checks.values())


def main():
    workspace, frozen, originals = build_workspace()
    factory = lambda: OpenAICompatibleModelClient(
        model='unused', base_url='https://ark.cn-beijing.volces.com/api/v3',
        api_key='unused', temperature=0.2, timeout=10, api_format='chat_completions')
    app = Workbench(workspace, model_factory=factory, model_timeout=30,
                    max_new_tokens=2048, harness_profile='workbench', load_env=False,
                    approval_timeout=60)
    server = make_server(app, 0)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    result = {'url': 'http://127.0.0.1:%d' % port, 'workflow': frozen}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel='msedge')
            page = browser.new_page(viewport={'width': 1440, 'height': 1100})
            try:
                _drive(page, app, workspace, originals, result)
            except Exception as exc:
                page.screenshot(path=str(ROOT / 'browser_failure.png'), full_page=True)
                (ROOT / 'browser_failure.json').write_text(json.dumps({
                    'error': type(exc).__name__ + ': ' + str(exc),
                    'page': page.inner_text('body'),
                    'tasks': [task.view() for task in app.tasks.values()],
                }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                raise
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    (ROOT / 'browser_acceptance.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result.get('checks', {}), ensure_ascii=False, indent=2))
    print('passed', result.get('passed'))
    return 0 if result.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
