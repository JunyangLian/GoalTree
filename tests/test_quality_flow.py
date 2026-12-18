import json

import pytest

from kernel.quality_flow import (FAMILY, OUTPUTS, QualityFlowError, compile_quality_flow,
                               execute_quality_flow, policy_digest)
from kernel.repeatable import RepeatableRunner


def lot(*readings, note='Check the package.', revision='R2'):
    return {'sku': 'gear', 'revision': revision, 'inspection_note': note,
            'samples': [{'id': name, 'reading': value, 'calibrated': calibrated}
                        for name, value, calibrated in readings]}


def batch(lots):
    spec = compile_quality_flow({
        'kind': FAMILY, 'version': 1, 'policy_sha256': policy_digest('quality policy'),
        'files': {'policy': 'policy.txt', 'specs': 'specs.json', 'lots': 'lots.json'},
    })
    return spec, {
        'policy.txt': 'quality policy',
        'specs.json': json.dumps({'gear': {'revision': 'R2', 'min': 40, 'max': 60, 'min_samples': 2}}),
        'lots.json': json.dumps(lots),
    }


def unexpected_judgment(*args):
    pytest.fail(f'Unexpected inspection call: {args}')


def test_hard_guards_apply_in_order_without_any_model_judgment():
    spec, inputs = batch({
        'A': lot(('a', 39, True), ('a', 61, False), revision='R1'),
        'B': lot(('a', 39, True), ('a', 61, False)),
        'C': lot(('a', 39, True), ('b', 60, False)),
        'D': lot(('a', 40, True), ('b', 61, False)),
        'E': lot(('b', 60, True), ('a', 40, True), ('c', 999, False), note=''),
    })
    reply, trace = execute_quality_flow(spec, inputs, OUTPUTS, worker=unexpected_judgment,
                                        teacher=unexpected_judgment)
    assert json.loads(reply['writes']['release_list.json']) == {'eligible': ['E']}
    assert [(item['lot'], item['disposition'], item['reason'], item['usable_samples']) for item in trace] == [
        ('A', 'held', 'spec_revision_mismatch', ['a']),
        ('B', 'held', 'duplicate_sample', ['a']),
        ('C', 'rejected', 'out_of_range', ['a']),
        ('D', 'held', 'insufficient_samples', ['a']),
        ('E', 'released', 'verified', ['a', 'b']),
    ]


def test_independent_teacher_can_stop_an_incorrect_qwen_release():
    note = 'Outer carton is fine. The inner seal has broken.'
    spec, inputs = batch({'A': lot(('a', 45, True), ('b', 55, True), note=note)})
    calls = []

    def worker(lot_id, text):
        calls.append(('worker', lot_id, text))
        return {'outcome': 'verified', 'quote': 'Outer carton is fine.'}

    def teacher(lot_id, text):
        calls.append(('teacher', lot_id, text))
        return {'outcome': 'confirmed_damage', 'quote': 'The inner seal has broken.'}

    reply, trace = execute_quality_flow(spec, inputs, OUTPUTS, worker=worker, teacher=teacher)
    assert json.loads(reply['writes']['release_list.json']) == {'eligible': []}
    assert trace[0]['worker_outcome'] == 'verified'
    assert trace[0]['teacher_outcome'] == 'confirmed_damage'
    assert calls == [('worker', 'A', note), ('teacher', 'A', note)]


def test_missing_or_unverifiable_note_evidence_leaves_lot_on_hold():
    spec, inputs = batch({'A': lot(('a', 45, True), ('b', 55, True))})

    def worker(lot_id, note):
        return {'outcome': 'verified', 'quote': 'The seal was checked and is intact.'}

    for assessor in (None, worker):
        reply, trace = execute_quality_flow(spec, inputs, OUTPUTS, worker=assessor)
        assert json.loads(reply['writes']['release_list.json']) == {'eligible': []}
        assert trace[0]['reason'] == 'inspection_unclear'


@pytest.mark.parametrize('fault', ['policy', 'batch', 'outputs'])
def test_invalid_batch_never_invokes_models(fault):
    spec, inputs = batch({'A': lot(('a', 45, True), ('b', 55, True))})
    outputs = OUTPUTS
    if fault == 'policy':
        inputs['policy.txt'] = 'changed'
    elif fault == 'batch':
        inputs['lots.json'] = '{"X":{},"X":{}}'
    else:
        outputs = OUTPUTS[:1]
    with pytest.raises(QualityFlowError):
        execute_quality_flow(spec, inputs, outputs, worker=unexpected_judgment)


def test_only_teacher_can_retry_a_note_within_its_wait_limit():
    class Model:
        model = 'test-model'
        timeout = 120
        max_transport_attempts = 3

        def __init__(self):
            self.settings = []

        def complete(self, prompt, limit):
            self.settings.append((self.timeout, self.max_transport_attempts))
            return '{"outcome":"verified","quote":"Inner seal intact."}'

    teacher, worker = Model(), Model()
    spec, inputs = batch({'A': lot(('a', 45, True), ('b', 55, True), note='Inner seal intact.')})
    workflow = {'executable': spec, 'outputs': OUTPUTS}
    runner = RepeatableRunner(teacher, worker)
    result = runner.execute_quality_contract(workflow, inputs, OUTPUTS)
    assert json.loads(result['writes']['release_list.json']) == {'eligible': ['A']}
    assert worker.settings == [(20, 1)]
    assert teacher.settings == [(20, 2)]
    assert worker.timeout == teacher.timeout == 120
