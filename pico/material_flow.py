"""Compiled, declarative material-archive flow.

The deterministic work (index parsing, content digest, duplicate detection,
safe names, copies, manifest and provenance) is executed here.  Only materials
whose body does not decide one allowed category are handed to an injected
judge; a second injected callback can take pre-defined escalations.  Neither
callback may write files: the engine re-validates every returned category and
evidence quote against the source before it materialises anything.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from pathlib import Path

from .ledger_flow import _match, _parse_table

TOP_KEYS = {'kind', 'version', 'inputs', 'index', 'archive', 'manifest',
            'category_order', 'categories', 'held', 'dedupe', 'semantic',
            'provenance'}
SPEC_LIMIT = 12000


class MaterialError(RuntimeError):
    pass


def _exact(value, keys, name):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise MaterialError('%s must contain exactly: %s' % (name, ', '.join(sorted(keys))))
    return value


def _text(value, name, limit=600):
    if not isinstance(value, str) or not value.strip():
        raise MaterialError('%s must be a non-empty string' % name)
    if len(value) > limit:
        raise MaterialError('%s exceeds %d characters' % (name, limit))
    return value.strip()


def _strings(value, name, low=1, high=32, limit=200):
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise MaterialError('%s must contain %d..%d items' % (name, low, high))
    return [_text(item, name + ' item', limit) for item in value]


def _safe_glob(value):
    text = _text(value, 'glob', 200)
    path = Path(text)
    if path.is_absolute() or '..' in path.parts:
        raise MaterialError('glob must stay inside the workspace: %s' % text)
    return text


def _binding(value, name, formats, header=False):
    keys = {'glob', 'format'} | ({'header'} if header else set())
    if not isinstance(value, dict) or not {'glob', 'format'} <= set(value) or set(value) - keys:
        raise MaterialError('%s contains unsupported keys' % name)
    if value['format'] not in formats:
        raise MaterialError('%s has an unsupported format' % name)
    result = {'glob': _safe_glob(value['glob']), 'format': value['format']}
    if header:
        result['header'] = bool(value.get('header', True))
    return result


def _alternatives(value, name):
    text = _text(value, name, 200)
    parts = [part.strip() for part in text.split('|')]
    if not parts or any(not part for part in parts):
        raise MaterialError('%s must separate alternatives with a non-empty |' % name)
    return '|'.join(parts)


def compile_material_flow(spec):
    """Return a canonical executable spec or raise MaterialError."""
    if not isinstance(spec, dict):
        raise MaterialError('executable flow must be an object')
    unknown = set(spec) - TOP_KEYS
    if unknown:
        raise MaterialError('unknown executable keys: ' + ', '.join(sorted(unknown)))
    missing = TOP_KEYS - set(spec)
    if missing:
        raise MaterialError('missing executable keys: ' + ', '.join(sorted(missing)))
    if spec['kind'] != 'material_archive' or spec['version'] != 1:
        raise MaterialError('unsupported executable kind/version')

    inputs = _exact(spec['inputs'], {'index', 'materials'}, 'inputs')
    result_inputs = {
        'index': _binding(inputs['index'], 'inputs.index', {'tsv', 'csv'}, header=True),
        'materials': _binding(inputs['materials'], 'inputs.materials', {'text'}),
    }
    index = _exact(spec['index'], {'source_field', 'title_field', 'label_field',
                                   'batch_field'}, 'index')
    archive = _exact(spec['archive'], {'root', 'extension'}, 'archive')
    manifest = _exact(spec['manifest'], {'path', 'batch_key', 'entries_key',
                                         'summary_key'}, 'manifest')
    manifest_path = _safe_glob(manifest['path'])
    if not manifest_path.endswith('.json'):
        raise MaterialError('manifest.path must end with .json')

    order = _strings(spec['category_order'], 'category_order', 1, 16, 80)
    if len(order) != len(set(order)):
        raise MaterialError('category_order must not repeat categories')
    categories = spec['categories']
    if not isinstance(categories, dict) or set(categories) != set(order):
        raise MaterialError('categories must match category_order exactly')
    clean_categories = {}
    for cid in order:
        rule = categories[cid]
        if not isinstance(rule, dict):
            raise MaterialError('category %s must be an object' % cid)
        allowed = {'description', 'label_aliases', 'require', 'forbid'}
        if set(rule) - allowed or not {'description', 'require'} <= set(rule):
            raise MaterialError('category %s needs description and require' % cid)
        clean_categories[cid] = {
            'description': _text(rule['description'], 'category.%s.description' % cid, 400),
            'label_aliases': _strings(rule.get('label_aliases') or [], 'category.%s.label_aliases'
                                      % cid, 0, 16, 80),
            'require': [_alternatives(item, 'category.%s.require' % cid)
                        for item in _strings(rule['require'], 'category.%s.require' % cid, 1, 4, 200)],
            'forbid': [_alternatives(item, 'category.%s.forbid' % cid)
                       for item in (rule.get('forbid') or [])],
        }
    held = _exact(spec['held'], {'insufficient_reason', 'conflict_reason',
                                 'evidence_invalid_reason'}, 'held')
    dedupe = _exact(spec['dedupe'], {'mode', 'keep'}, 'dedupe')
    if dedupe != {'mode': 'sha256', 'keep': 'first'}:
        raise MaterialError('dedupe must be sha256/first')
    semantic = _exact(spec['semantic'], {'max_body_chars'}, 'semantic')
    try:
        max_body = int(semantic['max_body_chars'])
    except (TypeError, ValueError):
        raise MaterialError('semantic.max_body_chars must be an integer')
    if not 200 <= max_body <= 4000:
        raise MaterialError('semantic.max_body_chars must be 200..4000')

    provenance = spec['provenance']
    if not isinstance(provenance, list) or not 1 <= len(provenance) <= 32:
        raise MaterialError('provenance must contain 1..32 items')
    clean_provenance = []
    for item in provenance:
        item = _exact(item, {'condition', 'rule'}, 'provenance item')
        clean_provenance.append({
            'condition': _text(item['condition'], 'provenance.condition', 600),
            'rule': _text(item['rule'], 'provenance.rule', 2000)})

    result = {
        'kind': 'material_archive', 'version': 1,
        'inputs': result_inputs,
        'index': {
            'source_field': _text(index['source_field'], 'index.source_field', 80),
            'title_field': _text(index['title_field'], 'index.title_field', 80),
            'label_field': _text(index['label_field'], 'index.label_field', 80),
            'batch_field': _text(index['batch_field'], 'index.batch_field', 80),
        },
        'archive': {
            'root': _safe_glob(archive['root']),
            'extension': _text(archive['extension'], 'archive.extension', 16),
        },
        'manifest': {
            'path': manifest_path,
            'batch_key': _text(manifest['batch_key'], 'manifest.batch_key', 80),
            'entries_key': _text(manifest['entries_key'], 'manifest.entries_key', 80),
            'summary_key': _text(manifest['summary_key'], 'manifest.summary_key', 80),
        },
        'category_order': order,
        'categories': clean_categories,
        'held': {
            'insufficient_reason': _text(held['insufficient_reason'],
                                         'held.insufficient_reason', 80),
            'conflict_reason': _text(held['conflict_reason'], 'held.conflict_reason', 80),
            'evidence_invalid_reason': _text(held['evidence_invalid_reason'],
                                             'held.evidence_invalid_reason', 80),
        },
        'dedupe': {'mode': 'sha256', 'keep': 'first'},
        'semantic': {'max_body_chars': max_body},
        'provenance': clean_provenance,
    }
    if len(json.dumps(result, ensure_ascii=False)) > SPEC_LIMIT:
        raise MaterialError('executable flow exceeds the %d character budget' % SPEC_LIMIT)
    return result


# --------------------------------------------------------------------- runtime
def _norm(value):
    return re.sub(r'\s+', ' ', str(value)).strip().casefold()


def _line_of(body, quote):
    target = _norm(quote)
    if not target:
        return 0
    for number, line in enumerate(str(body).splitlines(), 1):
        if target in _norm(line):
            return number
    return 0


def _quote_in(body, quote):
    target = _norm(quote)
    return bool(target) and target in _norm(body)


def _safe_stem(source, extension):
    name = str(source).rsplit('/', 1)[-1]
    stem = name.rsplit('.', 1)[0] if '.' in name else name
    clean = re.sub(r'[^a-z0-9]+', '-', stem.lower()).strip('-')
    return (clean or 'material') + extension


def _label_category(spec, label):
    folded = str(label).strip().casefold()
    for cid in spec['category_order']:
        if folded in {alias.casefold() for alias in spec['categories'][cid]['label_aliases']}:
            return cid
    return ''


SECOND_CLUE_TERMS = {
    'receipts': ['收到', '附件', '签收', '清单', '合同', '报价', '发票'],
    'meeting_minutes': ['会议', '与会', '参会', '讨论', '意见', '决定', '结论', '议题'],
    'agenda': ['议题', '议程', '安排', '日程', '时间', '日期', '讨论', '事项', '话题'],
    'reports': ['检查', '巡检', '调查', '发现', '结果', '结论', '偏差', '问题'],
    'memos': ['负责', '跟进', '行动', '待办', '完成', '提交', '安排', '进展'],
}
DATE_PATTERN = re.compile(
    r'\d{4}[-/年]\d{1,2}[-/月]\d{1,2}|\d{1,2}月\d{1,2}日|\b\d{1,2}:\d{2}\b')


def _second_trigger(spec, body, first_reason):
    """Body-only trigger for one targeted second judgment.

    Pure placeholders and missing content have at most one generic clue and no
    date, so they do not qualify.  Two distinct manual clue groups, or a date
    plus one clue group, are enough to ask the same model to check the first
    hold against the category requirements.
    """
    if first_reason != spec['held']['insufficient_reason']:
        return ''
    text = str(body)
    hits = []
    for cid in spec['category_order']:
        found = [term for term in SECOND_CLUE_TERMS.get(cid, []) if term in text]
        if found:
            hits.append(cid + ':' + '/'.join(found[:3]))
    dated = bool(DATE_PATTERN.search(text))
    if len(hits) >= 2 or (dated and hits):
        return ';'.join(hits) + (';date' if dated else '')
    return ''


def _category_matches(spec, body):
    folded = str(body).casefold()
    matched = []
    for cid in spec['category_order']:
        rule = spec['categories'][cid]
        if any(alt.casefold() in folded for alt in rule['forbid']):
            continue
        if all(any(alt.strip().casefold() in folded for alt in group.split('|'))
               for group in rule['require']):
            matched.append(cid)
    return matched


def _body_evidence(spec, cid, body):
    for group in spec['categories'][cid]['require']:
        for line_number, line in enumerate(str(body).splitlines(), 1):
            if any(alt.strip().casefold() in line.casefold() for alt in group.split('|')):
                return line.strip(), line_number
    return '', 0


def _parse_index(spec, inputs):
    files = _match(inputs, spec['inputs']['index']['glob'])
    if len(files) != 1:
        raise MaterialError('load: index input is missing or ambiguous')
    fmt = spec['inputs']['index']['format']
    delimiter = '\t' if fmt == 'tsv' else ','
    rows = _parse_table(inputs[files[0]], fmt, spec['inputs']['index']['header'],
                        delimiter, [], '#')
    entries = []
    seen = set()
    for line, row in rows:
        source = str(row.get(spec['index']['source_field'], '')).strip()
        if not source:
            raise MaterialError('index line %d has no source' % line)
        if source in seen:
            raise MaterialError('index repeats source %s' % source)
        seen.add(source)
        if source not in inputs:
            raise MaterialError('index references a missing material: %s' % source)
        entries.append({
            'source': source,
            'title': str(row.get(spec['index']['title_field'], '')).strip(),
            'label': str(row.get(spec['index']['label_field'], '')).strip(),
            'batch': str(row.get(spec['index']['batch_field'], '')).strip(),
            'body': inputs[source],
            'sha256': hashlib.sha256(inputs[source].encode('utf-8')).hexdigest(),
        })
    if not entries:
        raise MaterialError('index has no material rows')
    return entries


def _validate_decision(spec, body, response):
    """Return (category, evidence, line) or (reason, detail)."""
    if not isinstance(response, dict):
        return spec['held']['evidence_invalid_reason'], 'judge did not return an object'
    if response.get('needs_review'):
        reason = str(response.get('reason') or spec['held']['insufficient_reason'])
        if reason not in set(spec['held'].values()):
            reason = spec['held']['insufficient_reason']
        return reason, 'judge requested review: ' + reason
    category = str(response.get('category') or '').strip()
    evidence = str(response.get('evidence') or '').strip()
    if category not in spec['categories']:
        return spec['held']['evidence_invalid_reason'], 'category is not allowed: ' + category
    if not evidence:
        return spec['held']['evidence_invalid_reason'], 'evidence is empty'
    if not _quote_in(body, evidence):
        return spec['held']['evidence_invalid_reason'], 'evidence is not in the source'
    return category, evidence, _line_of(body, evidence)


def _material_context(spec, entry):
    return {
        'source': entry['source'],
        'title': entry['title'],
        'label': entry['label'],
        'body': str(entry['body'])[:spec['semantic']['max_body_chars']],
        'categories': {cid: {'description': spec['categories'][cid]['description']}
                       for cid in spec['category_order']},
    }


def execute_material_flow(spec, inputs, *, judge=None, escalate=None,
                          enable_worker=True, enable_escalation=True,
                          second_judge=None, enable_second=False):
    """Execute a compiled archive flow and return status/writes/trace."""
    spec = compile_material_flow(spec)
    inputs = {name: str(value) for name, value in inputs.items()}
    entries = _parse_index(spec, inputs)
    trace = [{'step': 'load', 'index': spec['inputs']['index']['glob'],
              'materials': len(entries)}]

    groups = OrderedDict()
    for entry in entries:
        groups.setdefault(entry['sha256'], []).append(entry)
    trace.append({'step': 'dedupe', 'groups': len(groups),
                  'duplicates': len(entries) - len(groups)})

    manifest_entries = []
    material_trace = []
    writes = {}
    used_paths = set()
    root = spec['archive']['root'].rstrip('/')
    extension = spec['archive']['extension']
    batch = next((entry['batch'] for entry in entries if entry['batch']), '')

    def assign_path(category, source, body):
        name = _safe_stem(source, extension)
        path = '%s/%s/%s' % (root, category, name)
        index = 2
        while path in used_paths:
            stem = name[:-len(extension)] if name.endswith(extension) else name
            path = '%s/%s/%s-%d%s' % (root, category, stem, index, extension)
            index += 1
        used_paths.add(path)
        writes[path] = body
        return path

    def run_judge(entry, context=None):
        if judge is None:
            return None
        return judge(_material_context(spec, entry), context or {})

    def run_escalate(entry, reason, worker_response=None):
        if escalate is None:
            return None
        return escalate(_material_context(spec, entry), {
            'reason': reason, 'worker': worker_response or {}})

    for group in groups.values():
        first, duplicates = group[0], group[1:]
        body = first['body']
        matches = _category_matches(spec, body)
        labels = {_label_category(spec, entry['label']) or entry['label'].casefold()
                  for entry in group}
        conflict = len(labels) > 1
        decision = None
        branch = ''
        decider = ''
        note = ''
        first_response = None
        second = {}

        if len(matches) == 1:
            category = matches[0]
            evidence, evidence_line = _body_evidence(spec, category, body)
            decision = ('archived', category, evidence, evidence_line)
            branch, decider = 'body', 'program'
        else:
            reason = spec['held']['conflict_reason'] if conflict else \
                spec['held']['insufficient_reason']
            response = None
            tried_escalation = False
            if conflict:
                branch = 'conflict'
                if enable_escalation and escalate is not None:
                    tried_escalation = True
                    response = run_escalate(first, reason)
                    decider = 'deepseek' if response is not None else 'policy'
                else:
                    decider = 'policy'
            elif matches:
                branch = 'ambiguous'
                if enable_worker and judge is not None:
                    response = run_judge(first, {'matched': matches})
                    decider = 'qwen' if response is not None else 'policy'
                else:
                    decider = 'policy'
            else:
                branch = 'semantic'
                if enable_worker and judge is not None:
                    response = run_judge(first)
                    decider = 'qwen' if response is not None else 'policy'
                else:
                    decider = 'policy'

            first_response = response
            if response is not None:
                checked = _validate_decision(spec, body, response)
                if len(checked) == 3:
                    category, evidence, evidence_line = checked
                    decision = ('archived', category, evidence, evidence_line)
                else:
                    reason, note = checked
                    decision = ('held', reason, note, '')
            else:
                decision = ('held', reason, note or 'no local judgment available', '')

            if (decision[0] == 'held' and enable_escalation and not tried_escalation
                    and escalate is not None):
                tried_escalation = True
                escalated = run_escalate(first, decision[1], response)
                if escalated is not None:
                    first_response = escalated
                    decider = 'deepseek'
                    recheck = _validate_decision(spec, body, escalated)
                    if len(recheck) == 3:
                        category, evidence, evidence_line = recheck
                        decision = ('archived', category, evidence, evidence_line)
                        note = 'escalation resolved'
                    else:
                        reason, note = recheck
                        decision = ('held', reason, note, '')

            first_ok = (isinstance(first_response, dict)
                        and first_response.get('needs_review')
                        and not first_response.get('error'))
            if (decision[0] == 'held' and enable_second and second_judge is not None
                    and first_ok and decision[1] == spec['held']['insufficient_reason']):
                trigger = _second_trigger(spec, body, decision[1])
                if trigger:
                    try:
                        second_response = second_judge(
                            _material_context(spec, first),
                            {'first_reason': decision[1], 'first': first_response,
                             'trigger': trigger})
                    except Exception as exc:  # noqa: BLE001 - keep the first hold
                        second_response = {'needs_review': True,
                                           'reason': decision[1],
                                           'error': type(exc).__name__ + ': ' + str(exc)[:200]}
                    checked = _validate_decision(spec, body, second_response)
                    if len(checked) == 3:
                        category, evidence, evidence_line = checked
                        decision = ('archived', category, evidence, evidence_line)
                        decider = 'deepseek_second'
                        note = 'second review resolved'
                        second = {'trigger': trigger, 'result': 'archived',
                                  'response': second_response}
                    else:
                        second = {'trigger': trigger, 'result': 'held',
                                  'response': second_response, 'reason': checked[0]}

        if decision[0] == 'archived':
            _, category, evidence, evidence_line = decision
            path = assign_path(category, first['source'], body)
            manifest_entries.append({
                'source': first['source'], 'title': first['title'], 'status': 'archived',
                'category': category, 'archive_path': path, 'sha256': first['sha256'],
                'evidence': evidence, 'evidence_line': evidence_line})
            material_trace.append({
                'source': first['source'], 'branch': branch, 'decider': decider,
                'status': 'archived', 'category': category, 'archive_path': path,
                'evidence': evidence,
                'evidence_line': evidence_line, 'note': note,
                **({'second': second} if second else {})})
            for duplicate in duplicates:
                manifest_entries.append({
                    'source': duplicate['source'], 'title': duplicate['title'],
                    'status': 'duplicate', 'duplicate_of': first['source'],
                    'sha256': duplicate['sha256']})
                material_trace.append({
                    'source': duplicate['source'], 'branch': 'duplicate',
                    'decider': 'program', 'status': 'duplicate',
                    'duplicate_of': first['source']})
        else:
            _, reason, note, _ = decision
            held_entry = {
                'source': first['source'], 'title': first['title'], 'status': 'held',
                'reason': reason, 'sha256': first['sha256'], 'note': note}
            manifest_entries.append(held_entry)
            material_trace.append({
                'source': first['source'], 'branch': branch, 'decider': decider,
                'status': 'held', 'reason': reason, 'note': note,
                **({'second': second} if second else {})})
            for duplicate in duplicates:
                manifest_entries.append({
                    'source': duplicate['source'], 'title': duplicate['title'],
                    'status': 'held', 'reason': reason, 'sha256': duplicate['sha256'],
                    'duplicate_of': first['source']})
                material_trace.append({
                    'source': duplicate['source'], 'branch': 'duplicate',
                    'decider': 'program', 'status': 'held', 'reason': reason,
                    'duplicate_of': first['source']})

    manifest_entries.sort(key=lambda item: item['source'])
    summary = {
        'archived': sum(item['status'] == 'archived' for item in manifest_entries),
        'held': sum(item['status'] == 'held' for item in manifest_entries),
        'duplicates': sum(item['status'] == 'duplicate' for item in manifest_entries),
    }
    output = {
        spec['manifest']['batch_key']: batch,
        spec['manifest']['entries_key']: manifest_entries,
        spec['manifest']['summary_key']: summary,
    }
    writes[spec['manifest']['path']] = json.dumps(output, ensure_ascii=False)
    _validate_output(output, spec, entries, writes)
    trace.append({'step': 'emit', **summary})
    return {'status': 'completed', 'writes': writes, 'trace': trace,
            'material_trace': material_trace}


def _validate_output(output, spec, entries, writes):
    output = _exact(output, {spec['manifest']['batch_key'],
                             spec['manifest']['entries_key'],
                             spec['manifest']['summary_key']}, 'manifest output')
    rows = output[spec['manifest']['entries_key']]
    if not isinstance(rows, list):
        raise MaterialError('emit: manifest entries must be a list')
    sources = {entry['source']: entry for entry in entries}
    seen = set()
    expected_archives = {}
    for row in rows:
        if not isinstance(row, dict) or 'source' not in row or 'status' not in row:
            raise MaterialError('emit: manifest entry is malformed')
        source = row['source']
        if source not in sources or source in seen:
            raise MaterialError('emit: manifest source is unknown or repeated: %s' % source)
        seen.add(source)
        if row.get('sha256') != sources[source]['sha256']:
            raise MaterialError('emit: manifest digest does not match %s' % source)
        status = row['status']
        if status == 'archived':
            category = row.get('category')
            if category not in spec['categories']:
                raise MaterialError('emit: archived category is not allowed: %s' % category)
            path = row.get('archive_path')
            if not isinstance(path, str) or not path.startswith(
                    spec['archive']['root'].rstrip('/') + '/' + category + '/'):
                raise MaterialError('emit: archive path is outside its category: %s' % path)
            if not str(row.get('evidence') or '').strip() or not _quote_in(
                    sources[source]['body'], row['evidence']):
                raise MaterialError('emit: archived evidence is not in the source: %s' % source)
            expected_archives[path] = source
        elif status == 'held':
            if row.get('reason') not in set(spec['held'].values()):
                raise MaterialError('emit: held reason is not allowed: %s' % row.get('reason'))
        elif status == 'duplicate':
            if row.get('duplicate_of') not in sources:
                raise MaterialError('emit: duplicate target is unknown: %s' % source)
        else:
            raise MaterialError('emit: unknown manifest status: %s' % status)
    if seen != set(sources):
        raise MaterialError('emit: manifest does not cover every indexed material')
    summary = output[spec['manifest']['summary_key']]
    expected = {
        'archived': sum(row['status'] == 'archived' for row in rows),
        'held': sum(row['status'] == 'held' for row in rows),
        'duplicates': sum(row['status'] == 'duplicate' for row in rows),
    }
    if summary != expected:
        raise MaterialError('emit: manifest summary does not match entries')
    allowed_writes = {spec['manifest']['path'], *expected_archives}
    if set(writes) != allowed_writes:
        raise MaterialError('emit: writes do not match the manifest contract')
    for path, source in expected_archives.items():
        if writes[path] != sources[source]['body']:
            raise MaterialError('emit: archived copy differs from its source: %s' % path)
    for source in sources:
        if source in writes:
            raise MaterialError('emit: an original material was overwritten: %s' % source)
