import json

import pytest

from kernel.repeatable import RepeatableError, WorkflowCandidateStore
from kernel.retail_admission import (NEGATIVE_RULES, NEGATIVE_RULES_SHA256,
                                   POSITIVE_RULES, POSITIVE_RULES_SHA256, evaluate)
from kernel.retail_flow import FAMILY, policy_digest, rules_digest
from kernel.retail_samples import (DEMO_ITEMS, DEMO_REVIEW, NEW_INPUTS,
                                 NEW_ITEMS, POLICY_JSON, TEACHER_RULES)
from kernel.web import RequestError, Workbench


class AdmissionModel:
    model = 'offline-admission-fixture'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.last_completion_metadata = {'input_tokens': None, 'output_tokens': None,
                                         'source': 'scripted_fixture_no_model'}
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(DEMO_REVIEW, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            rules = NEGATIVE_RULES if 'deprecated' in prompt else TEACHER_RULES
            return json.dumps({'rules': rules, 'escalations': []}, ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            items = DEMO_ITEMS if '554495' in prompt else NEW_ITEMS
            return json.dumps({'items': items}, ensure_ascii=False)
        return 'invalid extraction'


def app(root):
    return Workbench(root, model_factory=AdmissionModel, harness_profile='workbench',
                     shell_backend='host')


def base_executable():
    return {'kind': FAMILY, 'version': 1,
            'policy_sha256': policy_digest(POLICY_JSON),
            'extraction_version': 'messages-v1',
            'steps': ['extract'], 'escalations': ['invalid']}


def test_replay_distinguishes_negative_and_positive_rules():
    negative = evaluate(base_executable(), NEGATIVE_RULES)
    positive = evaluate(base_executable(), POSITIVE_RULES)
    assert rules_digest(NEGATIVE_RULES) == NEGATIVE_RULES_SHA256
    assert rules_digest(POSITIVE_RULES) == POSITIVE_RULES_SHA256
    assert negative['passed'] is False
    assert negative['classification'] == 'candidate_regression'
    assert negative['cases'][0]['classification'] == 'passed'
    assert negative['cases'][1]['classification'] == 'candidate_regression'
    assert negative['failure']['expected_line_no'] == 2
    assert negative['failure']['line_no'] == 0
    assert negative['failure']['expected_decision'] == 'refund'
    assert negative['failure']['actual_decision'] == 'hold'
    assert positive['passed'] is True


def test_negative_candidate_is_blocked_and_not_listed(tmp_path):
    workbench = app(tmp_path)
    taught = workbench.teach_workflow({'family': FAMILY,
                                       'case_id': 'retail_teach_deprecated'})
    assert taught['status'] == 'blocked'
    assert taught['candidate']['status'] == 'blocked'
    assert taught['acceptance']['classification'] == 'candidate_regression'
    config = workbench.config()
    assert any(item.get('default') for item in config['workflows'])
    assert not any(item.get('rules_sha256') == taught['candidate']['rules_sha256']
                   for item in config['workflows'])
    with pytest.raises(RequestError):
        workbench.publish_candidate(taught['candidate']['id'], {
            'candidate_sha256': taught['candidate']['candidate_sha256'],
            'acceptance_sha256': taught['candidate']['acceptance_sha256']})


def test_positive_candidate_publishes_and_then_runs(tmp_path):
    for name, text in NEW_INPUTS.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    workbench = app(tmp_path)
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    assert taught['acceptance']['passed'] and candidate['status'] == 'candidate'
    assert not any(item.get('rules_sha256') == candidate['rules_sha256']
                   for item in workbench.config()['workflows'])
    published = workbench.publish_candidate(candidate['id'], {
        'candidate_sha256': candidate['candidate_sha256'],
        'acceptance_sha256': candidate['acceptance_sha256']})
    workflow = published['workflow']
    assert any(item.get('name') == workflow['name']
               for item in workbench.config()['workflows'])
    job = workbench.submit({'prompt': '审核当前批次', 'policy': 'auto',
                            'workflow': workflow})
    task = workbench.task(job['id'])
    with task.condition:
        task.condition.wait_for(lambda: task.finished is not None, timeout=30)
    assert task.view()['status'] == 'completed'
    assert (tmp_path / 'after_sales_review.json').exists()


def test_unpublished_candidate_cannot_be_run(tmp_path):
    workbench = app(tmp_path)
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    with pytest.raises(RequestError) as captured:
        workbench.submit({'prompt': '尝试运行未发布候选', 'workflow': {
            'candidate_id': candidate['id'], 'name': 'ignored', 'version': 1,
            'sha256': candidate['rules_sha256']}})
    assert '发布前不能直接运行' in str(captured.value)


def test_publish_rejects_mismatched_hashes_and_tampered_candidate(tmp_path):
    workbench = app(tmp_path)
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    hashes = {key: candidate[key] for key in ('candidate_sha256', 'acceptance_sha256')}
    for key in hashes:
        with pytest.raises(RequestError) as captured:
            workbench.publish_candidate(candidate['id'], {**hashes, key: '0' * 64})
        assert captured.value.status == 409
        assert {item['name'] for item in workbench.workflow_catalog()} == {taught['baseline']['name']}
        assert not (tmp_path / '.kernel/workflows' / candidate['workflow_name']).exists()
    path = tmp_path / '.kernel/workflow_candidates' / (candidate['id'] + '.json')
    value = json.loads(path.read_text(encoding='utf-8'))
    value['rules']['request_detection'][0] = 'tampered'
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    with pytest.raises(RepeatableError):
        WorkflowCandidateStore(tmp_path).load(candidate['id'])


def test_workflow_stays_unavailable_if_publishing_its_receipt_fails(tmp_path, monkeypatch):
    workbench = app(tmp_path)
    taught = workbench.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    candidate = taught['candidate']
    hashes = {key: candidate[key] for key in ('candidate_sha256', 'acceptance_sha256')}

    def fail_publish(self, *args):
        raise RepeatableError('simulated candidate receipt persistence failure')

    with monkeypatch.context() as patch:
        patch.setattr(WorkflowCandidateStore, 'publish', fail_publish)
        with pytest.raises(RequestError):
            workbench.publish_candidate(candidate['id'], hashes)
    assert {item['name'] for item in workbench.workflow_catalog()} == {taught['baseline']['name']}
    current = json.loads((tmp_path / '.kernel/workflows/current.json').read_text(encoding='utf-8'))
    assert current['name'] == taught['baseline']['name']
    orphan = {'name': candidate['workflow_name'], 'version': 1}
    with pytest.raises(RequestError) as captured:
        workbench.submit({'prompt': 'Run the incomplete publication', 'workflow': orphan})
    assert captured.value.status == 404

    published = workbench.publish_candidate(candidate['id'], hashes)
    workflow = published['workflow']
    listed = {(item['name'], item['version']) for item in workbench.workflow_catalog()}
    assert (workflow['name'], workflow['version']) in listed
    assert (orphan['name'], orphan['version']) not in listed
