#!/usr/bin/env python
"""Real-browser acceptance for resuming the persisted first-run plan.

The first run uses a scripted meeting_minutes response, approves the archive and
rejects the manifest.  The scripted model is then set to answer memos if called
again.  A successful resume must load the plan, never call the model, and finish
with the original archive path and manifest.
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
sys_path = str(CODE)
import sys
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)
from pico.providers.clients import FakeModelClient
from pico.repeatable import WorkflowStore
from pico.web import Workbench, make_server
from playwright.sync_api import sync_playwright

MATERIAL = 'materials/s1.txt'
ARCHIVE = 'archive/meeting_minutes/s1.txt'
MEMO_ARCHIVE = 'archive/memos/s1.txt'
MANIFEST = 'manifest.json'
BODY = '与会者就预算各抒己见，最终敲定下周提交。\n'
MEETING = json.dumps({'category': 'meeting_minutes', 'evidence': BODY.strip()},
                     ensure_ascii=False)
MEMO = json.dumps({'category': 'memos', 'evidence': BODY.strip()},
                  ensure_ascii=False)


class Controller:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def next(self, prompt):
        self.calls += 1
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


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def build_workspace():
    workspace = ROOT / 'browser_plan_workspace'
    if workspace.exists():
        shutil.rmtree(workspace)
    (workspace / 'materials').mkdir(parents=True)
    family = load(BENCH / 'repeat_data/material_archive/cases.json')
    manual = next(case for case in family['cases']
                  if case['id'] == family['demonstration'])['files']['manual.txt']
    files = {
        'manual.txt': manual,
        'index.tsv': 'batch\tsource\ttitle\tlabel\nBROWSER-PLAN\t%s\t预算记录\t记录\n' % MATERIAL,
        MATERIAL: BODY,
    }
    for name, text in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
    frozen = WorkflowStore(workspace).freeze(
        load(CODE / 'benchmarks/material_archive_v03/frozen-workflow.json'),
        source={'verification': 'browser-plan'})
    return workspace, frozen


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


def main():
    workspace, frozen = build_workspace()
    controller = Controller([MEETING])
    factory = lambda: Scripted(controller)
    app = Workbench(workspace, model_factory=factory, model_timeout=30,
                    max_new_tokens=4096, harness_profile='workbench',
                    load_env=False, approval_timeout=60)
    server = make_server(app, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    result = {'url': 'http://127.0.0.1:%d' % server.server_port,
              'workflow': frozen}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel='msedge')
            page = browser.new_page(viewport={'width': 1440, 'height': 1100})
            try:
                page.goto(result['url'] + '/')
                page.wait_for_selector('#repeat-detail select', timeout=30000)
                option = page.eval_on_selector(
                    '#repeat-detail select', 'el=>el.options[0] && el.options[0].value')
                page.eval_on_selector(
                    '#repeat-detail select',
                    '(el,value)=>{el.value=value;el.dispatchEvent(new Event("change",{bubbles:true}))}',
                    option)
                page.click('button:has-text("运行当前批次")')

                page.wait_for_selector('#approval:not(.hidden)', timeout=30000)
                first_path = json.loads(page.text_content('#approval-args') or '{}').get('path', '')
                page.click('#approve')
                page.wait_for_selector('#approval', state='hidden', timeout=30000)
                page.wait_for_selector('#approval:not(.hidden)', timeout=30000)
                second_path = json.loads(page.text_content('#approval-args') or '{}').get('path', '')
                page.click('#deny')
                page.wait_for_selector('#approval', state='hidden', timeout=30000)

                page.wait_for_selector('#workflow-continue:not(.hidden)', timeout=60000)
                partial_view = wait_terminal(app)
                first_task = latest_task(app)
                partial_text = page.inner_text('body')
                continue_text = page.inner_text('#workflow-continue-text')
                page.screenshot(path=str(ROOT / 'browser_plan_partial.png'), full_page=True)
                plan_id = (partial_view.get('workflow_plan') or {}).get('plan_id')
                result['partial'] = {
                    'task_id': partial_view.get('id'),
                    'status': partial_view.get('status'),
                    'answer': partial_view.get('answer'),
                    'summary': partial_view.get('workflow_summary'),
                    'plan_id': plan_id,
                    'continue_text': continue_text,
                    'approvals': [first_path, second_path],
                    'page_has_one': '已落盘 1 份' in partial_text,
                    'page_has_new_plan': '新建计划' in partial_text,
                    'disk': {'meeting_minutes': (workspace / ARCHIVE).exists(),
                             'memos': (workspace / MEMO_ARCHIVE).exists(),
                             'manifest': (workspace / MANIFEST).exists()},
                }

                controller.responses.append(MEMO)
                page.click('#workflow-continue-button')
                previous_id = partial_view['id']
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline and latest_task(app).id == previous_id:
                    time.sleep(0.1)
                approvals = []
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    try:
                        page.wait_for_selector('#approval:not(.hidden)', timeout=1500)
                    except Exception:
                        page.wait_for_timeout(200)
                    else:
                        approvals.append(json.loads(
                            page.text_content('#approval-args') or '{}').get('path', ''))
                        page.click('#approve')
                        page.wait_for_selector('#approval', state='hidden', timeout=30000)
                        continue
                    if latest_task(app).view().get('status') in {'completed', 'failed', 'stopped'}:
                        break
                completed_view = wait_terminal(app)
                page.wait_for_function(
                    "() => document.body.innerText.includes('继续原计划')",
                    timeout=30000)
                completed_text = page.inner_text('body')
                page.screenshot(path=str(ROOT / 'browser_plan_completed.png'), full_page=True)
                manifest = load(workspace / MANIFEST) if (workspace / MANIFEST).exists() else {}
                arch_paths = [item.get('archive_path') for item in manifest.get('entries') or []
                              if item.get('status') == 'archived']
                result['completed'] = {
                    'task_id': completed_view.get('id'),
                    'status': completed_view.get('status'),
                    'answer': completed_view.get('answer'),
                    'summary': completed_view.get('workflow_summary'),
                    'approvals': approvals,
                    'page_has_resume_plan': '继续原计划' in completed_text,
                    'page_has_backfill': '本次补写' in completed_text,
                    'page_has_zero_model_calls': '模型调用 0 次' in completed_text,
                    'page_has_manifest_submitted': '清单已提交' in completed_text,
                    'disk': {'meeting_minutes': (workspace / ARCHIVE).exists(),
                             'memos': (workspace / MEMO_ARCHIVE).exists(),
                             'manifest': (workspace / MANIFEST).exists()},
                    'manifest_paths': arch_paths,
                }
                first_run_id = partial_view.get('run_id')
                second_run_id = completed_view.get('run_id')
                first_ops = app.operations.for_run(first_run_id) if first_run_id else []
                second_ops = app.operations.for_run(second_run_id) if second_run_id else []
                result['first_run_id'] = first_run_id
                result['second_run_id'] = second_run_id
                result['model_calls'] = controller.calls
                result['operations_first'] = first_ops
                result['operations_second'] = second_ops
                result['checks'] = {
                    'partial_archive_only': result['partial']['disk']['meeting_minutes']
                    and not result['partial']['disk']['memos']
                    and not result['partial']['disk']['manifest'],
                    'partial_page_matches': result['partial']['page_has_one']
                    and (plan_id in continue_text),
                    'continue_names_plan': plan_id and plan_id in continue_text,
                    'no_model_call': controller.calls == 1,
                    'same_plan': (completed_view.get('workflow_plan') or {}).get('plan_id') == plan_id,
                    'completed': completed_view.get('status') == 'completed',
                    'only_original_archive': result['completed']['disk']['meeting_minutes']
                    and not result['completed']['disk']['memos'],
                    'manifest_original_path': arch_paths == [ARCHIVE],
                    'page_shows_resume_and_backfill': result['completed']['page_has_resume_plan']
                    and result['completed']['page_has_backfill'],
                    'page_shows_zero_model_calls': result['completed']['page_has_zero_model_calls'],
                    'manifest_submitted': result['completed']['page_has_manifest_submitted'],
                }
                result['passed'] = all(result['checks'].values())
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    (ROOT / 'browser_plan_acceptance.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result.get('checks', {}), ensure_ascii=False, indent=2))
    print('passed', result.get('passed'))
    return 0 if result.get('passed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
