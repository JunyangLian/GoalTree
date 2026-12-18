import copy
import hashlib
import json

import pytest

from kernel.ledger_flow import (LedgerError, PolicyRevalidationRequired,
                              compile_ledger_flow, execute_ledger_flow)

SPEC = {
    'kind': 'ledger', 'version': 1,
    'operations': ['load', 'filter', 'select', 'merge', 'normalize', 'validate', 'emit'],
    'inputs': {
        'batch': {'glob': 'batch.json', 'format': 'json'},
        'queues': {'glob': 'queues.csv', 'format': 'csv', 'header': True},
        'policy': {'glob': 'policy.txt', 'format': 'text'},
        'originals': {'glob': 'inbox/original-*.tsv', 'format': 'tsv', 'header': True},
        'changes': {'glob': 'inbox/changes-*', 'format': 'auto', 'header': True,
                    'pipe_columns': ['ticket', 'revision', 'effective', 'status', 'field', 'value'],
                    'comment_prefix': '#'},
    },
    'batch': {'value_field': 'batch', 'cutoff_field': 'cutoff'},
    'queues': {'alias_field': 'alias', 'queue_field': 'queue'},
    'originals': {'key_field': 'ticket', 'fields': ['site', 'owner', 'due', 'priority']},
    'changes': {'key_field': 'ticket', 'revision_field': 'revision',
                'effective_field': 'effective', 'status_field': 'status',
                'field_field': 'field', 'value_field': 'value', 'approved': ['approved']},
    'normalize': {
        'site': {'op': 'alias', 'unknown_reason': 'unsupported_category', 'output_field': 'queue'},
        'owner': {'op': 'trim'},
        'due': {'op': 'date', 'formats': ['%Y-%m-%d', '%d %b %Y'],
                'invalid_reason': 'missing_required'},
        'priority': {'op': 'lower', 'allowed': ['high', 'normal', 'low'],
                     'invalid_reason': 'unsupported_category'},
    },
    'selection': {'tie_break': ['path', 'line'], 'clear_values': ['', 'clear']},
    'validation': {'required': ['owner', 'due', 'priority', 'queue'],
                   'precedence': ['conflicting_required', 'missing_required',
                                  'unsupported_category'],
                   'conflict_reason': 'conflicting_required',
                   'missing_reason': 'missing_required'},
    'whole_task': {'duplicate_original_key': 'ticket', 'reason': 'conflicting_required'},
    'output': {'path': 'dispatch.json', 'batch_key': 'batch', 'ready_key': 'ready',
               'held_key': 'held', 'summary_key': 'summary',
               'fields': ['owner', 'due', 'priority', 'queue'], 'source': True,
               'summary_fields': ['ready', 'held', 'by_queue']},
    'provenance': [{'condition': 'test', 'rule': 'test rule'}],
}

BASE = {
    'batch.json': '{"batch":"b1","cutoff":"2027-02-15"}\n',
    'queues.csv': 'alias,queue\nN Dock,north\nHarbor,port\n',
    'policy.txt': 'test policy\n',
    'inbox/original-east.tsv': 'ticket\tsite\towner\tdue\tpriority\nT1\tN Dock\tMia\t2027-03-01\tnormal\n',
}


def run(inputs, spec=None):
    payload = {**BASE, **inputs}
    return execute_ledger_flow(spec or SPEC, payload)


def test_compile_rejects_unknown_operation_and_bad_glob():
    broken = {**SPEC, 'operations': ['load', 'code']}
    with pytest.raises(LedgerError):
        compile_ledger_flow(broken)
    broken = json.loads(json.dumps(SPEC))
    broken['inputs']['batch']['glob'] = '../batch.json'
    with pytest.raises(LedgerError):
        compile_ledger_flow(broken)


def test_cutoff_revision_and_unknown_ignored():
    result = run({
        'inbox/changes-a.csv': 'ticket,revision,effective,status,field,value\n'
                               'T1,2,2027-02-10,approved,owner,Ann\n'
                               'T1,9,2027-02-16,approved,owner,Future\n'
                               'T1,9,2027-02-10,draft,owner,Draft\n'
                               'T1,9,2027-02-10,rejected,owner,Rejected\n'
                               'T9,9,2027-02-10,approved,owner,Unknown\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['ready']['T1']['owner'] == 'Ann'
    assert output['ready']['T1']['source']['owner'] == 'inbox/changes-a.csv:2'


def test_clear_wins_without_fallback():
    result = run({
        'inbox/changes-a.txt': '# comment\nT1 | 2 | 2027-02-10 | approved | owner | CLEAR\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['held']['T1'] == {'reason': 'missing_required', 'fields': ['owner']}


def test_identical_tie_uses_first_file_and_line():
    result = run({
        'inbox/changes-b.csv': 'ticket,revision,effective,status,field,value\n'
                               'T1,3,2027-02-10,approved,owner,Ann\n',
        'inbox/changes-a.csv': 'ticket,revision,effective,status,field,value\n'
                               'T1,3,2027-02-10,approved,owner,Ann\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['ready']['T1']['owner'] == 'Ann'
    assert output['ready']['T1']['source']['owner'] == 'inbox/changes-a.csv:2'


def test_conflicting_tie_holds_ticket():
    result = run({
        'inbox/changes-a.csv': 'ticket,revision,effective,status,field,value\n'
                               'T1,3,2027-02-10,approved,owner,Ann\n',
        'inbox/changes-b.txt': '# comment\nT1 | 3 | 2027-02-10 | approved | owner | Bob\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['held']['T1'] == {'reason': 'conflicting_required', 'fields': ['owner']}


def test_partial_hold_keeps_ready_records_and_summary():
    result = run({
        'inbox/original-west.tsv': 'ticket\tsite\towner\tdue\tpriority\n'
                                  'T2\tHarbor\tBo\t2027-03-02\thigh\n',
        'inbox/changes-a.csv': 'ticket,revision,effective,status,field,value\n'
                               'T2,2,2027-02-10,approved,due,CLEAR\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['ready']['T1']['owner'] == 'Mia'
    assert output['held']['T2'] == {'reason': 'missing_required', 'fields': ['due']}
    assert output['summary'] == {'ready': 1, 'held': 1, 'by_queue': {'north': 1}}


def test_duplicate_original_is_whole_task_escalation():
    result = run({
        'inbox/original-west.tsv': 'ticket\tsite\towner\tdue\tpriority\n'
                                  'T1\tHarbor\tOther\t2027-03-02\thigh\n',
    })
    assert result['status'] == 'needs_review'
    assert result['reason'] == 'conflicting_required'
    assert result['writes'] == {}


def test_invalid_tie_break_is_rejected_at_compile():
    broken = copy.deepcopy(SPEC)
    broken['selection']['tie_break'] = ['timestamp']
    with pytest.raises(LedgerError):
        compile_ledger_flow(broken)
    broken['selection']['tie_break'] = ['path', 'path']
    with pytest.raises(LedgerError):
        compile_ledger_flow(broken)


def test_tie_break_order_controls_source_selection():
    changes = {
        'inbox/changes-a.txt': '# note\n# note\nT1 | 3 | 2027-02-10 | approved | owner | Ann\n',
        'inbox/changes-b.txt': 'T1 | 3 | 2027-02-10 | approved | owner | Ann\n',
    }
    by_path = copy.deepcopy(SPEC)
    by_line = copy.deepcopy(SPEC)
    by_line['selection']['tie_break'] = ['line', 'path']
    assert json.loads(run(changes, by_path)['writes']['dispatch.json'])[
        'ready']['T1']['source']['owner'] == 'inbox/changes-a.txt:3'
    assert json.loads(run(changes, by_line)['writes']['dispatch.json'])[
        'ready']['T1']['source']['owner'] == 'inbox/changes-b.txt:1'


def _policy_spec():
    spec = copy.deepcopy(SPEC)
    spec['inputs']['policy']['sha256'] = hashlib.sha256(
        BASE['policy.txt'].encode('utf-8')).hexdigest()
    return spec


def test_policy_digest_matches_and_is_traced():
    result = run({}, _policy_spec())
    assert result['status'] == 'completed'
    assert result['trace'][0] == {'step': 'policy', 'file': 'policy.txt',
                                  'sha256': _policy_spec()['inputs']['policy']['sha256'],
                                  'verified': True, 'revalidated': False}


def test_policy_missing_or_changed_stops_before_writes():
    spec = _policy_spec()
    payload = dict(BASE)
    payload.pop('policy.txt')
    with pytest.raises(PolicyRevalidationRequired):
        execute_ledger_flow(spec, payload)
    changed = {**BASE, 'policy.txt': 'changed policy\n'}
    with pytest.raises(PolicyRevalidationRequired):
        execute_ledger_flow(spec, changed)
    result = execute_ledger_flow(spec, changed, revalidate_policy=True)
    assert result['status'] == 'completed'
    assert result['trace'][0]['revalidated'] is True


def test_policy_digest_is_optional_for_old_artifacts():
    legacy = copy.deepcopy(SPEC)
    payload = dict(BASE)
    payload.pop('policy.txt')
    assert execute_ledger_flow(legacy, payload)['status'] == 'completed'


def test_unsupported_site_and_priority_fields():
    result = run({
        'inbox/changes-a.csv': 'ticket,revision,effective,status,field,value\n'
                               'T1,2,2027-02-10,approved,site,Unknown Hall\n'
                               'T1,2,2027-02-10,approved,priority,urgent\n',
    })
    output = json.loads(result['writes']['dispatch.json'])
    assert output['held']['T1'] == {'reason': 'unsupported_category',
                                    'fields': ['priority', 'queue']}
