"""Apply batch quality rules and delegate eligible inspection notes."""

from copy import deepcopy
import hashlib
import json
import re


FAMILY = 'lot_quality_disposition'
FILE_KEYS = {'policy', 'specs', 'lots'}
OUTPUTS = ('quality_report.json', 'release_list.json')
NOTE_OUTCOMES = {'verified', 'confirmed_damage', 'inspection_unclear'}


class QualityFlowError(ValueError):
    pass


def policy_digest(policy):
    return hashlib.sha256(policy.encode('utf-8')).hexdigest()


def compile_quality_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {'kind', 'version', 'policy_sha256', 'files'}
            or spec['kind'] != FAMILY or type(spec['version']) is not int or spec['version'] != 1
            or not isinstance(spec['policy_sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', spec['policy_sha256'])):
        raise QualityFlowError('invalid quality workflow')
    files = spec['files']
    if (not isinstance(files, dict) or files.keys() != FILE_KEYS
            or not all(isinstance(path, str) and re.fullmatch(r'[A-Za-z0-9_-]+\.(?:json|txt)', path)
                       and path.casefold() not in OUTPUTS for path in files.values())
            or len({path.casefold() for path in files.values()}) != len(files)):
        raise QualityFlowError('invalid quality input bindings')
    return deepcopy(spec)


def unique_keys(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise QualityFlowError(f'duplicate input key: {name}')
        result[name] = value
    return result


def identifier(value):
    return isinstance(value, str) and bool(value.strip())


def read_batch(spec, inputs):
    files = spec['files']
    policy = inputs.get(files['policy'])
    if not isinstance(policy, str) or policy_digest(policy) != spec['policy_sha256']:
        raise QualityFlowError('quality policy changed or is unavailable')
    try:
        specs = json.loads(inputs[files['specs']], object_pairs_hook=unique_keys)
        lots = json.loads(inputs[files['lots']], object_pairs_hook=unique_keys)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise QualityFlowError('invalid quality inputs') from exc
    if not isinstance(specs, dict) or not isinstance(lots, dict):
        raise QualityFlowError('invalid quality batch schema')
    for sku, current in specs.items():
        if (not identifier(sku) or not isinstance(current, dict)
                or current.keys() != {'min', 'max', 'min_samples', 'revision'}
                or not all(type(current[key]) is int for key in ('min', 'max', 'min_samples'))
                or current['min'] > current['max'] or current['min_samples'] < 0
                or not identifier(current['revision'])):
            raise QualityFlowError(f'invalid specification for {sku}')
    for lot_id, lot in lots.items():
        if (not identifier(lot_id) or not isinstance(lot, dict)
                or lot.keys() != {'sku', 'revision', 'inspection_note', 'samples'}
                or not identifier(lot['sku']) or not identifier(lot['revision'])
                or not isinstance(lot['inspection_note'], str) or not isinstance(lot['samples'], list)):
            raise QualityFlowError(f'invalid lot {lot_id}')
        for sample in lot['samples']:
            if (not isinstance(sample, dict) or sample.keys() != {'id', 'reading', 'calibrated'}
                    or not identifier(sample['id']) or type(sample['reading']) is not int
                    or type(sample['calibrated']) is not bool):
                raise QualityFlowError(f'invalid sample for {lot_id}')
    return specs, lots


def note_outcome(reply, note):
    if not isinstance(reply, dict) or reply.keys() != {'outcome', 'quote'}:
        return None
    outcome, quote = reply['outcome'], reply['quote']
    if not isinstance(outcome, str) or outcome not in NOTE_OUTCOMES or not isinstance(quote, str):
        return None
    if outcome == 'inspection_unclear' and not quote:
        return outcome
    return outcome if quote.strip() and quote in note else None


def structural_reason(lot, current, calibrated):
    if current is None or lot['revision'] != current['revision']:
        return 'spec_revision_mismatch'
    sample_ids = [sample['id'] for sample in lot['samples']]
    if len(set(sample_ids)) != len(sample_ids):
        return 'duplicate_sample'
    if any(not current['min'] <= sample['reading'] <= current['max'] for sample in calibrated):
        return 'out_of_range'
    if len(calibrated) < current['min_samples']:
        return 'insufficient_samples'
    return None


def execute_quality_flow(spec, inputs, output_paths, *, worker=None, teacher=None):
    if not set(OUTPUTS) <= set(output_paths):
        raise QualityFlowError('quality outputs exceed the file contract')
    specs, lots = read_batch(spec, inputs)
    report, eligible, trace = {}, [], []
    for lot_id, lot in sorted(lots.items()):
        calibrated = [sample for sample in lot['samples'] if sample['calibrated']]
        reason = structural_reason(lot, specs.get(lot['sku']), calibrated)
        note = lot['inspection_note']
        decision = {'lot': lot_id, 'stage': 'structural' if reason else 'no_note'}
        if reason is None and note.strip():
            decision['stage'] = 'inspection_note'
            opinion = note_outcome(worker(lot_id, note), note) if worker else None
            if worker:
                decision['worker_outcome'] = opinion
            if teacher and opinion != 'confirmed_damage':
                opinion = note_outcome(teacher(lot_id, note), note)
                decision['teacher_outcome'] = opinion
            reason = opinion or 'inspection_unclear'
        reason = reason or 'verified'
        disposition = {'verified': 'released', 'out_of_range': 'rejected'}.get(reason, 'held')
        report[lot_id] = {'disposition': disposition, 'reason': reason,
                          'usable_samples': sorted({sample['id'] for sample in calibrated})}
        if disposition == 'released':
            eligible.append(lot_id)
        trace.append({**decision, **report[lot_id]})
    return {'status': 'completed', 'writes': {
        OUTPUTS[0]: json.dumps({'lots': report}, ensure_ascii=False),
        OUTPUTS[1]: json.dumps({'eligible': eligible}, ensure_ascii=False),
    }}, trace
