import hashlib
import json
from pathlib import Path

from kernel.repeatable import WorkflowStore
from kernel.retail_flow import DEFAULT_RULES, FAMILY, rules_digest
from kernel.retail_samples import (DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW,
                                 NEW_INPUTS, NEW_ITEMS, TEACHER_RULES)
from kernel.web import Workbench
from kernel.workflow_schema import validate_workflow


class DemoModel:
    model = 'offline-scripted-fixture / no LLM'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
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


def wait(task, timeout=30):
    with task.condition:
        task.condition.wait_for(lambda: task.finished is not None, timeout=timeout)
    return task.view()


def publish_teacher_rules(workbench):
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    assert taught['acceptance']['passed'], taught['acceptance']
    published = workbench.publish_candidate(candidate['id'], {
        'candidate_sha256': candidate['candidate_sha256'],
        'acceptance_sha256': candidate['acceptance_sha256']})
    return taught, published['workflow']


def test_workbench_demo_freezes_rules_then_worker_runs_new_batch(tmp_path):
    for name, text in NEW_INPUTS.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    workbench = app(tmp_path)
    taught, workflow = publish_teacher_rules(workbench)
    assert taught['status'] == 'candidate'
    assert taught['rules']['content'] == TEACHER_RULES
    assert taught['candidate']['rules_sha256'] == rules_digest(TEACHER_RULES)
    assert taught['acceptance']['passed'] is True

    config = workbench.config()
    assert any(item['family'] == FAMILY and item['name'] == workflow['name']
               for item in config['workflows'])
    assert any(item.get('default') for item in config['workflows'])
    assert config['workflow_demos']

    job = workbench.submit({
        'prompt': '按冻结流程审核当前售后批次', 'policy': 'auto',
        'workflow': {'name': workflow['name'], 'version': workflow['version'],
                     'sha256': workflow['sha256']}})
    view = wait(workbench.task(job['id']))
    summary = view['workflow_summary']
    assert view['status'] == 'completed', view.get('error')
    assert summary['family'] == FAMILY
    assert summary['rules']['sha256'] == rules_digest(TEACHER_RULES)
    assert summary['rules']['version'] == 'retail-rules-v1'
    assert summary['items'] == 2 and summary['held'] == 1
    assert summary['escalation'] == {'used': False, 'reason': ''}
    assert summary['writes'] == [{'path': 'after_sales_review.json', 'status': 'committed'}]
    assert summary['trace'][0]['rules_sha256'] == rules_digest(TEACHER_RULES)
    assert summary['trace'][0]['prompt_sha256']
    reviews = {item['key']: item for item in summary['reviews']}
    assert reviews['M1#A']['decision'] == 'refund'
    assert reviews['M2#B']['reason'] == 'ambiguous_order_line'
    written = json.loads((tmp_path / 'after_sales_review.json').read_text(encoding='utf-8'))
    assert written['reviews']['M1#A']['refund_pence'] == 200


def test_workbench_reads_retail_inputs_from_a_relative_directory(tmp_path):
    batch = tmp_path / 'batch'
    batch.mkdir()
    for name, text in NEW_INPUTS.items():
        (batch / name).write_text(text, encoding='utf-8')
    workbench = app(tmp_path)
    _taught, workflow = publish_teacher_rules(workbench)
    job = workbench.submit({
        'prompt': '审核 batch 批次', 'policy': 'auto',
        'workflow': {'name': workflow['name'], 'version': workflow['version'],
                     'sha256': workflow['sha256'], 'input_dir': 'batch'}})
    view = wait(workbench.task(job['id']))
    assert view['status'] == 'completed'
    assert (tmp_path / 'after_sales_review.json').exists()


def test_workbench_loads_legacy_frozen_flow_without_teacher_rules(tmp_path):
    for name, text in DEMO_INPUTS.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    executable = {
        'kind': FAMILY, 'version': 1,
        'policy_sha256': hashlib.sha256(
            DEMO_INPUTS['policy.json'].encode('utf-8')).hexdigest(),
        'extraction_version': 'messages-v1',
        'steps': ['extract'], 'escalations': ['invalid'],
    }
    workflow = validate_workflow({
        'name': 'legacy-retail-workbench', 'family': FAMILY,
        'steps': ['Extract', 'Decide'], 'parameters': ['Orders', 'Messages'],
        'outputs': ['after_sales_review.json'], 'checks': ['Policy digest'],
        'escalations': ['invalid'], 'executable': executable,
    })
    frozen = WorkflowStore(tmp_path).freeze(workflow)
    workbench = app(tmp_path)
    job = workbench.submit({
        'prompt': '运行旧版流程', 'policy': 'auto',
        'workflow': {'name': frozen['name'], 'version': frozen['version'],
                     'sha256': frozen['sha256']}})
    view = wait(workbench.task(job['id']))
    summary = view['workflow_summary']
    assert view['status'] == 'completed'
    assert summary['rules']['sha256'] == rules_digest(DEFAULT_RULES)
    assert summary['trace'][0]['rules_version'] == 'retail-rules-v1'
    assert (tmp_path / 'after_sales_review.json').exists()
