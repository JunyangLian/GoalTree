import hashlib
import json

import pytest

from kernel import privacy
from kernel.privacy import PrivacyDenied, PrivacyStore
from kernel.repeatable import RepeatableRunner, WorkflowStore
from kernel.retail_flow import FAMILY
from kernel.retail_samples import DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW, TEACHER_RULES
from kernel.web import RequestError, Workbench
from kernel.workflow_schema import validate_workflow


class GuardedFixture:
    model = 'guarded-fixture'
    last_completion_metadata = {}

    def __init__(self, url):
        self.url = url
        self.prompts = []
        self.sent = 0

    def complete(self, prompt, max_new_tokens=1024, **kwargs):
        privacy.outbound(self.url, json.dumps({'messages': [{'content': prompt}]}),
                         {'content-type': 'application/json'}, 'model')
        self.sent += 1
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(DEMO_REVIEW, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            return json.dumps({'rules': TEACHER_RULES, 'escalations': []}, ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            return json.dumps({'items': DEMO_ITEMS}, ensure_ascii=False)
        return 'invalid extraction'


def legacy_workflow():
    return validate_workflow({
        'name': 'privacy-retail', 'family': FAMILY,
        'steps': ['Extract', 'Decide'], 'parameters': ['Orders', 'Messages'],
        'outputs': ['after_sales_review.json'], 'checks': ['Policy digest'],
        'escalations': ['invalid'],
        'executable': {
            'kind': FAMILY, 'version': 1,
            'policy_sha256': hashlib.sha256(
                DEMO_INPUTS['policy.json'].encode('utf-8')).hexdigest(),
            'extraction_version': 'messages-v1',
            'steps': ['extract'], 'escalations': ['invalid'],
        },
    })


def prepare_privacy(root, url):
    store = PrivacyStore(root)
    store.initialize(url)
    return store


def test_core_file_is_blocked_before_an_external_model_call(tmp_path):
    store = prepare_privacy(tmp_path, 'https://example.com/v1')
    store.label('file:messages.json', 'core')
    client = GuardedFixture('https://example.com/v1')
    runner = RepeatableRunner(client, client, root=tmp_path, family=FAMILY,
                              enable_worker=True, enable_escalation=True)
    workflow = legacy_workflow()
    with pytest.raises(PrivacyDenied) as captured:
        runner.execute_retail_contract(workflow, DEMO_INPUTS, ['after_sales_review.json'])
    assert captured.value.rule == 'core_external_forbidden'
    assert client.sent == 0
    assert client.prompts == []


def test_authorized_general_data_reaches_the_external_destination(tmp_path):
    store = prepare_privacy(tmp_path, 'https://example.com/v1')
    store.label('file:messages.json', 'general')
    client = GuardedFixture('https://example.com/v1')
    runner = RepeatableRunner(client, client, root=tmp_path, family=FAMILY,
                              enable_worker=True, enable_escalation=True)
    result = runner.execute_retail_contract(legacy_workflow(), DEMO_INPUTS,
                                            ['after_sales_review.json'])
    assert result['status'] == 'completed'
    assert client.sent == 1


def test_local_destination_may_receive_core_with_the_same_lineage(tmp_path):
    store = prepare_privacy(tmp_path, 'http://127.0.0.1:9/v1')
    store.label('file:messages.json', 'core')
    client = GuardedFixture('http://127.0.0.1:9/v1')
    runner = RepeatableRunner(client, client, root=tmp_path, family=FAMILY,
                              enable_worker=True, enable_escalation=True)
    result = runner.execute_retail_contract(legacy_workflow(), DEMO_INPUTS,
                                            ['after_sales_review.json'])
    assert result['status'] == 'completed'
    assert client.sent == 1


def test_workbench_demo_blocks_core_before_sending(tmp_path):
    instances = []

    def factory():
        client = GuardedFixture('https://example.com/v1')
        instances.append(client)
        return client

    store = prepare_privacy(tmp_path, 'https://example.com/v1')
    store.label('file:messages.json', 'core')
    app = Workbench(tmp_path, model_factory=factory, harness_profile='workbench',
                    shell_backend='host')
    with pytest.raises(RequestError) as captured:
        app.demo_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    assert '隐私' in str(captured.value)
    assert all(client.sent == 0 for client in instances)


def test_workbench_demo_runs_when_the_source_is_authorized(tmp_path):
    instances = []

    def factory():
        client = GuardedFixture('https://example.com/v1')
        instances.append(client)
        return client

    store = prepare_privacy(tmp_path, 'https://example.com/v1')
    store.label('file:messages.json', 'general')
    app = Workbench(tmp_path, model_factory=factory, harness_profile='workbench',
                    shell_backend='host')
    taught = app.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    assert taught['acceptance']['passed']
    candidate = taught['candidate']
    app.publish_candidate(candidate['id'], {
        'candidate_sha256': candidate['candidate_sha256'],
        'acceptance_sha256': candidate['acceptance_sha256']})
    assert any(client.sent for client in instances)
