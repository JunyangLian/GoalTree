import json
import subprocess
import sys
from pathlib import Path

import pytest

from kernel.repeatable import (RepeatableRunner, WorkflowStore, check_ledger, digest,
                             parse_records, recent_runs)
from kernel.workflow_schema import validate_workflow

ROOT = Path(__file__).resolve().parents[1]
INPUTS = {'inbox/plan.txt': 'Title: Access review\nOwner: Mira\nDue: 2027-01-14\n'}
EXPECTED = {'plan.txt': {'title': 'Access review', 'owner': 'Mira', 'due': '2027-01-14'}}
WORKFLOW = {
    'name': 'records-ledger', 'steps': ['read inbox', 'write records.json'],
    'parameters': ['input_directory=inbox/'], 'outputs': ['records.json'],
    'checks': ['all fields present'],
    'escalations': ['missing_required', 'conflicting_required'],
}


def test_workflow_schema_rejects_unknown_and_canonicalizes():
    workflow = {
        'name': 'records-ledger', 'family': 'records',
        'steps': ['read inbox', 'write records.json'],
        'parameters': ['input_directory=inbox/'], 'outputs': ['records.json'],
        'checks': ['all fields present'], 'escalations': ['missing_required'],
    }
    assert validate_workflow(workflow)['name'] == 'records-ledger'
    normalized = validate_workflow({
        **workflow, 'applicability': 'records from notes',
        'parameters': {'input_directory': 'inbox/'},
        'escalations': {'missing_required': 'stop before writing'},
    })
    assert normalized['applicability'] == {'task_types': ['records from notes']}
    assert normalized['parameters'] == ['input_directory: inbox/']
    assert normalized['escalations'] == ['missing_required: stop before writing']
    with pytest.raises(ValueError):
        validate_workflow({**workflow, 'unexpected': True})
    with pytest.raises(ValueError):
        validate_workflow({**workflow, 'steps': []})


def test_parse_records_aliases_duplicates_and_conflicts():
    parsed = parse_records({
        'inbox/a.txt': 'Subject: Stock transfer\nassigned to: Ana\ndeadline: 2027-02-04\n',
        'inbox/b.txt': 'Title: Audit\nOwner: Ty\nAssigned to: Ty\nDue: 2027-02-06\n',
        'readme.txt': 'ignored\n',
    })
    assert parsed['records']['a.txt'] == {
        'title': 'Stock transfer', 'owner': 'Ana', 'due': '2027-02-04'}
    assert parsed['records']['b.txt']['owner'] == 'Ty'
    assert parsed['reason'] == ''

    missing = parse_records({'inbox/a.txt': 'Title: X\nOwner: Y\n'})
    assert missing['reason'] == 'missing_required'
    conflict = parse_records({'inbox/a.txt': 'Title: X\nOwner: A\nAssigned to: B\nDue: 2027-01-01\n'})
    assert conflict['reason'] == 'conflicting_required'
    assert conflict['conflicts'] == {'a.txt': 'owner'}


def test_check_ledger_enforces_scope_fields_and_coverage():
    good = json.dumps(EXPECTED)
    assert check_ledger({'records.json': good}, INPUTS)[0]
    assert not check_ledger({'other.json': good}, INPUTS)[0]
    assert not check_ledger({'records.json': json.dumps({'inbox/plan.txt': EXPECTED['plan.txt']})},
                            INPUTS)[0]
    assert not check_ledger({'records.json': json.dumps({'plan.txt': {'title': 'x'}})},
                            INPUTS)[0]
    assert not check_ledger({'records.json': json.dumps({'plan.txt': {
        'title': 'x', 'owner': 'y', 'due': '01/02/2027'}})}, INPUTS)[0]
    duplicated = '{"plan.txt":{"title":"a","owner":"b","due":"2027-01-01"},' \
                 '"plan.txt":{"title":"a","owner":"b","due":"2027-01-01"}}'
    assert not check_ledger({'records.json': duplicated}, INPUTS)[0]
    assert not check_ledger({'records.json': '{}'}, INPUTS)[0]


def test_workflow_freeze_versions_and_receipts(tmp_path):
    store = WorkflowStore(tmp_path)
    workflow = {
        'name': 'records-ledger', 'steps': ['read', 'write'],
        'parameters': ['input_directory=inbox/'], 'outputs': ['records.json'],
        'checks': ['fields present'], 'escalations': ['missing_required'],
    }
    first = store.freeze(workflow, session_id='demo-session', task_id='task-1', run_id='run-1')
    second = store.freeze(workflow, session_id='demo-session', task_id='task-2', run_id='run-2')
    assert first['version'] == 1 and second['version'] == 2
    assert first['receipt_id'] and first['learning_item_id']
    loaded = store.load('records-ledger')
    assert loaded['version'] == 2 and loaded['sha256'] == second['sha256']
    assert store.list()[0]['version'] == 2

    path = tmp_path / store.list()[0]['path']
    tampered = json.loads(path.read_text(encoding='utf-8'))
    tampered['workflow']['steps'] = ['tampered']
    path.write_text(json.dumps(tampered), encoding='utf-8')
    with pytest.raises(Exception):
        store.load('records-ledger', 2)


def test_offline_round_trip_records_flow(tmp_path):
    runner = RepeatableRunner(root=tmp_path, offline=True)
    demo = runner.demonstrate('demo', tmp_path, INPUTS)
    assert demo['status'] == 'completed' and 'records.json' in demo['writes']
    learned = runner.learn(demo)
    workflow = learned['workflow']
    assert learned['frozen']['version'] == 1

    plan = runner.prepare(workflow, INPUTS)
    assert runner.check(workflow, plan, INPUTS) == {'status': 'approve'}
    result = runner.execute(workflow, INPUTS, plan)
    assert result['status'] == 'completed'
    assert runner.review(workflow, INPUTS, result) == {'status': 'approve'}

    conflict = {'inbox/a.txt': 'Title: X\nOwner: A\nAssigned to: B\nDue: 2027-01-01\n'}
    bad_plan = runner.prepare(workflow, conflict)
    blocked = runner.check(workflow, bad_plan, conflict)
    assert blocked == {'status': 'needs_review', 'reason': 'conflicting_required'}
    assert runner.execute(workflow, conflict) == {
        'status': 'needs_review', 'reason': 'conflicting_required'}

    record = runner.save_run(tmp_path, status='completed', inputs=INPUTS,
                             writes=['records.json'], prompt='demo prompt')
    assert record['workflow']['version'] == 1
    assert recent_runs(tmp_path)[0]['run_id'] == record['run_id']
    assert recent_runs(tmp_path)[0]['prompt'] == 'demo prompt'


def test_check_host_guard_short_circuits_before_model(tmp_path):
    class Boom:
        model = 'boom'

        def complete(self, *args, **kwargs):
            raise AssertionError('model must not be called for a host-detected conflict')

    runner = RepeatableRunner(Boom(), None, root=tmp_path, offline=False)
    workflow = validate_workflow(WORKFLOW)
    conflict = {'inbox/a.txt': 'Title: X\nOwner: A\nAssigned to: B\nDue: 2027-01-01\n'}
    decision = runner.check(workflow, {'input_paths': ['inbox/a.txt'],
                                       'output_paths': [], 'risks': []}, conflict)
    assert decision == {'status': 'needs_review', 'reason': 'conflicting_required'}
    assert runner.stages[0]['model'] == 'host:guard'


def test_dispatch_offline_protocol_round_trip(tmp_path):
    inputs = {
        'batch.json': '{"batch":"batch-x","cutoff":"2027-02-15"}\n',
        'queues.csv': 'alias,queue\nN Dock,north\n',
        'policy.txt': 'Read inputs and write dispatch.json.\n',
        'inbox/original-east.tsv': 'ticket\tsite\towner\tdue\tpriority\nT101\tN Dock\tMira\t2027-03-11\tnormal\n',
    }
    runner = RepeatableRunner(root=tmp_path, offline=True, family='dispatch_ledger')
    demo = runner.demonstrate('demo', tmp_path, inputs)
    assert demo['status'] == 'completed' and set(demo['writes']) == {'dispatch.json'}
    workflow = runner.learn(demo)['workflow']
    assert workflow['family'] == 'dispatch_ledger'
    plan = runner.prepare(workflow, inputs)
    assert plan['input_paths'] == sorted(inputs)
    assert plan['output_paths'] == ['dispatch.json']
    assert runner.check(workflow, plan, inputs) == {'status': 'approve'}
    result = runner.execute(workflow, inputs, plan)
    assert result['status'] == 'completed' and 'dispatch.json' in result['writes']
    assert runner.review(workflow, inputs, result) == {'status': 'approve'}


def test_dispatch_check_does_not_use_records_host_guard(tmp_path):
    class Approve:
        model = 'teacher'
        last_completion_metadata = {}

        def complete(self, prompt, max_new_tokens, **kwargs):
            return '{"status":"approve"}'

    runner = RepeatableRunner(Approve(), None, root=tmp_path, offline=False,
                              family='dispatch_ledger')
    inputs = {'inbox/original-a.tsv': 'ticket\tsite\towner\tdue\tpriority\nT1\tN Dock\tA\t2027-01-01\tnormal\n'}
    plan = {'input_paths': ['inbox/original-a.tsv'], 'output_paths': ['dispatch.json'], 'risks': []}
    assert runner.check({'steps': ['x']}, plan, inputs) == {'status': 'approve'}
    assert runner.stages[-1]['model'] == 'teacher'


def test_dispatch_execute_strips_top_level_status(tmp_path):
    class Ledger:
        model = 'worker'
        last_completion_metadata = {}

        def complete(self, prompt, max_new_tokens, **kwargs):
            return json.dumps({'status': 'completed', 'batch': 'b', 'ready': {},
                               'held': {}, 'summary': {'ready': 0, 'held': 0,
                                                       'by_queue': {}}})

    runner = RepeatableRunner(None, Ledger(), root=tmp_path, offline=False,
                              family='dispatch_ledger')
    result = runner.execute({'steps': ['x']}, {})
    assert result['status'] == 'completed'
    payload = json.loads(result['writes']['dispatch.json'])
    assert 'status' not in payload and payload['batch'] == 'b'


def test_adapter_protocol_offline(tmp_path):
    adapter = ROOT / 'scripts/goaltree_repeat_adapter.py'
    state = tmp_path / 'state'
    command = [sys.executable, str(adapter), '--offline', '--state-dir', str(state)]

    def call(request):
        done = subprocess.run(command, input=json.dumps(request), capture_output=True,
                              text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    base = {'version': 2, 'family': 'records', 'case_id': 'case', 'prompt': 'p', 'inputs': INPUTS}
    prepared = call({**base, 'stage': 'prepare', 'workflow': WORKFLOW})
    assert prepared['checkpoint']['output_paths'] == ['records.json']
    assert call({**base, 'stage': 'check', 'workflow': WORKFLOW,
                 'checkpoint': prepared['checkpoint']})['status'] == 'approve'
    executed = call({**base, 'stage': 'execute', 'workflow': WORKFLOW,
                     'approved_checkpoint': prepared['checkpoint']})
    assert executed['status'] == 'completed'
    assert json.loads(executed['writes']['records.json']) == EXPECTED
    assert call({**base, 'stage': 'review', 'workflow': WORKFLOW,
                 'proposal': executed})['status'] == 'approve'
    assert list((state / '.kernel/repeat').glob('*/run.json'))

    conflict = {'inbox/a.txt': 'Title: X\nOwner: A\nAssigned to: B\nDue: 2027-01-01\n'}
    blocked = call({**base, 'stage': 'prepare', 'workflow': WORKFLOW, 'inputs': conflict})
    decision = call({**base, 'stage': 'check', 'workflow': WORKFLOW,
                     'inputs': conflict, 'checkpoint': blocked['checkpoint']})
    assert decision['status'] == 'needs_review'
    assert decision['reason'] == 'conflicting_required'


def test_adapter_binds_each_run_to_frozen_version(tmp_path):
    adapter = ROOT / 'scripts/goaltree_repeat_adapter.py'
    state = tmp_path / 'state'
    command = [sys.executable, str(adapter), '--offline', '--state-dir', str(state)]

    def call(request):
        done = subprocess.run(command, input=json.dumps(request), capture_output=True,
                              text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    base = {'version': 2, 'family': 'records', 'case_id': 'case', 'prompt': 'p', 'inputs': INPUTS}
    demo = call({**base, 'stage': 'demonstrate'})
    learned = call({**base, 'stage': 'learn',
                    'verified_demonstration': {'writes': demo['writes'], 'activity': demo['activity']}})
    workflow = learned['workflow']
    call({**base, 'stage': 'execute', 'workflow': workflow})
    runs = [json.loads(path.read_text(encoding='utf-8'))
            for path in (state / '.kernel/repeat').glob('*/run.json')]
    executed = [run for run in runs if run['workflow'] and run['writes']]
    assert executed and executed[-1]['workflow']['version'] == 1
    assert executed[-1]['workflow']['sha256'] == digest(workflow)
