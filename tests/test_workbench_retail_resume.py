import json

import pytest

from kernel.retail_flow import FAMILY
from kernel.retail_samples import (DEMO_ITEMS, DEMO_REVIEW, NEW_INPUTS,
                                 NEW_ITEMS, TEACHER_RULES)
from kernel.web import RequestError, Workbench

CALLS = []


class DemoModel:
    model = 'offline-scripted-fixture / no LLM'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
        CALLS.append(prompt)
        self.last_completion_metadata = {
            'input_tokens': None, 'output_tokens': None,
            'source': 'scripted_fixture_no_model', 'api_requests': 0}
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(DEMO_REVIEW, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            return json.dumps({'rules': TEACHER_RULES, 'escalations': []},
                              ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            items = DEMO_ITEMS if '554495' in prompt else NEW_ITEMS
            return json.dumps({'items': items}, ensure_ascii=False)
        return 'invalid extraction'


def app(root):
    return Workbench(root, model_factory=DemoModel, harness_profile='workbench',
                     shell_backend='host')


def workspace(root):
    for name, text in NEW_INPUTS.items():
        (root / name).write_text(text, encoding='utf-8')


def start(root, policy='ask', input_dir=''):
    workbench = app(root)
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    assert taught['acceptance']['passed']
    workflow = workbench.publish_candidate(candidate['id'], {
        'candidate_sha256': candidate['candidate_sha256'],
        'acceptance_sha256': candidate['acceptance_sha256']})['workflow']
    job = workbench.submit({
        'prompt': '按冻结流程审核当前售后批次', 'policy': policy,
        'workflow': {'name': workflow['name'], 'version': workflow['version'],
                     'sha256': workflow['sha256'], 'input_dir': input_dir}})
    return workbench, workbench.task(job['id'])


def wait_approval(task, timeout=20):
    with task.condition:
        task.condition.wait_for(lambda: task.approval is not None or task.finished is not None,
                                timeout=timeout)
    return task.approval


def wait_finish(task, timeout=20):
    with task.condition:
        task.condition.wait_for(lambda: task.finished is not None, timeout=timeout)
    return task.view()


def test_rejected_write_resumes_the_same_plan_with_zero_model_calls(tmp_path):
    CALLS.clear()
    workspace(tmp_path)
    workbench, task = start(tmp_path)
    approval = wait_approval(task)
    assert approval and approval.get('name') == 'write_file'
    workbench.approve(task.id, approval['id'], False)
    rejected = wait_finish(task)
    assert rejected['status'] == 'failed'
    plan = task.workflow_plan
    assert plan and plan.get('plan_id')
    calls_before = len(CALLS)

    resumed = workbench.resume(task.id)
    new_task = workbench.task(resumed['id'])
    approval = wait_approval(new_task)
    assert approval and approval.get('name') == 'write_file'
    workbench.approve(new_task.id, approval['id'], True)
    view = wait_finish(new_task)
    summary = view['workflow_summary']
    assert view['status'] == 'completed'
    assert summary['resumed'] is True
    assert summary['model_calls'] == 0
    assert summary['plan_id'] == plan['plan_id']
    assert len(CALLS) == calls_before
    assert (tmp_path / 'after_sales_review.json').exists()


def test_restart_while_waiting_for_approval_resumes_without_models(tmp_path):
    CALLS.clear()
    workspace(tmp_path)
    workbench, task = start(tmp_path)
    assert wait_approval(task)
    calls_before = len(CALLS)
    with workbench.operations.connect() as db:
        db.execute("UPDATE operations SET host_pid=? WHERE status='awaiting_approval'",
                   (999999,))

    restarted = app(tmp_path)
    recovered = restarted.task(task.id)
    assert recovered.status == 'stopped'
    resumed = restarted.resume(task.id)
    new_task = restarted.task(resumed['id'])
    approval = wait_approval(new_task)
    restarted.approve(new_task.id, approval['id'], True)
    view = wait_finish(new_task)
    summary = view['workflow_summary']
    assert view['status'] == 'completed'
    assert summary['resumed'] is True and summary['model_calls'] == 0
    assert len(CALLS) == calls_before
    assert (tmp_path / 'after_sales_review.json').exists()


def test_resume_keeps_the_original_relative_input_directory(tmp_path):
    batch = tmp_path / 'batch'
    batch.mkdir()
    for name, text in NEW_INPUTS.items():
        (batch / name).write_text(text, encoding='utf-8')
    workbench, task = start(tmp_path, input_dir='batch')
    approval = wait_approval(task)
    workbench.approve(task.id, approval['id'], False)
    wait_finish(task)
    plan_path = tmp_path / task.workflow_plan['path']
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    assert plan['input_dir'] == 'batch'
    resumed = workbench.resume(task.id)
    new_task = workbench.task(resumed['id'])
    approval = wait_approval(new_task)
    workbench.approve(new_task.id, approval['id'], True)
    view = wait_finish(new_task)
    assert view['status'] == 'completed'
    assert view['workflow_summary']['input_dir'] == 'batch'


def test_changed_input_blocks_resume(tmp_path):
    workspace(tmp_path)
    workbench, task = start(tmp_path)
    approval = wait_approval(task)
    workbench.approve(task.id, approval['id'], False)
    wait_finish(task)
    messages = json.loads((tmp_path / 'messages.json').read_text(encoding='utf-8'))
    messages['messages'][0]['text'] += ' changed'
    (tmp_path / 'messages.json').write_text(json.dumps(messages), encoding='utf-8')
    with pytest.raises(RequestError) as captured:
        workbench.resume(task.id)
    assert '输入已变化' in str(captured.value)


def test_conflicting_output_blocks_resume(tmp_path):
    workspace(tmp_path)
    workbench, task = start(tmp_path)
    approval = wait_approval(task)
    workbench.approve(task.id, approval['id'], False)
    wait_finish(task)
    (tmp_path / 'after_sales_review.json').write_text('{"reviews": {"other": {}}}',
                                                      encoding='utf-8')
    with pytest.raises(RequestError) as captured:
        workbench.resume(task.id)
    assert '售后草案与计划不一致' in str(captured.value)


def test_existing_identical_output_is_verified_without_another_write(tmp_path):
    CALLS.clear()
    workspace(tmp_path)
    workbench, task = start(tmp_path)
    approval = wait_approval(task)
    workbench.approve(task.id, approval['id'], False)
    wait_finish(task)
    plan_path = tmp_path / task.workflow_plan['path']
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    (tmp_path / 'after_sales_review.json').write_text(plan['draft']['content'],
                                                      encoding='utf-8')
    calls_before = len(CALLS)
    resumed = workbench.resume(task.id)
    new_task = workbench.task(resumed['id'])
    view = wait_finish(new_task)
    summary = view['workflow_summary']
    assert view['status'] == 'completed'
    assert summary['writes'] == [{'path': 'after_sales_review.json',
                                  'status': 'existing_verified'}]
    assert summary['model_calls'] == 0
    assert len(CALLS) == calls_before
