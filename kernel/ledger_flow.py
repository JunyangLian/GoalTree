"""Compiled, declarative ledger flow.

The flow is data, not code.  A teacher model writes a small specification; this
module validates it and executes only the listed primitives.  Business rules
(statuses, cutoff, revision, tie-break, clear values, field maps, output
contract) come from the frozen specification.  No model-generated code runs.
"""
from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

OPERATIONS = ['load', 'filter', 'select', 'merge', 'normalize', 'validate', 'emit']
FORMATS = {'json', 'csv', 'tsv', 'pipe', 'text', 'auto'}
NORMALIZERS = {'trim', 'lower', 'date', 'alias'}
TIE_KEYS = {'path', 'line'}
TOP_KEYS = {'kind', 'version', 'operations', 'inputs', 'batch', 'queues',
            'originals', 'changes', 'normalize', 'selection', 'validation',
            'whole_task', 'output', 'provenance'}
SPEC_LIMIT = 12000


class LedgerError(RuntimeError):
    pass


class PolicyRevalidationRequired(LedgerError):
    """The frozen rule digest no longer matches the policy input.

    Raised before any write so a changed rule set cannot silently reuse a
    previously verified flow.  Call ``execute_ledger_flow(..., revalidate_policy=True)``
    to explicitly accept the current policy for this run.
    """


def _exact(value, keys, name):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise LedgerError('%s must contain exactly: %s' % (name, ', '.join(sorted(keys))))
    return value


def _text(value, name, limit=600):
    if not isinstance(value, str) or not value.strip():
        raise LedgerError('%s must be a non-empty string' % name)
    if len(value) > limit:
        raise LedgerError('%s exceeds %d characters' % (name, limit))
    return value.strip()


def _strings(value, name, limit=32):
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise LedgerError('%s must contain 1..%d items' % (name, limit))
    return [_text(item, name + ' item', 200) for item in value]


def _clear_values(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 16 or not all(
            isinstance(item, str) for item in value):
        raise LedgerError('selection.clear_values must contain 1..16 strings')
    return [item.strip().casefold() for item in value]


def _safe_glob(value):
    text = _text(value, 'glob', 200)
    path = Path(text)
    if path.is_absolute() or '..' in path.parts:
        raise LedgerError('glob must stay inside the workspace: %s' % text)
    return text


def _binding(value, name, formats, allow_sha=False):
    keys = {'glob', 'format'}
    if allow_sha:
        keys.add('sha256')
    if 'header' in (value or {}):
        keys.add('header')
    if not isinstance(value, dict) or not {'glob', 'format'} <= set(value) or set(value) - keys:
        raise LedgerError('%s contains unsupported keys: %s' % (
            name, ', '.join(sorted(set(value) - keys)) if isinstance(value, dict) else value))
    if value['format'] not in formats:
        raise LedgerError('%s has an unsupported format' % name)
    result = {'glob': _safe_glob(value['glob']), 'format': value['format']}
    if 'header' in value:
        result['header'] = bool(value['header'])
    if 'sha256' in value:
        if not isinstance(value['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['sha256']):
            raise LedgerError('%s.sha256 must be 64 lowercase hex characters' % name)
        result['sha256'] = value['sha256']
    return result


def compile_ledger_flow(spec):
    """Return a canonical executable spec or raise LedgerError."""
    if not isinstance(spec, dict):
        raise LedgerError('executable flow must be an object')
    unknown = set(spec) - TOP_KEYS
    if unknown:
        raise LedgerError('unknown executable keys: ' + ', '.join(sorted(unknown)))
    missing = TOP_KEYS - set(spec)
    if missing:
        raise LedgerError('missing executable keys: ' + ', '.join(sorted(missing)))
    if spec['kind'] != 'ledger' or spec['version'] != 1:
        raise LedgerError('unsupported executable kind/version')
    if spec['operations'] != OPERATIONS:
        raise LedgerError('operations must be exactly: ' + ', '.join(OPERATIONS))

    inputs = _exact(spec['inputs'], {'batch', 'queues', 'policy', 'originals', 'changes'},
                    'inputs')
    changes_base = {key: inputs['changes'][key] for key in ('glob', 'format')
                    if key in inputs['changes']}
    if 'header' in inputs['changes']:
        changes_base['header'] = inputs['changes']['header']
    result_inputs = {
        'batch': _binding(inputs['batch'], 'inputs.batch', {'json'}),
        'queues': _binding(inputs['queues'], 'inputs.queues', {'csv'}),
        'policy': _binding(inputs['policy'], 'inputs.policy', {'text'}, allow_sha=True),
        'originals': _binding(inputs['originals'], 'inputs.originals', {'tsv', 'csv'}),
        'changes': _binding(changes_base, 'inputs.changes', {'csv', 'tsv', 'pipe', 'auto'}),
    }
    if 'header' not in result_inputs['queues']:
        result_inputs['queues']['header'] = True
    if 'header' not in result_inputs['originals']:
        result_inputs['originals']['header'] = True
    changes_extra = set(inputs['changes']) - {'glob', 'format', 'header', 'pipe_columns',
                                              'comment_prefix'}
    if changes_extra:
        raise LedgerError('unknown changes keys: ' + ', '.join(sorted(changes_extra)))
    result_inputs['changes'].update({
        'pipe_columns': _strings(inputs['changes'].get('pipe_columns') or
                                 ['ticket', 'revision', 'effective', 'status', 'field', 'value'],
                                 'changes.pipe_columns', 16),
        'comment_prefix': _text(inputs['changes'].get('comment_prefix') or '#',
                                'changes.comment_prefix', 8),
    })

    batch = _exact(spec['batch'], {'value_field', 'cutoff_field'}, 'batch')
    queues = _exact(spec['queues'], {'alias_field', 'queue_field'}, 'queues')
    originals = _exact(spec['originals'], {'key_field', 'fields'}, 'originals')
    original_fields = _strings(originals['fields'], 'originals.fields', 32)
    changes = _exact(spec['changes'], {'key_field', 'revision_field', 'effective_field',
                                       'status_field', 'field_field', 'value_field',
                                       'approved'}, 'changes')
    normalize = spec['normalize']
    if not isinstance(normalize, dict) or not normalize:
        raise LedgerError('normalize must be a non-empty object')
    result_normalize = {}
    for field, rule in normalize.items():
        if field not in original_fields:
            raise LedgerError('normalize field is not an original field: %s' % field)
        if not isinstance(rule, dict) or rule.get('op') not in NORMALIZERS:
            raise LedgerError('unsupported normalizer for %s' % field)
        clean = {'op': rule['op']}
        if rule['op'] == 'date':
            clean['formats'] = _strings(rule.get('formats'), 'normalize.%s.formats' % field, 8)
            clean['invalid_reason'] = _text(rule.get('invalid_reason', 'missing_required'),
                                            'normalize.%s.invalid_reason' % field, 80)
        elif rule['op'] == 'alias':
            clean['unknown_reason'] = _text(rule.get('unknown_reason', 'unsupported_category'),
                                            'normalize.%s.unknown_reason' % field, 80)
            clean['output_field'] = _text(rule.get('output_field', field),
                                          'normalize.%s.output_field' % field, 80)
        elif rule['op'] == 'lower':
            clean['allowed'] = _strings(rule.get('allowed'), 'normalize.%s.allowed' % field, 32)
            clean['invalid_reason'] = _text(rule.get('invalid_reason', 'unsupported_category'),
                                            'normalize.%s.invalid_reason' % field, 80)
        result_normalize[field] = clean

    selection = _exact(spec['selection'], {'tie_break', 'clear_values'}, 'selection')
    tie_break = _strings(selection['tie_break'], 'selection.tie_break', 8)
    if len(tie_break) != len(set(tie_break)) or set(tie_break) != TIE_KEYS:
        raise LedgerError("selection.tie_break must list 'path' and 'line' exactly once each")
    validation = _exact(spec['validation'], {'required', 'precedence', 'conflict_reason',
                                              'missing_reason'}, 'validation')
    whole = _exact(spec['whole_task'], {'duplicate_original_key', 'reason'}, 'whole_task')
    output = _exact(spec['output'], {'path', 'batch_key', 'ready_key', 'held_key',
                                     'summary_key', 'fields', 'source', 'summary_fields'},
                    'output')
    output_path = _safe_glob(output['path'])
    if not output_path.endswith('.json'):
        raise LedgerError('output.path must end with .json')
    output_fields = _strings(output['fields'], 'output.fields', 32)
    if set(output_fields) != {rule.get('output_field', field)
                              for field, rule in result_normalize.items()}:
        raise LedgerError('output.fields must match normalized output fields')
    provenance = spec['provenance']
    if not isinstance(provenance, list) or not 1 <= len(provenance) <= 32:
        raise LedgerError('provenance must contain 1..32 items')
    clean_provenance = []
    for item in provenance:
        item = _exact(item, {'condition', 'rule'}, 'provenance item')
        clean_provenance.append({'condition': _text(item['condition'], 'provenance.condition', 600),
                                 'rule': _text(item['rule'], 'provenance.rule', 2000)})
    result = {
        'kind': 'ledger', 'version': 1, 'operations': list(OPERATIONS),
        'inputs': result_inputs,
        'batch': {'value_field': _text(batch['value_field'], 'batch.value_field', 80),
                  'cutoff_field': _text(batch['cutoff_field'], 'batch.cutoff_field', 80)},
        'queues': {'alias_field': _text(queues['alias_field'], 'queues.alias_field', 80),
                   'queue_field': _text(queues['queue_field'], 'queues.queue_field', 80)},
        'originals': {'key_field': _text(originals['key_field'], 'originals.key_field', 80),
                      'fields': original_fields},
        'changes': {
            'key_field': _text(changes['key_field'], 'changes.key_field', 80),
            'revision_field': _text(changes['revision_field'], 'changes.revision_field', 80),
            'effective_field': _text(changes['effective_field'], 'changes.effective_field', 80),
            'status_field': _text(changes['status_field'], 'changes.status_field', 80),
            'field_field': _text(changes['field_field'], 'changes.field_field', 80),
            'value_field': _text(changes['value_field'], 'changes.value_field', 80),
            'approved': [item.casefold() for item in
                         _strings(changes['approved'], 'changes.approved', 16)],
        },
        'normalize': result_normalize,
        'selection': {
            'tie_break': tie_break,
            'clear_values': _clear_values(selection['clear_values']),
        },
        'validation': {
            'required': _strings(validation['required'], 'validation.required', 32),
            'precedence': _strings(validation['precedence'], 'validation.precedence', 8),
            'conflict_reason': _text(validation['conflict_reason'], 'validation.conflict_reason', 80),
            'missing_reason': _text(validation['missing_reason'], 'validation.missing_reason', 80),
        },
        'whole_task': {
            'duplicate_original_key': _text(whole['duplicate_original_key'],
                                            'whole_task.duplicate_original_key', 80),
            'reason': _text(whole['reason'], 'whole_task.reason', 80),
        },
        'output': {
            'path': output_path,
            'batch_key': _text(output['batch_key'], 'output.batch_key', 80),
            'ready_key': _text(output['ready_key'], 'output.ready_key', 80),
            'held_key': _text(output['held_key'], 'output.held_key', 80),
            'summary_key': _text(output['summary_key'], 'output.summary_key', 80),
            'fields': output_fields,
            'source': bool(output['source']),
            'summary_fields': _strings(output['summary_fields'], 'output.summary_fields', 8),
        },
        'provenance': clean_provenance,
    }
    if set(result['validation']['required']) != set(output_fields):
        raise LedgerError('validation.required must match output.fields')
    if set(result['output']['summary_fields']) != {'ready', 'held', 'by_queue'}:
        raise LedgerError('output.summary_fields must be ready, held, by_queue')
    if not {'conflicting_required', 'missing_required', 'unsupported_category'} <= set(
            result['validation']['precedence']):
        raise LedgerError('validation.precedence must include the three hold reasons')
    if len(json.dumps(result, ensure_ascii=False)) > SPEC_LIMIT:
        raise LedgerError('executable flow exceeds the %d character budget' % SPEC_LIMIT)
    return result


# --------------------------------------------------------------------- runtime
def _parse_table(text, fmt, header, delimiter, columns, comment_prefix):
    rows = []
    if fmt in {'csv', 'tsv'}:
        stream = io.StringIO(text)
        reader = csv.reader(stream, delimiter=delimiter)
        names = None
        for line, values in enumerate(reader, 1):
            if not values or all(not item.strip() for item in values):
                continue
            if header and names is None:
                names = [item.strip() for item in values]
                continue
            if names is None:
                names = ['c%d' % index for index in range(len(values))]
            rows.append((line, {names[i]: values[i].strip() for i in range(min(len(names), len(values)))}))
        return rows
    for line, value in enumerate(str(text).splitlines(), 1):
        if not value.strip() or value.startswith(comment_prefix):
            continue
        parts = [item.strip() for item in value.split('|')]
        row = {columns[index]: parts[index] for index in range(min(len(columns), len(parts)))}
        rows.append((line, row))
    return rows


def _match(inputs, pattern):
    return sorted(name for name in inputs if fnmatch.fnmatch(name, pattern))


def _value(table, key):
    return str(table.get(key, '')).strip()


def _parse_date(value, formats):
    aliases = {'YYYY-MM-DD': '%Y-%m-%d', 'DD Mon YYYY': '%d %b %Y', 'ISO': '%Y-%m-%d'}
    for fmt in formats:
        fmt = aliases.get(fmt, fmt)
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return ''


def _compare(spec, field, value):
    rule = spec['normalize'].get(field, {'op': 'trim'})
    value = str(value).strip()
    if rule['op'] == 'date':
        return _parse_date(value, rule.get('formats', []))
    if rule['op'] in {'lower', 'alias'}:
        return value.casefold()
    return value


def _validate_value(spec, queues, field, value):
    rule = spec['normalize'].get(field, {'op': 'trim'})
    value = str(value).strip()
    if not value or value.casefold() in {item.casefold() for item in spec['selection']['clear_values']}:
        return '', spec['validation']['missing_reason'], rule.get('output_field', field)
    if rule['op'] == 'alias':
        queue = queues.get(value.casefold())
        if not queue:
            return '', rule.get('unknown_reason', 'unsupported_category'), rule.get('output_field', field)
        return queue, '', rule.get('output_field', field)
    if rule['op'] == 'lower':
        value = value.casefold()
        if value not in {item.casefold() for item in rule.get('allowed', [])}:
            return '', rule.get('invalid_reason', 'unsupported_category'), rule.get('output_field', field)
        return value, '', rule.get('output_field', field)
    if rule['op'] == 'date':
        normalized = _parse_date(value, rule.get('formats', []))
        if not normalized:
            return '', rule.get('invalid_reason', 'missing_required'), rule.get('output_field', field)
        return normalized, '', rule.get('output_field', field)
    return value, '', rule.get('output_field', field)


def _source(path, line):
    return '%s:%d' % (path, line)


def _validate_output(output, spec, inputs):
    output = _exact(output, {spec['output']['batch_key'], spec['output']['ready_key'],
                             spec['output']['held_key'], spec['output']['summary_key']},
                    'ledger output')
    ready = output[spec['output']['ready_key']]
    held = output[spec['output']['held_key']]
    summary = output[spec['output']['summary_key']]
    fields = spec['output']['fields']
    for ticket, record in ready.items():
        if set(record) != set(fields) | {'source'}:
            raise LedgerError('emit: ready record %s has the wrong fields' % ticket)
        if set(record['source']) != set(fields):
            raise LedgerError('emit: source record %s has the wrong fields' % ticket)
        for name, value in record.items():
            if name != 'source' and not str(value).strip():
                raise LedgerError('emit: ready record %s has an empty field' % ticket)
    for ticket, record in held.items():
        _exact(record, {'reason', 'fields'}, 'held record')
        if record['reason'] not in {'conflicting_required', 'missing_required', 'unsupported_category'}:
            raise LedgerError('emit: held record %s has an unknown reason' % ticket)
        if record['fields'] != sorted(record['fields']) or not record['fields']:
            raise LedgerError('emit: held record %s has invalid fields' % ticket)
    counts = Counter(record['queue'] for record in ready.values())
    expected_summary = {'ready': len(ready), 'held': len(held), 'by_queue': dict(counts)}
    if summary != expected_summary:
        raise LedgerError('emit: summary does not match ready/held records')
    for ticket, record in ready.items():
        for name, ref in record['source'].items():
            if not isinstance(ref, str) or ':' not in ref:
                raise LedgerError('emit: source ref is malformed for %s/%s' % (ticket, name))
            path, _, line = ref.rpartition(':')
            if path not in inputs or not line.isdigit():
                raise LedgerError('emit: source ref does not point at an input')
            if int(line) < 1 or int(line) > len(str(inputs[path]).splitlines()):
                raise LedgerError('emit: source line is outside the input')


def execute_ledger_flow(spec, inputs, *, revalidate_policy=False):
    """Execute a compiled ledger flow and return status/writes/trace."""
    spec = compile_ledger_flow(spec)
    trace = []
    inputs = {name: str(value) for name, value in inputs.items()}

    frozen_digest = spec['inputs']['policy'].get('sha256')
    if frozen_digest:
        policy_files = _match(inputs, spec['inputs']['policy']['glob'])
        if len(policy_files) != 1:
            raise PolicyRevalidationRequired(
                'policy input is missing or ambiguous for %s' % spec['inputs']['policy']['glob'])
        current_digest = hashlib.sha256(
            inputs[policy_files[0]].encode('utf-8')).hexdigest()
        if current_digest != frozen_digest and not revalidate_policy:
            raise PolicyRevalidationRequired(
                'policy %s changed: frozen sha256 %s, current %s; revalidate the rule '
                'version before writing' % (policy_files[0], frozen_digest, current_digest))
        trace.append({'step': 'policy', 'file': policy_files[0],
                      'sha256': current_digest,
                      'verified': current_digest == frozen_digest,
                      'revalidated': current_digest != frozen_digest and revalidate_policy})

    batch_files = _match(inputs, spec['inputs']['batch']['glob'])
    queue_files = _match(inputs, spec['inputs']['queues']['glob'])
    original_files = _match(inputs, spec['inputs']['originals']['glob'])
    change_files = _match(inputs, spec['inputs']['changes']['glob'])
    if len(batch_files) != 1 or len(queue_files) != 1 or not original_files:
        raise LedgerError('load: required input binding is missing or ambiguous')
    batch = json.loads(inputs[batch_files[0]])
    queues = {}
    for _, row in _parse_table(inputs[queue_files[0]], 'csv', True, ',', [], '#'):
        alias = _value(row, spec['queues']['alias_field'])
        queue = _value(row, spec['queues']['queue_field'])
        if alias and queue:
            queues[alias.casefold()] = queue
    trace.append({'step': 'load', 'batch': batch.get(spec['batch']['value_field']),
                  'cutoff': batch.get(spec['batch']['cutoff_field']),
                  'originals': original_files, 'changes': change_files,
                  'queues': len(queues)})

    originals = {}
    duplicate = None
    for path in original_files:
        for line, row in _parse_table(inputs[path], 'tsv', True, '\t', [], '#'):
            ticket = _value(row, spec['originals']['key_field'])
            if not ticket:
                continue
            if ticket in originals:
                duplicate = (ticket, originals[ticket]['_path'], originals[ticket]['_line'], path, line)
                break
            originals[ticket] = {**row, '_path': path, '_line': line}
        if duplicate:
            break
    if duplicate:
        trace.append({'step': 'validate', 'status': 'needs_review',
                      'reason': spec['whole_task']['reason'],
                      'duplicate': list(duplicate)})
        return {'status': 'needs_review', 'reason': spec['whole_task']['reason'],
                'writes': {}, 'trace': trace}

    cutoff = str(batch.get(spec['batch']['cutoff_field'], ''))
    changes = []
    for path in change_files:
        fmt = spec['inputs']['changes']['format']
        if fmt == 'auto':
            fmt = 'csv' if path.lower().endswith('.csv') else 'tsv' if path.lower().endswith('.tsv') else 'pipe'
        delimiter = ',' if fmt == 'csv' else '\t'
        for line, row in _parse_table(inputs[path], fmt, True, delimiter,
                                      spec['inputs']['changes']['pipe_columns'],
                                      spec['inputs']['changes']['comment_prefix']):
            key = _value(row, spec['changes']['key_field'])
            status = _value(row, spec['changes']['status_field']).casefold()
            effective = _value(row, spec['changes']['effective_field'])
            if key not in originals or status not in spec['changes']['approved']:
                continue
            if effective and cutoff and effective > cutoff:
                continue
            field = _value(row, spec['changes']['field_field'])
            if field not in spec['originals']['fields']:
                continue
            try:
                revision = int(_value(row, spec['changes']['revision_field']))
            except ValueError:
                continue
            changes.append({'ticket': key, 'field': field, 'revision': revision,
                            'value': _value(row, spec['changes']['value_field']),
                            'path': path, 'line': line})
    trace.append({'step': 'filter', 'changes': len(changes), 'cutoff': cutoff})

    grouped = defaultdict(list)
    for change in changes:
        grouped[(change['ticket'], change['field'])].append(change)
    selected = {}
    conflicts = defaultdict(list)
    for (ticket, field), rows in grouped.items():
        highest = max(row['revision'] for row in rows)
        winners = [row for row in rows if row['revision'] == highest]
        normalized = {_compare(spec, field, row['value']) for row in winners}
        if len(normalized) > 1:
            conflicts[ticket].append(spec['normalize'][field].get('output_field', field))
            continue
        winner = sorted(winners, key=lambda row: tuple(row[key] for key in
                                                       spec['selection']['tie_break']))[0]
        selected[(ticket, field)] = winner
    trace.append({'step': 'select', 'selected': len(selected),
                  'conflicts': {key: sorted(value) for key, value in conflicts.items()}})

    merged = {}
    for ticket, original in originals.items():
        merged[ticket] = {}
        for field in spec['originals']['fields']:
            winner = selected.get((ticket, field))
            if winner:
                merged[ticket][field] = {'value': winner['value'],
                                         'path': winner['path'], 'line': winner['line']}
            else:
                merged[ticket][field] = {'value': original.get(field, ''),
                                         'path': original['_path'], 'line': original['_line']}
    trace.append({'step': 'merge', 'tickets': len(merged)})

    ready, held = {}, {}
    for ticket, fields in merged.items():
        problem = {reason: [] for reason in spec['validation']['precedence']}
        values, sources = {}, {}
        for field, item in fields.items():
            output_field = spec['normalize'][field].get('output_field', field)
            value, reason, _ = _validate_value(spec, queues, field, item['value'])
            if reason:
                problem.setdefault(reason, []).append(output_field)
            else:
                values[output_field] = value
                sources[output_field] = _source(item['path'], item['line'])
        for field in conflicts.get(ticket, []):
            problem[spec['validation']['conflict_reason']].append(field)
        reason = next((item for item in spec['validation']['precedence'] if problem.get(item)), '')
        if reason:
            held[ticket] = {'reason': reason, 'fields': sorted(set(problem[reason]))}
        else:
            record = {field: values[field] for field in spec['output']['fields']}
            if spec['output']['source']:
                record['source'] = {field: sources[field] for field in spec['output']['fields']}
            ready[ticket] = record
    trace.append({'step': 'validate', 'ready': len(ready), 'held': len(held)})

    output = {
        spec['output']['batch_key']: batch.get(spec['batch']['value_field']),
        spec['output']['ready_key']: ready,
        spec['output']['held_key']: held,
        spec['output']['summary_key']: {
            'ready': len(ready), 'held': len(held),
            'by_queue': dict(Counter(record['queue'] for record in ready.values())),
        },
    }
    _validate_output(output, spec, inputs)
    trace.append({'step': 'emit', 'ready': len(ready), 'held': len(held)})
    return {'status': 'completed',
            'writes': {spec['output']['path']: json.dumps(output, ensure_ascii=False)},
            'trace': trace}
