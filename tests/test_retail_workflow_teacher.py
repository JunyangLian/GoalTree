import json

import pytest

from kernel.repeatable import RepeatableRunner, WorkflowStore
from kernel.retail_flow import (DEFAULT_RULES, FAMILY, compile_retail_flow,
                              execute_retail_flow, policy_digest, rules_digest)
from kernel.retail_samples import (DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW,
                                 NEW_INPUTS, NEW_ITEMS, TEACHER_RULES)
from kernel.workflow_schema import validate_workflow

CUSTOM_RULE = "Always cite the source order line number when the same SKU repeats."


class TeacherFixture:
    model = 'teacher-fixture'

    def __init__(self, rules, review, items):
        self.rules, self.review, self.items = rules, review, items
        self.prompts = []

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(self.review, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            return json.dumps({'rules': self.rules, 'escalations': []}, ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            return json.dumps({'items': self.items}, ensure_ascii=False)
        return 'invalid extraction'


class WorkerFixture:
    model = 'worker-fixture'

    def __init__(self, items, required_phrase=None):
        self.items, self.required_phrase = items, required_phrase
        self.prompts = []

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        if self.required_phrase and self.required_phrase not in prompt:
            return json.dumps({'items': []})
        return json.dumps({'items': self.items}, ensure_ascii=False)


class BrokenWorker:
    model = 'worker-fixture'

    def __init__(self):
        self.prompts = []

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        return 'not json'


def learned(tmp_path, rules=None):
    teacher = TeacherFixture(rules or TEACHER_RULES, DEMO_REVIEW, DEMO_ITEMS)
    worker = WorkerFixture(DEMO_ITEMS)
    runner = RepeatableRunner(teacher, worker, root=tmp_path, family=FAMILY,
                              enable_worker=True, enable_escalation=True)
    demo = runner.demonstrate_retail(DEMO_INPUTS, ['after_sales_review.json'],
                                     reference=DEMO_REVIEW)
    assert demo['status'] == 'completed'
    result = runner.learn_retail_contract(demo, DEMO_INPUTS, ['after_sales_review.json'])
    assert result['status'] == 'completed', result
    return runner, teacher, worker, runner.workflow['frozen']


def test_frozen_rules_are_versioned_and_replayed(tmp_path):
    runner, teacher, worker, frozen = learned(tmp_path)
    demo_prompt = next(prompt for prompt in teacher.prompts if 'Complete one verified' in prompt)
    assert 'exact reason code' in demo_prompt
    assert 'within_policy' in demo_prompt and 'identity_unverified' in demo_prompt
    source = frozen['source']
    assert frozen['version'] == 1
    assert source['rules_version'] == 'retail-rules-v1'
    assert source['rules_sha256'] == rules_digest(TEACHER_RULES)
    assert source['demonstration_sha256']
    rules = frozen['workflow']['executable']['rules']
    assert rules == TEACHER_RULES
    assert 'Teacher rule validation' in (frozen['workflow'].get('checks') or [])


def test_teacher_rule_enters_worker_request_and_changes_delivery(tmp_path):
    rules = {**TEACHER_RULES, 'request_detection': [CUSTOM_RULE, TEACHER_RULES['request_detection'][1]]}
    runner, teacher, _worker, frozen = learned(tmp_path, rules=rules)
    worker = WorkerFixture(NEW_ITEMS, required_phrase=CUSTOM_RULE)
    run = RepeatableRunner(teacher, worker, root=tmp_path, family=FAMILY,
                           enable_worker=True, enable_escalation=False)
    result = run.execute_retail_contract(frozen['workflow'], NEW_INPUTS,
                                         ['after_sales_review.json'])
    assert result['status'] == 'completed'
    prompt = worker.prompts[-1]
    assert CUSTOM_RULE in prompt
    head = run.last_trace[0]
    assert head['rules_sha256'] == rules_digest(frozen['workflow']['executable']['rules'])
    assert head['actor'] == 'primary'
    reviews = json.loads(result['writes']['after_sales_review.json'])['reviews']
    assert reviews['M1#A']['decision'] == 'refund'
    assert reviews['M2#B']['reason'] == 'ambiguous_order_line'

    baseline = compile_retail_flow({
        'kind': FAMILY, 'version': 1,
        'policy_sha256': policy_digest(NEW_INPUTS['policy.json']),
        'extraction_version': 'messages-v1',
        'steps': ['extract'], 'escalations': ['invalid'],
    })
    baseline_worker = WorkerFixture(NEW_ITEMS, required_phrase=CUSTOM_RULE)
    blocked, _trace = execute_retail_flow(
        baseline, NEW_INPUTS, extractor=lambda prompt: baseline_worker.complete(prompt, 1024))
    assert blocked['status'] == 'needs_review'
    assert CUSTOM_RULE not in baseline_worker.prompts[-1]
    assert CUSTOM_RULE in prompt


def test_worker_can_finish_without_escalation(tmp_path):
    runner, teacher, _worker, frozen = learned(tmp_path)
    worker = WorkerFixture(DEMO_ITEMS)
    run = RepeatableRunner(teacher, worker, root=tmp_path, family=FAMILY,
                           enable_worker=True, enable_escalation=True)
    result = run.execute_retail_contract(frozen['workflow'], DEMO_INPUTS,
                                         ['after_sales_review.json'])
    assert result['status'] == 'completed'
    assert run.last_trace[0]['actor'] == 'primary'
    assert not any('Previous extraction was invalid' in prompt for prompt in teacher.prompts)


def test_invalid_worker_extraction_escalates_to_teacher(tmp_path):
    runner, teacher, _worker, frozen = learned(tmp_path)
    run = RepeatableRunner(teacher, BrokenWorker(), root=tmp_path, family=FAMILY,
                           enable_worker=True, enable_escalation=True)
    result = run.execute_retail_contract(frozen['workflow'], DEMO_INPUTS,
                                         ['after_sales_review.json'])
    assert result['status'] == 'completed'
    assert run.last_trace[0]['actor'] == 'escalated'
    assert 'Previous extraction was invalid' in teacher.prompts[-1]


def test_unsupported_teacher_rules_fail_before_freeze(tmp_path):
    bad_rules = {**TEACHER_RULES, 'unsupported': 'value'}
    teacher = TeacherFixture(bad_rules, DEMO_REVIEW, DEMO_ITEMS)
    runner = RepeatableRunner(teacher, WorkerFixture(DEMO_ITEMS), root=tmp_path,
                              family=FAMILY, enable_worker=True, enable_escalation=True)
    demo = runner.demonstrate_retail(DEMO_INPUTS, ['after_sales_review.json'],
                                     reference=DEMO_REVIEW)
    result = runner.learn_retail_contract(demo, DEMO_INPUTS, ['after_sales_review.json'])
    assert result['status'] == 'needs_review'
    assert 'rules' in result['detail']
    assert WorkflowStore(tmp_path).list() == []


def test_old_frozen_workflow_without_rules_still_loads_and_runs(tmp_path):
    spec = {
        'kind': FAMILY, 'version': 1,
        'policy_sha256': policy_digest(DEMO_INPUTS['policy.json']),
        'extraction_version': 'messages-v1',
        'steps': ['extract'], 'escalations': ['invalid'],
    }
    workflow = validate_workflow({
        'name': 'legacy-retail-flow', 'family': FAMILY,
        'steps': ['Extract', 'Decide'], 'parameters': ['Orders', 'Messages'],
        'outputs': ['after_sales_review.json'], 'checks': ['Policy digest'],
        'escalations': ['invalid'], 'executable': spec,
    })
    frozen = WorkflowStore(tmp_path).freeze(workflow)
    loaded = WorkflowStore(tmp_path).load(frozen['name'], frozen['version'])
    run = RepeatableRunner(TeacherFixture(TEACHER_RULES, DEMO_REVIEW, DEMO_ITEMS),
                           WorkerFixture(DEMO_ITEMS), root=tmp_path, family=FAMILY,
                           enable_worker=True, enable_escalation=False)
    result = run.execute_retail_contract(loaded['workflow'], DEMO_INPUTS,
                                         ['after_sales_review.json'])
    assert result['status'] == 'completed'
    assert run.last_trace[0]['rules_sha256'] == rules_digest(DEFAULT_RULES)
