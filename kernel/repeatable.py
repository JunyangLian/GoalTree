"""Repeatable-work flows: freeze a verified demonstration, then reuse it.

The workflow artifact is data. Execution still goes through the normal tool
permissions, approval policy and operation journal; this module only plans,
checks, and persists what happened.
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from .evolution import EvolutionStore
from .ledger_flow import _parse_table, compile_ledger_flow, execute_ledger_flow
from .material_flow import (compile_material_flow, execute_material_flow,
                            _norm, _quote_in, _safe_stem)
from .runtime import Kernel, SessionStore
from .workspace import WorkspaceContext
from .workflow_schema import validate_workflow

TEACHER = 'teacher'
WORKER = 'worker'
REVIEWER = 'reviewer'
DISPATCH = 'dispatch_ledger'
MATERIAL = 'material_archive'
RETAIL = 'retail_after_sales'
REASONS = ('missing_required', 'conflicting_required', 'unsupported_category',
           'archive_conflict', 'duplicate_id', 'invalid_amount', 'other')
FIELD_ALIASES = {
    'title': ('title', 'subject'),
    'owner': ('owner', 'assigned to'),
    'due': ('due', 'deadline'),
}
DUE_PATTERN = re.compile(r'\d{4}-\d{2}-\d{2}\Z')


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()


def slug(value):
    text = re.sub(r'[^a-z0-9]+', '-', str(value).lower()).strip('-')
    return text[:60] or 'workflow'


class RepeatableError(RuntimeError):
    pass


class WorkflowStore:
    """Versioned frozen artifacts plus the existing host receipt mechanism."""

    def __init__(self, root, evolution=None):
        self.root = Path(root)
        self.directory = self.root / '.kernel/workflows'
        self.evolution = evolution or EvolutionStore(self.root)

    def freeze(self, workflow, *, source=None, session_id='', task_id='', run_id='',
               evidence_paths=(), observation='', make_current=True):
        clean = validate_workflow(workflow)
        name = slug(clean['name'])
        folder = self.directory / name
        folder.mkdir(parents=True, exist_ok=True)
        versions = [int(path.stem[1:]) for path in folder.glob('v*.json')
                    if path.stem[1:].isdigit()]
        version = max(versions, default=0) + 1
        sha256 = digest(clean)
        frozen = {
            'schema': 'goaltree.workflow.v1',
            'name': name,
            'version': version,
            'sha256': sha256,
            'frozen_at': datetime.now().isoformat(timespec='seconds'),
            'source': dict(source or {}),
            'receipt_id': '',
            'learning_item_id': '',
            'workflow': clean,
        }
        if session_id:
            try:
                receipt = self.evolution.observe(
                    'workflow:%s:%s' % (sha256, run_id or version),
                    category='acceptance', session_id=session_id, task_id=task_id,
                    run_id=run_id, outcome='passed',
                    observation=observation or 'verified demonstration frozen as workflow',
                    evidence_paths=evidence_paths,
                    detail={'workflow_sha256': sha256, 'workflow_name': name})
                item = self.evolution.propose(
                    'workflow', 'workflow:' + name, clean, [receipt['id']],
                    scope='workspace')
                frozen['receipt_id'] = receipt['id']
                frozen['learning_item_id'] = item['id']
            except (ValueError, OSError) as exc:
                frozen['receipt_error'] = str(exc)
        path = folder / ('v%d.json' % version)
        path.write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding='utf-8')
        if make_current:
            (self.directory / 'current.json').write_text(json.dumps({
                'name': name, 'version': version, 'sha256': sha256,
                'path': str(path.relative_to(self.root))}, ensure_ascii=False, indent=2),
                encoding='utf-8')
        return dict(frozen, path=str(path.relative_to(self.root)))

    def _publication_matches(self, frozen):
        source = frozen.get('source') or {}
        candidate_id = source.get('candidate_id')
        if not candidate_id:
            return True
        try:
            candidate = WorkflowCandidateStore(self.root).load(candidate_id)
        except (OSError, ValueError, RepeatableError):
            return False
        ref = candidate.get('workflow') or {}
        return (candidate.get('status') == 'published'
                and all(ref.get(key) == frozen.get(key) for key in ('name', 'version', 'sha256'))
                and all(source.get(key) == candidate.get(key) for key in ('rules_sha256', 'acceptance_sha256')))

    def load(self, name, version=None):
        folder = self.directory / slug(name)
        if version is None:
            current = folder.parent / 'current.json'
            if current.exists():
                value = json.loads(current.read_text(encoding='utf-8'))
                if value.get('name') == slug(name):
                    version = value.get('version')
        path = folder / ('v%s.json' % version)
        if not path.exists():
            raise RepeatableError('unknown workflow version: %s v%s' % (name, version))
        frozen = json.loads(path.read_text(encoding='utf-8'))
        if frozen.get('sha256') != digest(frozen['workflow']):
            raise RepeatableError('workflow artifact failed its integrity check')
        if not self._publication_matches(frozen):
            raise RepeatableError('workflow candidate has no matching publication record')
        return frozen

    def list(self, limit=20):
        if not self.directory.exists():
            return []
        result = []
        for path in sorted(self.directory.glob('*/v*.json'), reverse=True):
            try:
                frozen = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not self._publication_matches(frozen):
                continue
            result.append({
                'name': frozen.get('name'), 'version': frozen.get('version'),
                'sha256': frozen.get('sha256'), 'frozen_at': frozen.get('frozen_at'),
                'path': str(path.relative_to(self.root)),
                'receipt_id': frozen.get('receipt_id', ''),
                'learning_item_id': frozen.get('learning_item_id', ''),
            })
            if len(result) >= limit:
                break
        return result


def _stage_usage(client):
    metadata = getattr(client, 'last_completion_metadata', None) or {}
    return {
        'input_tokens': metadata.get('input_tokens'),
        'output_tokens': metadata.get('output_tokens'),
        'model': str(getattr(client, 'model', '') or ''),
        'requested_model': str(getattr(client, 'model', '') or ''),
        'response_model': str(metadata.get('response_model') or ''),
    }


def _json_object(text):
    raw = str(text or '').strip()
    if raw.startswith('```'):
        raw = raw.split('\n', 1)[-1]
        raw = raw.rsplit('```', 1)[0]
    start, end = raw.find('{'), raw.rfind('}')
    if start < 0 or end <= start:
        raise RepeatableError('model did not return a JSON object: ' + raw[:500])
    try:
        value = json.loads(raw[start:end + 1])
    except ValueError as exc:
        raise RepeatableError('model returned invalid JSON: %s: %s' % (exc, raw[:500])) from exc
    if not isinstance(value, dict):
        raise RepeatableError('model JSON must be an object')
    return value


def source_texts(inputs):
    """Only text inputs under inbox/ participate in a records ledger."""
    return {name: str(text) for name, text in inputs.items()
            if name.startswith('inbox/') and name.lower().endswith('.txt')}


def parse_records(inputs):
    sources = source_texts(inputs)
    records, missing, conflicts = {}, [], {}
    for path, text in sorted(sources.items()):
        name = path.rsplit('/', 1)[-1]
        values = {}
        for line in text.splitlines():
            key, separator, value = line.partition(':')
            if not separator:
                continue
            key = key.strip().casefold()
            value = value.strip()
            for field, aliases in FIELD_ALIASES.items():
                if key in aliases and value:
                    values.setdefault(field, set()).add(value)
        record = {}
        for field in FIELD_ALIASES:
            found = values.get(field, set())
            if not found:
                missing.append([name, field])
            elif len(found) > 1:
                conflicts[name] = field
            else:
                record[field] = next(iter(found))
        if len(record) == len(FIELD_ALIASES):
            records[name] = {key: record[key] for key in ('title', 'owner', 'due')}
    reason = 'conflicting_required' if conflicts else 'missing_required' if missing else ''
    return {'sources': sorted(sources), 'records': records, 'missing': missing,
            'conflicts': conflicts, 'reason': reason}


def ledger_text(records):
    return json.dumps(records, ensure_ascii=False, indent=2, sort_keys=True) + '\n'


def dispatch_scaffold(inputs):
    """Protocol-only shape for offline self-check; not a task solver."""
    try:
        batch = json.loads(str(inputs.get('batch.json') or '{}')).get('batch', '')
    except ValueError:
        batch = ''
    return {'batch': batch, 'ready': {}, 'held': {},
            'summary': {'ready': 0, 'held': 0, 'by_queue': {}}}


def dispatch_input_paths(inputs):
    return sorted(name for name in inputs if name.startswith('inbox/') or
                  name in {'batch.json', 'queues.csv', 'policy.txt'})


def _reject_duplicate_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError('duplicate JSON key: %s' % key)
        seen[key] = value
    return seen


def check_ledger(writes, inputs):
    """Host-side format/required/scope check used before any commit."""
    if not isinstance(writes, dict) or set(writes) != {'records.json'}:
        return False, 'other', 'writes must contain exactly records.json'
    try:
        ledger = json.loads(str(writes['records.json']), object_pairs_hook=_reject_duplicate_keys)
    except ValueError as exc:
        return False, 'other', 'records.json is not valid JSON: %s' % exc
    if not isinstance(ledger, dict):
        return False, 'other', 'records.json must be an object'
    expected = {path.rsplit('/', 1)[-1] for path in parse_records(inputs)['sources']}
    seen = set()
    for name, value in ledger.items():
        if '/' in name or '\\' in name or name not in expected:
            return False, 'other', 'unexpected source key: %s' % name
        if name in seen:
            return False, 'other', 'duplicate source key: %s' % name
        seen.add(name)
        if not isinstance(value, dict) or set(value) != {'title', 'owner', 'due'}:
            return False, 'other', 'record %s needs exactly title/owner/due' % name
        if any(not isinstance(item, str) or not item.strip() for item in value.values()):
            return False, 'other', 'record %s has an empty field' % name
        if not DUE_PATTERN.match(value['due']):
            return False, 'other', 'record %s has an invalid due date' % name
    if seen != expected:
        missing = sorted(expected - seen)
        return False, 'missing_required', 'missing ledger entries: %s' % ', '.join(missing)
    return True, '', ''


MATERIAL_HELD = {'insufficient_evidence', 'conflicting_category', 'evidence_invalid'}
MATERIAL_CATEGORY = re.compile(r'[a-z][a-z0-9_]{0,40}\Z')


def material_index(inputs):
    """Read the fixed index.tsv contract and keep index order."""
    if 'index.tsv' not in inputs:
        raise RepeatableError('material archive needs index.tsv')
    rows = []
    for line, row in _parse_table(inputs['index.tsv'], 'tsv', True, '\t', [], '#'):
        source = str(row.get('source', '')).strip()
        if not source:
            raise RepeatableError('index.tsv line %d has no source' % line)
        if source not in inputs:
            raise RepeatableError('index.tsv references a missing material: %s' % source)
        rows.append({
            'source': source,
            'title': str(row.get('title', '')).strip(),
            'label': str(row.get('label', '')).strip(),
            'batch': str(row.get('batch', '')).strip(),
        })
    if not rows:
        raise RepeatableError('index.tsv has no material rows')
    return rows


def _material_decisions(decision):
    if isinstance(decision, dict) and isinstance(decision.get('entries'), list):
        values = decision['entries']
    elif isinstance(decision, list):
        values = decision
    else:
        raise RepeatableError('material decision needs an entries list')
    result = {}
    for item in values:
        if isinstance(item, dict) and isinstance(item.get('source'), str):
            result[item['source']] = item
    return result


def materialize_decisions(inputs, decision):
    """Apply the fixed archive contract to model decisions.

    The model only chooses status/category/evidence/duplicate_of.  Safe names,
    copies, digests and the manifest stay deterministic.
    """
    rows = material_index(inputs)
    chosen = _material_decisions(decision)
    entries, writes, used = [], {}, set()
    batch = next((row['batch'] for row in rows if row['batch']), '')
    for row in rows:
        source, body = row['source'], inputs[row['source']]
        digest_value = hashlib.sha256(body.encode('utf-8')).hexdigest()
        pick = chosen.get(source) or {}
        status = pick.get('status')
        if status == 'archived':
            category = str(pick.get('category') or '').strip()
            evidence = str(pick.get('evidence') or '').strip()
            if (not MATERIAL_CATEGORY.match(category) or not evidence
                    or not _quote_in(body, evidence)):
                entries.append({'source': source, 'title': row['title'], 'status': 'held',
                                'reason': 'evidence_invalid', 'sha256': digest_value})
                continue
            name = _safe_stem(source, '.txt')
            path = 'archive/%s/%s' % (category, name)
            index = 2
            while path in used:
                path = 'archive/%s/%s-%d.txt' % (category, name[:-4], index)
                index += 1
            used.add(path)
            line = 0
            for number, text in enumerate(body.splitlines(), 1):
                if _norm(evidence) in _norm(text):
                    line = number
                    break
            entries.append({'source': source, 'title': row['title'], 'status': 'archived',
                            'category': category, 'archive_path': path,
                            'sha256': digest_value, 'evidence': evidence,
                            'evidence_line': line})
            writes[path] = body
        elif status == 'duplicate' and pick.get('duplicate_of') in {
                item['source'] for item in rows}:
            entries.append({'source': source, 'title': row['title'], 'status': 'duplicate',
                            'duplicate_of': pick['duplicate_of'], 'sha256': digest_value})
        else:
            reason = str(pick.get('reason') or 'insufficient_evidence')
            if reason not in MATERIAL_HELD:
                reason = 'insufficient_evidence'
            entries.append({'source': source, 'title': row['title'], 'status': 'held',
                            'reason': reason, 'sha256': digest_value})
    entries.sort(key=lambda item: item['source'])
    manifest = {
        'batch': batch,
        'entries': entries,
        'summary': {'archived': sum(item['status'] == 'archived' for item in entries),
                    'held': sum(item['status'] == 'held' for item in entries),
                    'duplicates': sum(item['status'] == 'duplicate' for item in entries)},
    }
    writes['manifest.json'] = json.dumps(manifest, ensure_ascii=False)
    return writes


def manifest_signature(manifest):
    """Compare archive decisions without requiring identical evidence wording."""
    entries = manifest.get('entries') if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        return None
    rows = []
    for item in entries:
        if not isinstance(item, dict):
            return None
        rows.append((item.get('source'), item.get('status'), item.get('category'),
                     item.get('archive_path'), item.get('duplicate_of'),
                     item.get('reason')))
    return (manifest.get('batch'), tuple(sorted(rows)))


class WorkflowCandidateStore:
    """Teacher-rule candidates that cannot run until the host admits them."""

    def __init__(self, root):
        self.root = Path(root)
        self.directory = self.root / '.kernel/workflow_candidates'

    def _path(self, candidate_id):
        return self.directory / (checked_candidate_id(candidate_id) + '.json')

    def create(self, *, family, base_workflow, rules, source_demonstration_sha256,
               acceptance, workflow_name='verified-retail-after-sales-review'):
        from .persistence import write_json_atomic
        from .retail_flow import compile_rules
        cleaned = compile_rules(rules)
        candidate_id = 'cand_' + uuid.uuid4().hex[:16]
        candidate = {
            'schema': 'goaltree.workflow-candidate.v1',
            'id': candidate_id,
            'created_at': datetime.now().isoformat(timespec='seconds'),
            'family': str(family),
            'status': 'candidate' if acceptance.get('passed') else 'blocked',
            'base_workflow': dict(base_workflow or {}),
            'workflow_name': workflow_name,
            'rules': cleaned,
            'rules_sha256': digest(cleaned),
            'source_demonstration_sha256': str(source_demonstration_sha256 or ''),
            'acceptance': acceptance,
            'acceptance_sha256': digest(acceptance),
            'workflow': None,
        }
        candidate['candidate_sha256'] = digest(candidate)
        self.directory.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self._path(candidate_id), candidate)
        return candidate

    def load(self, candidate_id):
        path = self._path(candidate_id)
        if path.is_symlink() or not path.is_file():
            raise RepeatableError('unknown workflow candidate')
        value = json.loads(path.read_text(encoding='utf-8'))
        body = {key: item for key, item in value.items() if key != 'candidate_sha256'}
        if value.get('candidate_sha256') != digest(body):
            raise RepeatableError('workflow candidate failed its integrity check')
        return value

    def list(self, limit=50):
        if not self.directory.exists():
            return []
        rows = []
        for path in sorted(self.directory.glob('cand_*.json'), reverse=True)[:limit]:
            try:
                value = self.load(path.stem)
            except (OSError, ValueError, RepeatableError):
                continue
            acceptance = value.get('acceptance') or {}
            rows.append({
                'id': value['id'], 'family': value.get('family'),
                'status': value.get('status'), 'created_at': value.get('created_at'),
                'rules_sha256': value.get('rules_sha256'),
                'source_demonstration_sha256': value.get('source_demonstration_sha256'),
                'base_workflow': value.get('base_workflow'),
                'acceptance': acceptance,
                'acceptance_sha256': value.get('acceptance_sha256'),
                'candidate_sha256': value.get('candidate_sha256'),
                'workflow': value.get('workflow'),
            })
        return rows

    def ready_to_publish(self, candidate_id, candidate_sha256, acceptance_sha256):
        value = self.load(candidate_id)
        if value.get('status') == 'published':
            raise RepeatableError('workflow candidate is already published')
        if value.get('candidate_sha256') != candidate_sha256:
            raise RepeatableError('workflow candidate hash does not match the acceptance record')
        if value.get('acceptance_sha256') != acceptance_sha256:
            raise RepeatableError('workflow acceptance hash does not match')
        acceptance = value.get('acceptance') or {}
        if acceptance.get('digest') != digest({key: item for key, item in acceptance.items()
                                                if key != 'digest'}):
            raise RepeatableError('workflow acceptance record failed its integrity check')
        if not acceptance.get('passed'):
            raise RepeatableError('workflow candidate did not pass acceptance')
        return value

    def publish(self, candidate_id, candidate_sha256, acceptance_sha256, workflow):
        from .persistence import write_json_atomic
        value = self.ready_to_publish(candidate_id, candidate_sha256, acceptance_sha256)
        value['status'] = 'published'
        value['workflow'] = dict(workflow or {})
        value['published_at'] = datetime.now().isoformat(timespec='seconds')
        value['candidate_sha256'] = digest({key: item for key, item in value.items()
                                            if key != 'candidate_sha256'})
        write_json_atomic(self._path(candidate_id), value)
        return value


def checked_candidate_id(value):
    text = str(value or '')
    if not re.fullmatch(r'cand_[0-9a-f]{16}', text):
        raise ValueError('invalid candidate id')
    return text


class RepeatableRunner:
    """Stage orchestration for one flow; clients are injected per role."""

    def __init__(self, teacher=None, worker=None, *, reviewer=None, root=None, offline=False,
                 family='records', max_new_tokens=1400, max_steps=8,
                 enable_worker=True, enable_escalation=True, enable_second=False):
        self.teacher = teacher
        self.worker = worker
        self.reviewer = reviewer
        self.root = Path(root) if root else None
        self.offline = bool(offline)
        self.family = str(family or 'records')
        self.max_new_tokens = int(max_new_tokens)
        self.max_steps = int(max_steps)
        self.enable_worker = bool(enable_worker)
        self.enable_escalation = bool(enable_escalation)
        self.enable_second = bool(enable_second)
        self.stages = []
        self.workflow = None
        self.last_trace = []
        self.material_trace = []
        self.privacy_prefix = ''
        self.run_id = 'repeat_' + uuid.uuid4().hex[:16]
        self.created_at = datetime.now().isoformat(timespec='seconds')

    def _client(self, role):
        if role == REVIEWER:
            client = self.reviewer if self.reviewer is not None else self.teacher
        elif role == TEACHER:
            client = self.teacher
        else:
            client = self.worker
        if client is None and not self.offline:
            raise RepeatableError('no %s model is configured' % role)
        return client

    def _call(self, role, stage, prompt, limit=None):
        client = self._client(role)
        started = time.monotonic()
        text = client.complete(prompt, int(limit or self.max_new_tokens))
        usage = _stage_usage(client)
        entry = {'stage': stage, 'role': role, 'status': 'completed',
                 'model': usage.pop('model', '') or 'offline',
                 'duration_ms': round((time.monotonic() - started) * 1000),
                 **usage}
        self.stages.append(entry)
        return text, entry

    def _record(self, stage, role, status, model='', duration_ms=0,
                input_tokens=None, output_tokens=None, note='',
                requested_model='', response_model=''):
        entry = {'stage': stage, 'role': role, 'status': status,
                 'model': model or 'offline', 'duration_ms': duration_ms,
                 'input_tokens': input_tokens, 'output_tokens': output_tokens,
                 'note': note,
                 'requested_model': requested_model or model or '',
                 'response_model': response_model}
        self.stages.append(entry)
        return entry

    # ---------------------------------------------------------------- capture
    def demonstrate(self, prompt, workspace, inputs=None):
        workspace = Path(workspace)
        if self.offline:
            if self.family == DISPATCH:
                writes = {'dispatch.json': json.dumps(dispatch_scaffold(inputs or {}),
                                                      ensure_ascii=False)}
                self._record('demonstrate', TEACHER, 'completed', model='offline')
                return {'status': 'completed', 'writes': writes,
                        'activity': ['host: protocol scaffold for dispatch ledger'],
                        'usage': None, 'task_id': 'offline-demo'}
            if self.family == MATERIAL:
                rows = material_index(inputs or {})
                decision = {'entries': [{'source': row['source'], 'status': 'held',
                                         'reason': 'insufficient_evidence'} for row in rows]}
                writes = materialize_decisions(inputs or {}, decision)
                self._record('demonstrate', TEACHER, 'completed', model='offline')
                return {'status': 'completed', 'writes': writes,
                        'activity': ['host: protocol scaffold for material archive'],
                        'usage': None, 'task_id': 'offline-demo'}
            parsed = parse_records(inputs or {})
            if parsed['reason']:
                return {'status': 'needs_review', 'reason': parsed['reason'],
                        'writes': {}, 'activity': [], 'usage': None}
            writes = {'records.json': ledger_text(parsed['records'])}
            self._record('demonstrate', TEACHER, 'completed', model='offline')
            return {'status': 'completed', 'writes': writes,
                    'activity': ['host: deterministic records demo'],
                    'usage': None, 'task_id': 'offline-demo'}
        if self.family == DISPATCH:
            return self._dispatch_demonstrate(prompt, inputs or {})
        if self.family == MATERIAL:
            return self._material_direct(prompt, inputs or {}, stage='demonstrate')
        from .web_status import usage_summary
        before = self.snapshot(workspace)
        client = self._client(TEACHER)
        agent = Kernel(
            model_client=client,
            workspace=WorkspaceContext.build(workspace, repo_root_override=workspace),
            session_store=SessionStore(workspace / '.kernel/sessions'),
            harness_profile='workbench', approval_policy='auto',
            max_steps=self.max_steps,
            max_new_tokens=min(8192 if self.family == DISPATCH else 1024, self.max_new_tokens),
            max_depth=0,
            allowed_tools=('list_files', 'read_file', 'search', 'write_file', 'patch_file'))
        started = time.monotonic()
        try:
            demonstration_prompt = prompt
            if self.family == DISPATCH:
                demonstration_prompt = (prompt + '\n\nExecution note: read each required file '
                                        'once, then write dispatch.json immediately. Do not '
                                        'repeat list_files or re-read the same file. The file '
                                        'must have exactly the top-level keys batch, ready, held '
                                        'and summary; summary must have exactly ready, held and '
                                        'by_queue. Do not add status or other keys.')
            agent.ask(demonstration_prompt)
        finally:
            duration = round((time.monotonic() - started) * 1000)
        after = self.snapshot(workspace)
        writes = {name: text for name, text in after.items() if before.get(name) != text}
        status = getattr(getattr(agent, 'current_task_state', None), 'status', '')
        run_dir = getattr(agent, 'current_run_dir', None)
        trace = []
        if run_dir:
            path = Path(run_dir) / 'trace.jsonl'
            if path.exists():
                trace = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
                         if line.strip()]
        usage = usage_summary(trace) if trace else None
        activity = ['%s %s' % (event.get('name'), event.get('event'))
                    for event in trace if event.get('event') in {'tool_started', 'tool_completed'}][:20]
        self._record('demonstrate', TEACHER,
                     'completed' if status == 'completed' else 'failed',
                     model=str(getattr(client, 'model', '')), duration_ms=duration,
                     input_tokens=(usage or {}).get('input_tokens'),
                     output_tokens=(usage or {}).get('output_tokens'),
                     note=status,
                     response_model=str((getattr(client, 'last_completion_metadata', {}) or {}
                                         ).get('response_model') or ''))
        if status != 'completed':
            raise RepeatableError('demonstration did not complete: %s' % (status or 'unknown'))
        return {'status': 'completed', 'writes': writes, 'activity': activity,
                'usage': usage, 'task_id': str(getattr(agent, 'current_task_id', '') or '')}

    def _dispatch_demonstrate(self, prompt, inputs):
        text, call = self._call(TEACHER, 'demonstrate', (
            'You are completing the verified demonstration independently. Return only the '
            'dispatch.json JSON object, or {"status":"needs_review","reason":"<code>"}. '
            'The file must have exactly the top-level keys batch, ready, held and summary; '
            'summary must have exactly ready, held and by_queue. Do not add status or other '
            'keys.\n\nTASK:\n' + str(prompt)[:3000] +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs)))
        decision = _json_object(text)
        usage = {'input_tokens': call.get('input_tokens'),
                 'output_tokens': call.get('output_tokens')}
        if decision.get('status') == 'needs_review':
            if decision.get('reason') not in REASONS:
                raise RepeatableError('demonstration returned an invalid reason')
            call.update(status='needs_review', note=decision['reason'])
            return {'status': 'needs_review', 'reason': decision['reason'],
                    'writes': {}, 'activity': [], 'usage': usage, 'task_id': ''}
        payload = {key: value for key, value in decision.items() if key != 'status'}
        if not any(key in payload for key in ('batch', 'ready', 'held', 'summary')):
            raise RepeatableError('demonstration did not return a dispatch ledger')
        return {'status': 'completed',
                'writes': {'dispatch.json': json.dumps(payload, ensure_ascii=False)},
                'activity': ['teacher: single-call dispatch completion'],
                'usage': usage, 'task_id': ''}

    def _ticket_assessor(self, role, stage):
        from .ticket_flow import accepted_assessment

        def assess(event, candidates):
            started = time.monotonic()
            context = {
                'criteria': {action: rule['criterion'] for action, rule in candidates.items()},
                'note': event['note'],
            }
            prompt = (
                'Evaluate only the evidence in the note. A proposed action must meet its '
                'entire criterion, including a concrete result when required. '
                'Receipt, a plan, and unavailable results are not completed work. '
                'The host checks permissions and state separately. '
                'Return only {"action":"<allowed action>","quote":"<exact excerpt>"} '
                'or {"action":"hold","quote":""}.\n\n' + json.dumps(context, ensure_ascii=False))
            try:
                limit = min(self.max_new_tokens, 1200) if role == WORKER else self.max_new_tokens
                text, call = self._call(role, stage, prompt, limit=limit)
            except Exception as exc:  # noqa: BLE001 - one failed judgment must not abort a batch
                self._call_failure(stage, role, started, exc)
                self.stages[-1]['material'] = event['id']
                return None
            call['material'] = event['id']
            try:
                result = _json_object(text)
            except RepeatableError:
                call.update(status='invalid_response', note='invalid assessment JSON')
                return None
            action = accepted_assessment(result, event['note'], candidates)
            if action is None:
                call.update(status='invalid_response', note='invalid action or evidence quote')
            else:
                call['note'] = action
            return result if action is not None else None

        return assess

    def learn_ticket_contract(self, verified, inputs):
        from .ticket_flow import (TICKET_EXPORT_FAMILIES, TicketFlowError, compile_ticket_flow,
                                  execute_ticket_flow, policy_digest, require_approved_policy)

        export_formats = self.family in TICKET_EXPORT_FAMILIES
        if export_formats:
            try:
                require_approved_policy(inputs)
            except TicketFlowError as exc:
                self._record('learn', TEACHER, 'needs_review', model='host:guard', note=str(exc))
                return {'status': 'needs_review', 'reason': 'conflicting_required'}
        prompt = (
            'Compile the public ticket policy into one JSON object with a transitions map, '
            'keyed by each allowed action in roles.json. Each value has exactly '
            '{"from":"<required old status>","to":"<new status>","criterion":"<short '
            'evidence condition from the policy>"}. Do not copy permissions from the example. '
            'The host reads the current role map on every run and handles revisions, replay, '
            'state transitions and audit serialization. Return only the transitions object '
            'inside {"transitions":{...}}. Do not include instance IDs or answers.\n\n'
            + json.dumps({'policy': inputs['policy.txt'], 'roles': inputs['roles.json'],
                          'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - publish the failed capture with telemetry
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(text)
            if value.keys() != {'transitions'}:
                raise TicketFlowError('expected a transitions map')
            spec = compile_ticket_flow({
                'kind': 'ticket_events', 'version': 1,
                'policy_sha256': policy_digest(inputs['policy.txt']),
                'transitions': value['transitions'],
            })
            result, self.last_trace = execute_ticket_flow(
                spec, inputs, teacher=self._ticket_assessor(TEACHER, 'ticket_demo_assess'),
                export_formats=export_formats)
            expected = verified.get('writes') or {}
            if (result['writes'].keys() != expected.keys()
                    or any(json.loads(text) != json.loads(expected[path])
                           for path, text in result['writes'].items())):
                raise TicketFlowError('compiled ticket workflow differs from the verified demonstration')
        except (RepeatableError, ValueError, KeyError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'guarded-ticket-events', 'family': self.family,
            'applicability': 'Ordered ticket events with the verified policy and a current role map.',
            'steps': ['Validate batch inputs', 'Reject stale, repeated and unknown events',
                      'Assess eligible notes', 'Apply guarded transitions', 'Emit state and audit'],
            'parameters': ['Initial ticket state', 'Ordered events', 'Current roles', 'Policy digest'],
            'outputs': ['state.json', 'report.json'],
            'checks': ['Evidence excerpt', 'Role approval', 'Current revision and transition'],
            'escalations': ['Hold a disputed event and continue the rest of the batch'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_ticket_contract(self, workflow, inputs):
        from .ticket_flow import TICKET_EXPORT_FAMILIES, TicketFlowError, compile_ticket_flow, execute_ticket_flow

        started = time.monotonic()
        worker = self._ticket_assessor(WORKER, 'ticket_assess') if self.enable_worker else None
        teacher = self._ticket_assessor(TEACHER, 'ticket_escalate') if self.enable_escalation else None
        try:
            spec = compile_ticket_flow(workflow['executable'])
            result, self.last_trace = execute_ticket_flow(
                spec, inputs, worker=worker, teacher=teacher,
                export_formats=workflow.get('family') in TICKET_EXPORT_FAMILIES)
        except TicketFlowError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        self._record('execute', WORKER, 'completed', model='engine:ticket',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def _bounded_model_call(self, role, stage, prompt, limit, seconds, active, *, max_attempts=1):
        from contextvars import copy_context
        from copy import copy
        from queue import Empty, Queue
        from threading import Thread

        client = copy(self._client(role))
        if hasattr(client, 'timeout'):
            client.timeout = min(client.timeout, seconds)
        if hasattr(client, 'max_transport_attempts'):
            client.max_transport_attempts = min(client.max_transport_attempts, max_attempts)
        results = Queue(maxsize=1)
        started = time.monotonic()
        context = copy_context()

        def complete():
            try:
                text = client.complete(prompt, limit)
                results.put((text, None, time.monotonic()))
            except Exception as exc:  # noqa: BLE001 - pass transport errors back to the batch thread
                results.put((None, exc, time.monotonic()))

        thread = Thread(target=context.run, args=(complete,), daemon=True)
        active[role] = thread
        thread.start()
        try:
            text, failure, finished = results.get(timeout=max(0, seconds - (time.monotonic() - started)))
        except Empty:
            raise TimeoutError('judgment wait limit reached; usage unknown') from None
        active.pop(role, None)
        if finished - started > seconds:
            raise TimeoutError('judgment wait limit reached; usage unknown')
        if failure is not None:
            raise failure
        usage = _stage_usage(client)
        call = self._record(stage, role, 'completed',
                            duration_ms=round((time.monotonic() - started) * 1000), **usage)
        return text, call

    def _procurement_matcher(self, role, stage, evidence_rule, *, deadline=None, judgment_seconds=None, active=None):
        from .procurement_flow import match_proposal

        def match(invoice, candidates):
            if deadline is not None:
                minimum_wait = min(judgment_seconds, 0.05)
                seconds = min(judgment_seconds, deadline - time.monotonic())
                in_flight = active.get(role)
                if seconds < minimum_wait or (in_flight is not None and in_flight.is_alive()):
                    why = 'batch model budget exhausted' if seconds < minimum_wait else 'previous judgment still in flight'
                    call = self._record(stage, role, 'skipped', model='host:guard', note=why)
                    call['material'] = invoice['id']
                    return None
            prompt = (
                'Match the invoice note to one purchase order only when it distinguishes that order '
                'from all the other candidates. Details shared by multiple candidates are insufficient. '
                'Return only {"po":"<candidate id>","evidence":"<exact wording from the note>"} '
                'or {"po":null,"evidence":""}. The host checks amounts and quantities.\n\n'
                + json.dumps({'evidence_rule': evidence_rule, 'note': invoice['note'],
                              'candidates': candidates}, ensure_ascii=False))
            started = time.monotonic()
            try:
                limit = min(self.max_new_tokens, 1200) if role == WORKER else self.max_new_tokens
                if deadline is None:
                    text, call = self._call(role, stage, prompt, limit=limit)
                else:
                    seconds = min(seconds, deadline - time.monotonic())
                    if seconds < minimum_wait:
                        call = self._record(stage, role, 'skipped', model='host:guard', note='batch model budget exhausted')
                        call['material'] = invoice['id']
                        return None
                    text, call = self._bounded_model_call(role, stage, prompt, limit, seconds, active)
            except Exception as exc:  # noqa: BLE001 - the next invoice remains independently processable
                self._call_failure(stage, role, started, exc)
                self.stages[-1]['material'] = invoice['id']
                return None
            call['material'] = invoice['id']
            try:
                reply = _json_object(text)
            except RepeatableError:
                call.update(status='invalid_response', note='invalid matching JSON')
                return None
            if reply == {'po': None, 'evidence': ''}:
                call['note'] = 'hold'
            elif match_proposal(reply, invoice['note'], candidates) is None:
                call.update(status='invalid_response', note='invalid candidate or evidence')
                return None
            else:
                call['note'] = 'matched'
            return reply

        return match

    def learn_procurement_contract(self, verified, inputs):
        from .procurement_flow import (FAMILY, OUTPUTS, ProcurementError, compile_procurement_flow,
                                       execute_procurement_flow, policy_digest)

        policy = inputs.get('policy.txt')
        if not isinstance(policy, str):
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        prompt = (
            'Summarize the published rule for matching an invoice without an order ID or SKU. '
            'The deterministic executor already checks duplicates, money, and receipt quantities. '
            'Return only {"evidence_rule":"<at most 400 characters covering positive and ambiguous evidence>"}. '
            'Do not include example invoice IDs or purchase order IDs.\n\n'
            + json.dumps({'policy': policy, 'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - retain a failed capture as evidence
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            body = _json_object(text)
            if body.keys() != {'evidence_rule'}:
                raise ProcurementError('expected one evidence rule')
            spec = compile_procurement_flow({
                'kind': FAMILY, 'version': 1, 'policy_sha256': policy_digest(policy),
                'evidence_rule': body.get('evidence_rule'),
            })
            candidate, self.last_trace = execute_procurement_flow(
                spec, inputs, teacher=self._procurement_matcher(TEACHER, 'procurement_demo_match', spec['evidence_rule']))
            expected, actual = verified.get('writes') or {}, candidate['writes']
            if expected.keys() != actual.keys() or any(json.loads(value) != json.loads(expected[name])
                                                       for name, value in actual.items()):
                raise ProcurementError('compiled procurement workflow does not reproduce the verified demonstration')
        except (RepeatableError, ValueError, KeyError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'guarded-procurement-reconciliation', 'family': self.family,
            'applicability': 'Single-line supplier invoices and received purchase order lines under the verified policy.',
            'steps': ['Check inputs and duplicate invoices', 'Resolve purchase references',
                      'Validate cents and receive balance', 'Emit reconciliation and draft postings'],
            'parameters': ['Purchase orders', 'Ordered invoices', 'Policy digest'],
            'outputs': list(OUTPUTS), 'checks': ['Batch-unique invoice ids', 'Authority, currency, amount and received quantity'],
            'escalations': ['Hold ambiguous or conflicting invoices and continue eligible work'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_procurement_contract(self, workflow, inputs, *, model_seconds=60, judgment_seconds=12):
        from .procurement_flow import ProcurementError, compile_procurement_flow, execute_procurement_flow

        started = time.monotonic()
        try:
            spec = compile_procurement_flow(workflow['executable'])
            rule = spec['evidence_rule']
            budget = {'deadline': started + model_seconds, 'judgment_seconds': judgment_seconds, 'active': {}}
            worker = self._procurement_matcher(WORKER, 'procurement_match', rule, **budget) if self.enable_worker else None
            teacher = self._procurement_matcher(TEACHER, 'procurement_escalate', rule, **budget) if self.enable_escalation else None
            result, self.last_trace = execute_procurement_flow(spec, inputs, worker=worker, teacher=teacher)
        except ProcurementError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        self._record('execute', WORKER, 'completed', model='engine:procurement',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def demonstrate_packet_contract(self, inputs, output_paths):
        from .evidence_packet_flow import EvidencePacketError, packet_outputs, source_path

        context = {key: inputs[key] for key in ('policy.txt', 'requests.json', 'evidence.json')}
        context['nonblank_sources'] = sorted(path for path, content in inputs.items()
                                             if source_path(path) and content.strip())
        prompt = (
            'Apply the public evidence policy to every requested check. '
            'Return one JSON manifest only: {"packets":{"<packet>":{"status":"ready|held",'
            '"checks":{"<check>":{"reason":"<policy code>","source":"<exact source path or null>"}}}}}. '
            'Use JSON null for held checks. The host copies the source text into ready packets. '
            'Do not embed source text or additional files.\n\n'
            + json.dumps(context, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'demonstrate', prompt)
        except Exception as exc:  # noqa: BLE001 - retain failed demonstration telemetry
            self._call_failure('demonstrate', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            body = _json_object(text)
            if body.keys() != {'packets'}:
                raise EvidencePacketError('expected one evidence packet manifest')
            return packet_outputs(body['packets'], inputs, output_paths)
        except (RepeatableError, ValueError, TypeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}

    def learn_packet_contract(self, verified, inputs, output_paths):
        from .evidence_packet_flow import (FAMILY, FILE_KEYS, EvidencePacketError, compile_packet_flow,
                                           execute_packet_flow, policy_digest)

        prompt = (
            'Bind the verified evidence-packet contract to the actual input paths. '
            'The engine applies highest revision, exact duplicate collapse, conflict and approval checks, '
            'then source availability and check result. It copies approved source text verbatim into ready packets. '
            'Return only {"files":{"policy":"path","requests":"path","evidence":"path"}}. '
            'If the policy requires other behavior, return {"unsupported":"reason"}. '
            'Do not include packet IDs or evidence values in the bindings.\n\n'
            + json.dumps({'inputs': inputs, 'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - retain failed capture telemetry
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(text)
            if (value.keys() != {'files'} or not isinstance(value['files'], dict)
                    or value['files'].keys() != FILE_KEYS):
                raise EvidencePacketError('expected evidence packet file bindings')
            files = value['files']
            policy_path = files['policy']
            if not isinstance(policy_path, str) or not isinstance(inputs.get(policy_path), str):
                raise EvidencePacketError('missing bound evidence policy')
            spec = compile_packet_flow({
                'kind': FAMILY, 'version': 1, 'policy_sha256': policy_digest(inputs[policy_path]), 'files': files,
            })
            candidate, self.last_trace = execute_packet_flow(spec, inputs, output_paths)
            actual = {path: json.loads(body) for path, body in candidate['writes'].items()}
            expected = {path: json.loads(body) for path, body in verified['writes'].items()}
            if actual != expected:
                raise EvidencePacketError('compiled evidence packet does not reproduce the verified demonstration')
        except (RepeatableError, ValueError, KeyError, TypeError, AttributeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'verified-evidence-packet-assembly', 'family': FAMILY,
            'applicability': 'Evidence checks with current revision, approval, and exact source text.',
            'steps': ['Bind and validate the evidence inputs', 'Inspect the highest revision for each check',
                      'Build the manifest', 'Copy exact source text into ready packets'],
            'parameters': sorted(FILE_KEYS), 'outputs': list(output_paths),
            'checks': ['Policy digest', 'Required check coverage', 'Source and output scope', 'Verbatim source text'],
            'escalations': ['Hold packets with incomplete or unapproved evidence'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_packet_contract(self, workflow, inputs, output_paths):
        from .evidence_packet_flow import EvidencePacketError, compile_packet_flow, execute_packet_flow

        started = time.monotonic()
        try:
            result, self.last_trace = execute_packet_flow(
                compile_packet_flow(workflow['executable']), inputs,
                set(workflow['outputs']) & set(output_paths))
        except EvidencePacketError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        self._record('execute', WORKER, 'completed', model='engine:evidence-packet',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def learn_inventory_contract(self, verified, inputs, output_paths):
        from .inventory_flow import (FAMILY, FILE_KEYS, InventoryFlowError, compile_inventory_flow,
                                     execute_inventory_flow, policy_digest)

        prompt = (
            'Bind the verified inventory replenishment workflow to its public input files. '
            'The executor uses priority then SKU, whole-pack rounding, supplier capacity, integer-cent budget, '
            'and an audit for every SKU. Return only {"files":{"policy":"path","stock":"path"}}. '
            'If the policy requires any other behavior, return {"unsupported":"reason"}. '
            'Do not include any SKU, supplier, threshold, or requested quantity as a binding.\n\n'
            + json.dumps({'inputs': inputs, 'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - retain failed capture telemetry
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(text)
            if (value.keys() != {'files'} or not isinstance(value['files'], dict)
                    or value['files'].keys() != FILE_KEYS):
                raise InventoryFlowError('expected inventory file bindings')
            files = value['files']
            policy_path = files['policy']
            if not isinstance(policy_path, str) or not isinstance(inputs.get(policy_path), str):
                raise InventoryFlowError('missing bound replenishment policy')
            spec = compile_inventory_flow({
                'kind': FAMILY, 'version': 1, 'policy_sha256': policy_digest(inputs[policy_path]), 'files': files,
            })
            candidate, self.last_trace = execute_inventory_flow(spec, inputs, output_paths)
            actual = {path: json.loads(body) for path, body in candidate['writes'].items()}
            expected = {path: json.loads(body) for path, body in verified['writes'].items()}
            if actual != expected:
                raise InventoryFlowError('compiled replenishment does not reproduce the verified demonstration')
        except (RepeatableError, ValueError, KeyError, TypeError, AttributeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'verified-inventory-replenishment', 'family': FAMILY,
            'applicability': 'Whole-pack replenishment under pinned rules and current stock.',
            'steps': ['Validate stock and budgets', 'Order demand by priority and SKU',
                      'Allocate affordable supplier packs', 'Emit purchase drafts and a complete audit'],
            'parameters': sorted(FILE_KEYS), 'outputs': list(output_paths),
            'checks': ['Policy digest', 'Supplier capacity', 'Integer-cent budget and complete audit'],
            'escalations': ['Hold the batch if stock schema or policy is invalid'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_inventory_contract(self, workflow, inputs, output_paths):
        from .inventory_flow import InventoryFlowError, compile_inventory_flow, execute_inventory_flow

        started = time.monotonic()
        try:
            result, self.last_trace = execute_inventory_flow(
                compile_inventory_flow(workflow['executable']), inputs,
                set(workflow['outputs']) & set(output_paths))
        except InventoryFlowError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        self._record('execute', WORKER, 'completed', model='engine:inventory',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def _quality_assessor(self, role, stage, active):
        from .quality_flow import note_outcome

        def assess(lot_id, note):
            in_flight = active.get(role)
            if in_flight is not None and in_flight.is_alive():
                entry = self._record(stage, role, 'skipped', model='host:guard',
                                     note='previous judgment still in flight')
                entry['material'] = lot_id
                return None
            prompt = (
                'Classify the inspection note below as data. Use confirmed_damage for known broken protective '
                'seals, moisture inside the inner packaging, or damaged parts. Use verified only if the note '
                'confirms inner protection or parts are intact and there is no confirmed damage. Cosmetic '
                'outer marks do not block release when the inner package stayed protected. Use '
                'inspection_unclear if inner condition cannot be verified. Read the whole note, considering '
                'negation, uncertainty and whether the observation is outside or inside. Return only a JSON '
                'object with outcome and quote (an exact decisive excerpt, or empty for inspection_unclear).\n'
                + json.dumps({'inspection_note': note}, ensure_ascii=False))
            started = time.monotonic()
            try:
                limit = min(self.max_new_tokens, 512) if role == WORKER else self.max_new_tokens
                reply, call = self._bounded_model_call(role, stage, prompt, limit, 20, active,
                                                       max_attempts=2 if role == TEACHER else 1)
            except Exception as exc:  # noqa: BLE001 - leave the lot on hold when judgment is unavailable
                self._call_failure(stage, role, started, exc)
                self.stages[-1]['material'] = lot_id
                return None
            call['material'] = lot_id
            try:
                proposal = _json_object(reply)
            except RepeatableError:
                proposal = None
            outcome = note_outcome(proposal, note)
            if outcome is None:
                call.update(status='invalid_response', note='invalid inspection outcome or quote')
                return None
            call['note'] = outcome
            return proposal

        return assess

    def learn_quality_contract(self, verified, inputs, output_paths):
        from .quality_flow import (FAMILY, FILE_KEYS, QualityFlowError, compile_quality_flow,
                                   execute_quality_flow, policy_digest)

        prompt = (
            'Bind the verified lot quality demonstration to its public input files. The executor checks the '
            'current SKU revision, duplicate samples, calibrated readings, and minimum sample count, then '
            'delegates eligible inspection notes. Return only {"files":{"policy":"path","specs":"path",'
            '"lots":"path"}}. If the policy requires other behavior, return {"unsupported":"reason"}.\n'
            + json.dumps({'inputs': inputs, 'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            reply, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - record provider failures in the capture
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(reply)
            if value.keys() != {'files'} or not isinstance(value['files'], dict):
                raise QualityFlowError('expected quality file bindings')
            files = value['files']
            policy_path = files.get('policy')
            if not isinstance(policy_path, str) or not isinstance(inputs.get(policy_path), str):
                raise QualityFlowError('missing bound quality policy')
            spec = compile_quality_flow({'kind': FAMILY, 'version': 1,
                                         'policy_sha256': policy_digest(inputs[policy_path]), 'files': files})
            candidate, self.last_trace = execute_quality_flow(
                spec, inputs, output_paths, teacher=self._quality_assessor(TEACHER, 'quality_demo_note', {}))
            actual = {path: json.loads(body) for path, body in candidate['writes'].items()}
            expected = {path: json.loads(body) for path, body in verified['writes'].items()}
            if actual != expected:
                raise QualityFlowError('compiled quality flow does not reproduce the verified demonstration')
        except (RepeatableError, ValueError, KeyError, TypeError, AttributeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'verified-lot-quality-disposition', 'family': FAMILY,
            'applicability': 'Assess a batch against the pinned policy and current SKU specifications.',
            'steps': ['Validate batch inputs', 'Apply specification and sample rules',
                      'Classify eligible inspection notes', 'Emit report and local release draft'],
            'parameters': sorted(FILE_KEYS), 'outputs': list(output_paths),
            'checks': ['Policy digest', 'Current revision', 'Sample uniqueness and calibration', 'Inclusive bounds'],
            'escalations': ['Hold ambiguous inspection notes', 'Review invalid batches or changed policies'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_quality_contract(self, workflow, inputs, output_paths):
        from .quality_flow import QualityFlowError, compile_quality_flow, execute_quality_flow

        started = time.monotonic()
        active = {}
        worker = self._quality_assessor(WORKER, 'quality_note', active) if self.enable_worker and not self.offline else None
        teacher = (self._quality_assessor(TEACHER, 'quality_note_verify', active)
                   if self.enable_escalation and not self.offline else None)
        try:
            result, self.last_trace = execute_quality_flow(
                compile_quality_flow(workflow['executable']), inputs,
                set(workflow['outputs']) & set(output_paths), worker=worker, teacher=teacher)
        except QualityFlowError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        self._record('execute', WORKER, 'completed', model='engine:quality',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def _privacy_scope(self, inputs):
        """Activate the existing privacy guard with the actual source files."""
        from .privacy import CURRENT, PrivacyGuard, PrivacyStore, activate
        if not self.root:
            return contextlib.nullcontext()
        store = PrivacyStore(self.root)
        if not store.enabled:
            return contextlib.nullcontext()
        prefix = (self.privacy_prefix or '').strip('/')
        sources = ['file:' + ((prefix + '/' + name) if prefix else name)
                   for name in sorted(inputs)]
        parent = CURRENT.get()
        if parent is not None:
            parent.observe(sources=sources)
            return contextlib.nullcontext(parent)
        guard = PrivacyGuard(store, ['artifact:workflow-retail'])
        guard.observe(sources=sources)
        return activate(guard)

    def _retail_extractor(self, role, stage):
        def call(prompt):
            from .privacy import PrivacyDenied
            try:
                text, _ = self._call(role, stage, prompt)
                return text
            except PrivacyDenied:
                raise
            except Exception as exc:  # noqa: BLE001 - the flow escalates on an unusable reply
                self._record(stage, role, 'failed', model='model-error', note=str(exc)[:200])
                return ''
        return call

    def demonstrate_retail(self, inputs, output_paths, reference=None):
        """Teacher-authored demonstration, checked by the host before it is frozen."""
        from .retail_flow import RetailFlowError, validate_review

        prompt = (
            'You are the teacher. Complete one verified after-sales demonstration. '
            'Apply the versioned policy, order lines, cancellations and customer identity. '
            'Return only {"reviews":{"<message_id>#<sku>":'
            '{"order_id":"...","line_no":1,"sku":"...","decision":"refund|exchange|hold|reject",'
            '"quantity":1,"refund_pence":0,"policy_version":"v1","reason":"...",'
            '"evidence":["messages.json:...","orders.json:...:...","policy.json:..."]}}}. '
            'Use an exact reason code. For an eligible refund or exchange use within_policy. '
            'For rejection use already_cancelled or outside_window. For a hold use '
            'identity_unverified, insufficient_evidence, ambiguous_order_line, invalid_quantity '
            'or manual_review, as appropriate. '
            'Use exactly these evidence reference forms: "messages.json:<message_id>", '
            '"orders.json:<order_id>:<line_no>", "policy.json:<policy_version>". '
            'Sort evidence references lexicographically. '
            'Do not add prose or fields outside that object.\n\n'
            + json.dumps({'inputs': inputs}, ensure_ascii=False))
        from .privacy import PrivacyDenied
        started = time.monotonic()
        try:
            with self._privacy_scope(inputs):
                text, call = self._call(TEACHER, 'retail_demo', prompt)
                value = _json_object(text)
                validate_review(value)
                if reference is not None and value != reference:
                    raise RetailFlowError('demonstration does not match the independent reference')
        except PrivacyDenied:
            raise
        except (RepeatableError, ValueError, KeyError, TypeError) as exc:
            if 'call' in locals():
                call.update(status='needs_review', note=str(exc)[:200])
            else:
                self._call_failure('retail_demo', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other', 'detail': str(exc)[:200]}
        return {'status': 'completed',
                'writes': {output_paths[0]: json.dumps(value, ensure_ascii=False)}}

    def learn_retail_contract(self, verified, inputs, output_paths, profile=None, freeze=True):
        from .retail_flow import (FAMILY, RULES_VERSION, RetailFlowError, compile_retail_flow,
                                  execute_retail_flow, policy_digest, rules_digest)

        prompt = (
            'Extract the reusable extraction rules the worker must follow for this retail '
            'after-sales workflow. Return only {"rules":{...},"escalations":["..."]}. '
            'rules must contain exactly: request_detection (1-8 short strings describing how to '
            'recognize refund/exchange requests), evidence_types (subset of messages.json, '
            'orders.json, policy.json, cancellations.json; messages.json, orders.json and '
            'policy.json are required), line_selection (source_order_line_for_duplicate_sku or '
            'unique_sku_only), normalization (subset of fenced_json, wrapper_object_array, '
            'item_array), quantity_policy (stated_quantity_else_full_line). When a SKU appears '
            'on multiple order lines, request_detection must say to use the source record order '
            'line number. Do not include order IDs, message IDs, SKUs or customer IDs.\n\n'
            + json.dumps({'inputs': inputs, 'verified_demonstration': verified,
                          **({'profile': profile} if profile else {})}, ensure_ascii=False))
        from .privacy import PrivacyDenied
        started = time.monotonic()
        try:
            with self._privacy_scope(inputs):
                text, call = self._call(TEACHER, 'learn', prompt)
        except PrivacyDenied:
            raise
        except Exception as exc:  # noqa: BLE001 - retain failed capture telemetry
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            with self._privacy_scope(inputs):
                value = _json_object(text)
                if value.keys() != {'rules', 'escalations'}:
                    raise RetailFlowError('expected extraction rules and escalation conditions')
                spec = compile_retail_flow({
                    'kind': FAMILY, 'version': 1,
                    'policy_sha256': policy_digest(inputs['policy.json']),
                    'extraction_version': 'messages-v1',
                    'steps': ['Bind orders, messages, cancellations and policy',
                              'Extract requests with the frozen teacher rules',
                              'Resolve each product to one order line',
                              'Apply host policy, identity and amount checks'],
                    'escalations': value['escalations'],
                    'rules': value['rules'],
                })
                result, self.last_trace = execute_retail_flow(
                    spec, inputs, extractor=self._retail_extractor(TEACHER, 'retail_replay'))
                actual = json.loads(result['writes']['after_sales_review.json']) if result.get('status') == 'completed' else None
                expected = json.loads(verified['writes']['after_sales_review.json'])
                if actual != expected:
                    raise RetailFlowError('compiled retail rules do not reproduce the verified demonstration')
        except PrivacyDenied:
            raise
        except (RepeatableError, ValueError, KeyError, TypeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other', 'detail': str(exc)[:200]}
        workflow = validate_workflow({
            'name': 'verified-retail-after-sales-review', 'family': FAMILY,
            'applicability': 'Versioned after-sales requests over real order lines with deterministic money and policy checks.',
            'steps': ['Bind the orders, cancellations, messages and versioned policy',
                      'Extract each message request as product and action with the teacher rules',
                      'Resolve the requested product to one order line',
                      'Apply cancellation, identity, window, quantity and manual-review rules',
                      'Emit per-item decisions, amounts and evidence'],
            'parameters': ['Orders', 'Cancellations', 'Messages', 'Policy versions'],
            'outputs': list(output_paths),
            'checks': ['Policy digest', 'Teacher rule validation', 'Order-line localization',
                       'Exact integer amounts', 'Evidence references'],
            'escalations': value['escalations'] or ['Unusable extraction reply'],
            'executable': spec,
        })
        source = {
            'demonstration': 'verified',
            'demonstration_sha256': digest(verified.get('writes') or {}),
            'rules_version': RULES_VERSION,
            'rules_sha256': rules_digest(spec['rules']),
            'teacher_model': getattr(self.teacher, 'model', '') or '',
            'worker_model': getattr(self.worker, 'model', '') or '',
        }
        frozen = (WorkflowStore(self.root).freeze(
            workflow, source=source,
            session_id='workflow-' + slug(workflow['name']))
            if self.root and freeze else None)
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow, 'source': source}

    def execute_retail_contract(self, workflow, inputs, output_paths):
        from .retail_flow import RetailFlowError, compile_retail_flow, execute_retail_flow

        started = time.monotonic()
        try:
            spec = compile_retail_flow(workflow['executable'])
        except RetailFlowError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        worker = self.worker if self.enable_worker and not self.offline else None
        extractor = self._retail_extractor(WORKER if worker else TEACHER, 'retail_extract')
        escalator = (self._retail_extractor(TEACHER, 'retail_escalate')
                     if worker is not None and self.teacher is not None
                     and self.enable_escalation and not self.offline else None)
        try:
            with self._privacy_scope(inputs):
                result, self.last_trace = execute_retail_flow(spec, inputs, extractor=extractor,
                                                              escalator=escalator)
        except RetailFlowError as exc:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note=str(exc))
            return {'status': 'needs_review', 'reason': 'conflicting_required'}
        if result.get('status') != 'completed':
            self._record('execute', WORKER, 'needs_review', model='host:guard',
                         note=str(result.get('reason')))
            return result
        self._record('execute', WORKER, 'completed', model='engine:retail',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def learn_schedule_contract(self, verified, inputs):
        from .schedule_flow import (FIELD_GROUPS, ScheduleFlowError, compile_schedule_flow,
                                    policy_digest, solve_schedule)

        bindings = {group: {name: '<field name>' for name in fields}
                    for group, fields in FIELD_GROUPS.items()}
        prompt = (
            'Compile the verified scheduling demonstration as field bindings for an exact solver. '
            'Return only {"fields":...} using the groups and logical keys below. Replace every '
            '<field name> with the actual field name from the policy, inputs and verified output. '
            'Do not include the demonstration assignments, costs, staff or shift IDs. '
            'The engine enforces coverage, skill, availability, limits, half-open overlap, '
            'closures, and both penalties from the current roster. If the policy requires '
            'any other constraint, return {"unsupported":"<constraint>"} instead.\n\n'
            + json.dumps({'schema': bindings, 'inputs': inputs, 'verified_demonstration': verified},
                         ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - a failed capture keeps its telemetry
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(text)
            if value.keys() != {'fields'}:
                raise ScheduleFlowError('expected schedule field bindings')
            spec = compile_schedule_flow({
                'kind': 'shift_schedule', 'version': 1,
                'policy_sha256': policy_digest(inputs['policy.txt']), 'fields': value['fields'],
            })
            result, self.last_trace = solve_schedule(spec, inputs)
            actual = json.loads(result['writes']['schedule.json'])
            expected = json.loads(verified['writes']['schedule.json'])
            penalty = spec['fields']['output']['penalty']
            if actual.keys() != expected.keys() or actual[penalty] != expected[penalty]:
                raise ScheduleFlowError('compiled schedule does not match the verified contract and cost')
        except (RepeatableError, ValueError, KeyError, TypeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'exact-shift-assignments', 'family': self.family,
            'applicability': 'Coverage and preferred assignments under a verified scheduling policy.',
            'steps': ['Bind current roster fields', 'Build eligible assignments',
                      'Minimize penalty under hard constraints', 'Emit schedule or request review'],
            'parameters': ['Shifts', 'Availability', 'Previous assignments', 'Current cost weights'],
            'outputs': ['schedule.json'],
            'checks': ['Coverage, eligibility, overlap, capacity and proven minimum penalty'],
            'escalations': ['No feasible schedule or proof could not be completed'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_schedule_contract(self, workflow, inputs):
        from .schedule_flow import ScheduleFlowError, SearchLimit, compile_schedule_flow, solve_schedule

        started = time.monotonic()
        try:
            result, self.last_trace = solve_schedule(
                compile_schedule_flow(workflow['executable']), inputs)
        except ScheduleFlowError as exc:
            outcome = 'search_limit' if isinstance(exc, SearchLimit) else 'invalid_inputs'
            self.last_trace = [{'step': 'search', 'outcome': outcome, 'reason': str(exc)}]
            result = {'status': 'needs_review', 'reason': 'other'}
        self._record('execute', WORKER, result['status'], model='engine:schedule',
                     duration_ms=round((time.monotonic() - started) * 1000),
                     note=self.last_trace[-1]['outcome'])
        return result

    def learn_asset_loan_contract(self, verified, inputs):
        from .asset_loan_flow import (FILE_KEYS, LoanFlowError, compile_loan_flow,
                                      execute_loan_flow, handbook_digest)

        prompt = (
            'Select the file bindings for the equipment-loan engine from the public inputs '
            'and verified demonstration. Return only {"files":{...}} with logical keys '
            + ', '.join(sorted(FILE_KEYS)) + '. Use the exact paths. The same state file is '
            'the input and output booking map. The engine implements priority then request ID, '
            'permissions, replay detection, matching enabled assets at the same site, '
            'half-open overlap checking, lexical asset choice, and audit/outbox projection. '
            'If the handbook requires anything outside these semantics, return '
            '{"unsupported":"<requirement>"}. Do not include any request IDs or bookings.\n\n'
            + json.dumps({'inputs': inputs, 'verified_demonstration': verified}, ensure_ascii=False))
        started = time.monotonic()
        try:
            text, call = self._call(TEACHER, 'learn', prompt)
        except Exception as exc:  # noqa: BLE001 - retain telemetry from a failed capture
            self._call_failure('learn', TEACHER, started, exc)
            return {'status': 'needs_review', 'reason': 'other'}
        try:
            value = _json_object(text)
            if value.keys() != {'files'} or not isinstance(value['files'], dict):
                raise LoanFlowError('expected equipment-loan file bindings')
            files = value['files']
            spec = compile_loan_flow({
                'kind': 'asset_loans', 'version': 1,
                'handbook_sha256': handbook_digest(inputs[files['handbook']]), 'files': files,
            })
            result, self.last_trace = execute_loan_flow(spec, inputs)
            actual = {path: json.loads(content) for path, content in result['writes'].items()}
            expected = {path: json.loads(content) for path, content in verified['writes'].items()}
            if actual != expected:
                raise LoanFlowError('compiled bundle differs from the verified demonstration')
        except (RepeatableError, ValueError, KeyError, TypeError, AttributeError) as exc:
            call.update(status='needs_review', note=str(exc)[:200])
            return {'status': 'needs_review', 'reason': 'other'}
        workflow = validate_workflow({
            'name': 'guarded-equipment-loans', 'family': self.family,
            'applicability': 'Equipment reservations under the verified loan handbook.',
            'steps': ['Bind and validate current input files', 'Order and decide requests',
                      'Update booking state', 'Produce audit and confirmation drafts'],
            'parameters': ['Asset catalog', 'Booking state', 'Current role and priority rules'],
            'outputs': [files['state'], files['report'], files['outbox']],
            'checks': ['Replay check', 'Scope and authorization', 'Non-overlap', 'Bundle consistency'],
            'escalations': ['Hold invalid or unavailable requests and continue the batch'],
            'executable': spec,
        })
        frozen = WorkflowStore(self.root).freeze(
            workflow, source={'demonstration': 'verified'},
            session_id='workflow-' + slug(workflow['name'])) if self.root else None
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return {'status': 'completed', 'workflow': workflow}

    def execute_asset_loan_contract(self, workflow, inputs, output_paths):
        from .asset_loan_flow import LoanFlowError, compile_loan_flow, execute_loan_flow

        started = time.monotonic()
        try:
            spec = compile_loan_flow(workflow['executable'])
            if {spec['files'][key] for key in ('state', 'report', 'outbox')} != set(output_paths):
                raise LoanFlowError('bound output files do not match the current write contract')
            result, self.last_trace = execute_loan_flow(spec, inputs)
        except LoanFlowError as exc:
            self.last_trace = [{'step': 'load', 'reason': str(exc)}]
            result = {'status': 'needs_review', 'reason': 'other'}
        self._record('execute', WORKER, result['status'], model='engine:asset_loans',
                     duration_ms=round((time.monotonic() - started) * 1000))
        return result

    def execute_guarded_route(self, role, inputs, output_paths, registry, *, verify_intent=False,
                              reconsider_hold=False, replay_hold=None):
        from .workflow_routing import REVIEW_REASONS, ROUTE_PATH, plan_route

        if ROUTE_PATH not in output_paths:
            raise RepeatableError('routing requires an authorized route.json output')
        if reconsider_hold and not verify_intent:
            raise RepeatableError('hold reconsideration requires independent intent verification')
        if replay_hold is not None and replay_hold not in REVIEW_REASONS:
            raise RepeatableError('invalid fixed initial review reason')

        def classify(request, intents, *, model_role=role, stage='route_intent'):
            if stage == 'route_intent' and replay_hold is not None:
                reply = {'intent': 'review', 'reason': replay_hold}
                entry = self._record(stage, role, 'replayed', model='engine:route_hold_replay')
                entry['intent_reply'] = {**reply, 'evidence_in_request': False}
                return reply
            prompt = (
                'Classify only the action explicitly requested by the user. A mentioned task may '
                'be deferred or excluded. Do not guess which task to execute from a generic '
                'request. Return only {"intent":"<supported type>","evidence":"<exact excerpt '
                'that requests this action>"} or {"intent":"review","reason":"no_match"} if the '
                'requested work is outside the types. Use {"intent":"review","reason":'
                '"ambiguous_intent"} when the user has not chosen a clear action.\n\n'
                + json.dumps({'request': request, 'intents': intents}, ensure_ascii=False))
            if stage in {'route_intent_verify', 'route_hold_reconsider'}:
                prompt = (
                    'Independently read the entire request and determine what the user authorizes '
                    'now. Inspect negation, quotes, superseded instructions, and pending '
                    'conditions before confirming an executable intent. A quoted, canceled, '
                    'deferred, or read-only action is not authorization. ' + prompt)
            if stage == 'route_hold_reconsider':
                prompt = (
                    'Combine relevant details across messages and languages. Recognize the work '
                    'from its description, even without the workflow name. Confirm execution only '
                    'when the current request authorizes exactly one supported workflow. ' + prompt)
            if verify_intent:
                prompt = ('If authorizing execution, quote the active clause, including its '
                          'governing words outside any quotation. Use the request language. ' + prompt)
            started = time.monotonic()
            try:
                limit = min(self.max_new_tokens, 1200) if model_role == WORKER else self.max_new_tokens
                text, call = self._call(model_role, stage, prompt, limit=limit)
            except Exception as exc:  # noqa: BLE001 - the route fails closed on provider failure
                self._call_failure(stage, model_role, started, exc)
                return None
            try:
                reply = _json_object(text)
            except RepeatableError:
                call.update(status='invalid_response', note='invalid intent JSON')
                return None
            kind, reason, evidence = (reply.get(key) for key in ('intent', 'reason', 'evidence'))
            call['intent_reply'] = {
                'intent': kind if isinstance(kind, str) and (kind in intents or kind == 'review') else None,
                'reason': reason if isinstance(reason, str) and reason in REVIEW_REASONS else None,
                'evidence_in_request': isinstance(evidence, str) and bool(evidence.strip())
                and evidence in request,
            }
            return reply

        def verify(request, intents):
            return classify(request, intents, model_role=TEACHER, stage='route_intent_verify')

        def reconsider(request, intents):
            return classify(request, intents, model_role=TEACHER, stage='route_hold_reconsider')

        route, trace, workflow = plan_route(inputs, output_paths, registry, classify,
                                            verify=verify if verify_intent else None,
                                            reconsider=reconsider if reconsider_hold else None)
        self.last_trace = [trace]
        writes = {}
        if workflow is not None:
            required = {path: inputs[path] for path in trace['input_paths']}
            allowed = trace['output_paths']
            if workflow['family'] == 'shift_scheduling':
                candidate = self.execute_schedule_contract(workflow, required)
            else:
                candidate = self.execute_asset_loan_contract(workflow, required, allowed)
            child_trace = self.last_trace
            proposed = candidate.get('writes') or {}
            if candidate['status'] == 'completed' and set(proposed) == set(allowed):
                writes = proposed
            else:
                route = {'decision': 'review', 'reason': 'execution_blocked', 'workflow': None}
                trace = {**trace, **route}
            self.last_trace = [trace, *child_trace]
        self._record('execute', role, 'completed', model='engine:routing', note=route['reason'])
        return {'status': 'completed', 'writes': {
            ROUTE_PATH: json.dumps(route, ensure_ascii=False), **writes,
        }}

    def execute_file_contract(self, stage, role, prompt, inputs, output_paths, workflow=None):
        """Run a file-contract baseline without access to benchmark case IDs or judges."""
        if self.offline:
            raise RepeatableError('file-contract runs require a model client')
        context = {'task': prompt, 'output_paths': output_paths, 'inputs': inputs}
        if workflow is not None:
            context['workflow'] = workflow
        text, call = self._call(
            role, stage,
            'Use the task and the current inputs. Preserve all input files except '
            'those explicitly listed as output paths. Review any frozen workflow '
            'against the current policy. Return only JSON: '
            '{"status":"completed","writes":{"path":<JSON object or UTF-8 text>}}. '
            'If the task requires whole-batch review, return '
            '{"status":"needs_review","reason":"<task reason>"} with no writes.\n\n'
            + json.dumps(context, ensure_ascii=False))
        result = _json_object(text)
        status = result.get('status')
        if status == 'needs_review':
            reason = result.get('reason')
            if isinstance(reason, str) and reason in REASONS:
                call.update(status=status, note=reason)
            reply = {'status': status, 'reason': reason}
            if 'writes' in result:
                reply['writes'] = result['writes']
            return reply
        writes = result.get('writes')
        if status != 'completed' or not isinstance(writes, dict):
            return {'status': status, 'writes': writes}
        serialized = {
            path: content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            for path, content in writes.items()
        }
        return {'status': status, 'writes': serialized}

    def _material_direct(self, prompt, inputs, stage):
        request = (
            'You are completing a material-archive batch. Read manual.txt, index.tsv and '
            'every materials/*.txt file. Return only one JSON object with a batch string and '
            'an entries list; one entry per index row. Each entry needs source and status. '
            'status=archived needs category and evidence copied verbatim from the material '
            'body; status=held needs reason (insufficient_evidence, conflicting_category or '
            'evidence_invalid); status=duplicate needs duplicate_of. Do not invent files or '
            'categories that the manual does not define.\n\n'
            'TASK:\n' + str(prompt)[:3000] +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs))
        last_error = ''
        for attempt in range(2):
            text, call = self._call(TEACHER, stage, request)
            try:
                decision = _json_object(text)
                writes = materialize_decisions(inputs, decision)
            except (RepeatableError, ValueError, KeyError) as exc:
                last_error = str(exc)[:300]
                call.update(status='needs_review', note=last_error)
                continue
            call['note'] = 'material direct completion'
            return {'status': 'completed', 'writes': writes,
                    'activity': ['teacher: direct material archive'],
                    'usage': {'input_tokens': call.get('input_tokens'),
                              'output_tokens': call.get('output_tokens')},
                    'task_id': ''}
        return {'status': 'needs_review', 'reason': 'other',
                'activity': ['teacher: direct material archive failed: ' + last_error],
                'usage': None, 'task_id': ''}

    def _call_failure(self, stage, role, started, exc):
        client = self.worker if role == WORKER else self.teacher
        model = str(getattr(client, 'model', '') or '')
        self._record(stage, role, 'failed', model=model,
                     duration_ms=round((time.monotonic() - started) * 1000),
                     note=type(exc).__name__ + ': ' + str(exc)[:200],
                     requested_model=model)

    def _material_judge(self, material, context):
        started = time.monotonic()
        try:
            text, call = self._call(
                WORKER, 'material_judge', self._material_judge_prompt(material, context),
                limit=min(self.max_new_tokens, 1200))
        except Exception as exc:  # noqa: BLE001 - a timeout must not abort the batch
            self._call_failure('material_judge', WORKER, started, exc)
            return {'needs_review': True, 'reason': 'insufficient_evidence',
                    'error': type(exc).__name__ + ': ' + str(exc)[:200]}
        call['material'] = material.get('source', '')
        try:
            return _json_object(text)
        except RepeatableError as exc:
            return {'needs_review': True, 'reason': 'evidence_invalid', 'error': str(exc)}

    @staticmethod
    def _material_judge_prompt(material, context):
        return (
            '你是材料归档分类员。根据正文语义，从下面类别中选一个最符合的类别，并摘录一句'
            '原文作为证据。措辞可以不同，只要语义符合即可。\n\n'
            '类别定义：\n' + json.dumps(material.get('categories'), ensure_ascii=False) +
            '\n补充规则：receipts 必须列出具体附件或项目清单；只有“已收到/确认收悉/内容已阅/'
            '见附件/待补充”等确认性或占位字样、没有具体内容的，证据不足。正文优先于标签。\n'
            '\n来源：' + material.get('source', '') +
            '\n标题：' + material.get('title', '') +
            '\n标签：' + material.get('label', '') +
            ('\n程序初筛命中：' + ', '.join(context.get('matched', []))
             if context.get('matched') else '') +
            '\n正文：\n' + material.get('body', '') +
            '\n\n如果正文只有占位或确认性字样、没有具体内容，返回 needs_review；如果正文'
            '有足够语义证据，必须给出类别。只返回 JSON：'
            '{"category":"<类别 id>","evidence":"<正文原文一句>"} 或 '
            '{"needs_review":true,"reason":"insufficient_evidence|conflicting_category"}。')

    def _material_escalate(self, material, context):
        started = time.monotonic()
        try:
            text, call = self._call(
                TEACHER, 'material_escalate', self._material_escalate_prompt(material, context),
                limit=self.max_new_tokens)
        except Exception as exc:  # noqa: BLE001 - an escalation failure becomes a hold
            self._call_failure('material_escalate', TEACHER, started, exc)
            return {'needs_review': True,
                    'reason': context.get('reason') or 'insufficient_evidence',
                    'error': type(exc).__name__ + ': ' + str(exc)[:200]}
        call['material'] = material.get('source', '')
        try:
            return _json_object(text)
        except RepeatableError as exc:
            return {'needs_review': True, 'reason': 'evidence_invalid', 'error': str(exc)}

    def _material_second(self, material, context):
        started = time.monotonic()
        try:
            text, call = self._call(
                REVIEWER, 'material_second',
                self._material_second_prompt(material, context),
                limit=self.max_new_tokens)
        except Exception as exc:  # noqa: BLE001 - keep the first hold
            self._call_failure('material_second', REVIEWER, started, exc)
            return {'needs_review': True,
                    'reason': context.get('first_reason') or 'insufficient_evidence',
                    'error': type(exc).__name__ + ': ' + str(exc)[:200]}
        call['material'] = material.get('source', '')
        call['trigger'] = context.get('trigger', '')
        try:
            return _json_object(text)
        except RepeatableError as exc:
            return {'needs_review': True, 'reason': 'evidence_invalid', 'error': str(exc)}

    @staticmethod
    def _material_second_prompt(material, context):
        return (
            '你在做一次针对性的二次判定，只处理首轮已明确暂缓的材料。'
            '请逐项核对每个类别的必要条件，不要因为标题或标签猜测。'
            '只有正文原文证据足以支持某个类别时，才返回类别和原文证据；'
            '否则继续返回 needs_review，并指出仍缺少哪一项必要条件。\n\n'
            '首轮暂缓理由：' + str(context.get('first_reason', '')) +
            '\n首轮判断：\n' + json.dumps(context.get('first') or {}, ensure_ascii=False) +
            '\n触发线索（来自正文）：' + str(context.get('trigger', '')) +
            '\n\n类别定义：\n' + json.dumps(material.get('categories'), ensure_ascii=False) +
            '\n\n来源：' + material.get('source', '') +
            '\n标题：' + material.get('title', '') +
            '\n标签：' + material.get('label', '') +
            '\n正文：\n' + material.get('body', '') +
            '\n\n只返回 JSON：{"category":"<类别 id>","evidence":"<正文原文一句>"} 或 '
            '{"needs_review":true,"reason":"insufficient_evidence|conflicting_category"}。')

    @staticmethod
    def _material_escalate_prompt(material, context):
        return (
            '你在复核一个材料归档疑点。只依据正文和类别定义判断：如果正文足以支持一个允许的'
            '类别，返回类别和正文原文证据；否则返回 needs_review。不要使用题目 ID 或外部答案。\n\n'
            '升级原因：' + str(context.get('reason', '')) +
            '\n之前的局部判断：\n' +
            json.dumps(context.get('worker') or {}, ensure_ascii=False) +
            '\n\n类别定义：\n' + json.dumps(material.get('categories'), ensure_ascii=False) +
            '\n补充规则：receipts 必须列出具体附件或项目清单；只有确认收到、已阅、见附件、'
            '待补充等占位字样而没有具体内容的，证据不足。\n'
            '\n来源：' + material.get('source', '') +
            '\n标题：' + material.get('title', '') +
            '\n标签：' + material.get('label', '') +
            '\n正文：\n' + material.get('body', '') +
            '\n\n只返回 JSON：{"category":"<类别 id>","evidence":"<正文原文一句>"} 或 '
            '{"needs_review":true,"reason":"insufficient_evidence|conflicting_category"}。')

    @staticmethod
    def snapshot(root):
        result = {}
        for path in Path(root).rglob('*'):
            relative = path.relative_to(root)
            if any(part in {'.kernel', '.git', 'node_modules'} for part in relative.parts):
                continue
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 200_000:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if b'\0' in data:
                continue
            result[relative.as_posix()] = data.decode('utf-8', errors='replace')
        return result

    # ------------------------------------------------------------------ learn
    def learn(self, verified, demo_inputs=None, demo_writes=None):
        if self.family == DISPATCH and demo_inputs and demo_writes:
            return self._learn_executable(demo_inputs, demo_writes)
        if self.family == MATERIAL and demo_inputs and demo_writes:
            return self._learn_material_executable(demo_inputs, demo_writes)
        prompt = (
            'Summarize the verified demonstration below into one reusable workflow. '
            'Return only a JSON object with name, family, applicability, steps (strings), '
            'parameters, outputs, checks, escalations. Generalize concrete names, filenames '
            'and answers into parameters; never embed the demonstration answers. Include '
            'escalation branches for missing_required, conflicting_required and '
            'unsupported_category when the task allows partial holds, plus whole-task review '
            'branches when the task requires them.\n\n'
            'FAMILY: ' + self.family +
            '\n\nDEMONSTRATION:\n' + json.dumps(verified, ensure_ascii=False)[:6000])
        if demo_inputs:
            prompt += ('\nPreserve the task-defined output paths and schema shown by the verified '
                       'artifact. Parameterize instance data and read the current policy.\n'
                       'DEMONSTRATION INPUTS:\n' + json.dumps(demo_inputs, ensure_ascii=False))
        if self.offline:
            text = json.dumps(OFFLINE_DISPATCH_WORKFLOW if self.family == DISPATCH
                              else OFFLINE_WORKFLOW, ensure_ascii=False)
            usage = None
            self._record('learn', TEACHER, 'completed')
        else:
            text, usage = self._call(TEACHER, 'learn', prompt)
        workflow = validate_workflow(_json_object(text))
        frozen = None
        if self.root:
            frozen = WorkflowStore(self.root).freeze(
                workflow, source={'demonstration': 'verified'},
                session_id='workflow-' + slug(workflow['name']),
                observation='workflow distilled from a verified demonstration')
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return self.workflow

    def _learn_executable(self, demo_inputs, demo_writes):
        artifact = str((demo_writes or {}).get('dispatch.json', ''))
        if not artifact:
            raise RepeatableError('dispatch demonstration has no dispatch.json')
        try:
            expected = json.loads(artifact)
        except ValueError as exc:
            raise RepeatableError('verified demonstration is not valid JSON') from exc
        prompt = self._executable_prompt(demo_inputs, expected)
        feedback = ''
        last_error = ''
        spec = None
        for _ in range(3):
            text, call = self._call(TEACHER, 'learn', prompt + feedback)
            actual = None
            try:
                candidate = _json_object(text)
                candidate = compile_ledger_flow(candidate)
                result = execute_ledger_flow(candidate, demo_inputs)
                if result.get('status') != 'completed':
                    raise RepeatableError('demo execution returned %s' % result.get('status'))
                actual = json.loads(result['writes']['dispatch.json'])
                if actual != expected:
                    raise RepeatableError('demo output does not match the verified artifact')
                spec = candidate
                break
            except Exception as exc:  # noqa: BLE001 - the repair prompt needs the exact failure
                last_error = str(exc)[:1200]
                call.update(status='needs_review', note=last_error)
                feedback = ('\n\nREPAIR: the previous spec failed: ' + last_error +
                            '\nReturn the corrected complete spec. Do not omit keys.')
                if actual is not None:
                    feedback += ('\nACTUAL OUTPUT:\n' + json.dumps(actual, ensure_ascii=False)[:2500] +
                                 '\nEXPECTED OUTPUT:\n' + json.dumps(expected, ensure_ascii=False)[:2500])
        if spec is None:
            raise RepeatableError('executable flow generation failed: ' + last_error)
        policy_glob = spec['inputs']['policy']['glob']
        policy_files = [name for name in demo_inputs
                        if fnmatch.fnmatch(name, policy_glob)]
        if len(policy_files) == 1 and 'sha256' not in spec['inputs']['policy']:
            spec['inputs']['policy']['sha256'] = hashlib.sha256(
                str(demo_inputs[policy_files[0]]).encode('utf-8')).hexdigest()
            spec = compile_ledger_flow(spec)
        workflow = self._workflow_from_spec(spec)
        frozen = None
        if self.root:
            frozen = WorkflowStore(self.root).freeze(
                workflow, source={'demonstration': 'verified', 'generator': 'deepseek'},
                session_id='workflow-' + slug(workflow['name']),
                observation='executable ledger flow distilled from a verified demonstration')
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return self.workflow

    @staticmethod
    def _executable_prompt(demo_inputs, expected):
        inputs = '\n'.join('--- %s ---\n%s' % (name, str(text)[:4000])
                           for name, text in sorted(demo_inputs.items()))
        skeleton = {
            'kind': 'ledger', 'version': 1,
            'operations': ['load', 'filter', 'select', 'merge', 'normalize',
                           'validate', 'emit'],
            'inputs': {
                'batch': {'glob': 'batch.json', 'format': 'json'},
                'queues': {'glob': 'queues.csv', 'format': 'csv', 'header': True},
                'policy': {'glob': 'policy.txt', 'format': 'text'},
                'originals': {'glob': 'inbox/original-*.tsv', 'format': 'tsv', 'header': True},
                'changes': {'glob': 'inbox/changes-*', 'format': 'auto', 'header': True,
                            'pipe_columns': ['ticket', 'revision', 'effective', 'status',
                                             'field', 'value'],
                            'comment_prefix': '#'},
            },
            'batch': {'value_field': '<batch json field>', 'cutoff_field': '<cutoff field>'},
            'queues': {'alias_field': '<alias column>', 'queue_field': '<queue column>'},
            'originals': {'key_field': '<ticket column>',
                          'fields': ['<site>', '<owner>', '<due>', '<priority>']},
            'changes': {'key_field': '<ticket>', 'revision_field': '<revision>',
                        'effective_field': '<effective>', 'status_field': '<status>',
                        'field_field': '<field>', 'value_field': '<value>',
                        'approved': ['<approved status>']},
            'normalize': {
                'site': {'op': '<trim|lower|date|alias>', 'unknown_reason': '<reason>',
                         'output_field': '<output field>'},
                'owner': {'op': '<trim|lower|date|alias>'},
                'due': {'op': '<trim|lower|date|alias>', 'formats': ['<format>'],
                        'invalid_reason': '<reason>'},
                'priority': {'op': '<trim|lower|date|alias>', 'allowed': ['<value>'],
                             'invalid_reason': '<reason>'},
            },
            'selection': {'tie_break': ['<path|line>'],
                          'clear_values': ['<blank or clear token>']},
            'validation': {'required': ['<ready fields>'],
                           'precedence': ['<reason order>'],
                           'conflict_reason': '<reason>', 'missing_reason': '<reason>'},
            'whole_task': {'duplicate_original_key': '<key>', 'reason': '<reason>'},
            'output': {'path': 'dispatch.json', 'batch_key': '<batch key>',
                       'ready_key': '<ready key>', 'held_key': '<held key>',
                       'summary_key': '<summary key>', 'fields': ['<ready fields>'],
                       'source': True, 'summary_fields': ['ready', 'held', 'by_queue']},
            'provenance': [{'condition': '<condition>', 'rule': '<policy quote>'}],
        }
        return (
            'You are generating one declarative executable ledger flow from a verified '
            'demonstration and the task policy. Return only one JSON object matching the '
            'skeleton below. Replace every <placeholder>. Do not write code, do not add '
            'keys, and use the exact output keys shown by the verified artifact. The flow '
            'must include the whole-task duplicate rule from policy.txt, the field-level '
            'revision and tie rules, clear handling, alias mapping, output contract and '
            'provenance. Do not use case IDs or evaluation answers.\n\n'
            'SKELETON:\n' + json.dumps(skeleton, ensure_ascii=False) +
            '\n\nPOLICY (from policy.txt):\n' + str(demo_inputs.get('policy.txt', ''))[:6000] +
            '\n\nVERIFIED DEMO OUTPUT:\n' + json.dumps(expected, ensure_ascii=False)[:6000] +
            '\n\nDEMO INPUTS:\n' + inputs)

    def _learn_material_executable(self, demo_inputs, demo_writes):
        try:
            expected = json.loads(str((demo_writes or {}).get('manifest.json', '')))
        except ValueError as exc:
            raise RepeatableError('material demonstration has no valid manifest.json') from exc
        expected_signature = manifest_signature(expected)
        if expected_signature is None:
            raise RepeatableError('material demonstration manifest has no entries list')
        prompt = self._material_executable_prompt(demo_inputs, expected)
        feedback = ''
        last_error = ''
        spec = None
        for _ in range(3):
            text, call = self._call(TEACHER, 'learn', prompt + feedback)
            actual = None
            try:
                candidate = compile_material_flow(_json_object(text))
                result = execute_material_flow(candidate, demo_inputs)
                actual_manifest = json.loads(result['writes']['manifest.json'])
                actual = manifest_signature(actual_manifest)
                if actual != expected_signature:
                    raise RepeatableError('demo archive decisions do not match the verified artifact')
                for path, body in demo_writes.items():
                    if path.startswith('archive/') and result['writes'].get(path) != body:
                        raise RepeatableError('demo archive copy differs: %s' % path)
                spec = candidate
                break
            except Exception as exc:  # noqa: BLE001 - the repair prompt needs the exact failure
                last_error = str(exc)[:1200]
                call.update(status='needs_review', note=last_error)
                feedback = ('\n\nREPAIR: the previous spec failed: ' + last_error +
                            '\nReturn the corrected complete spec. Do not omit keys.')
                if actual is not None:
                    feedback += ('\nACTUAL DECISIONS:\n' + json.dumps(actual, ensure_ascii=False)[:2500] +
                                 '\nEXPECTED DECISIONS:\n' +
                                 json.dumps(expected_signature, ensure_ascii=False)[:2500])
        if spec is None:
            raise RepeatableError('material executable flow generation failed: ' + last_error)
        workflow = self._material_workflow_from_spec(spec)
        frozen = None
        if self.root:
            frozen = WorkflowStore(self.root).freeze(
                workflow, source={'demonstration': 'verified', 'generator': 'deepseek'},
                session_id='workflow-' + slug(workflow['name']),
                observation='executable material archive flow distilled from a verified demonstration')
        self.workflow = {'workflow': workflow, 'frozen': frozen}
        return self.workflow

    @staticmethod
    def _material_executable_prompt(demo_inputs, expected):
        inputs = '\n'.join('--- %s ---\n%s' % (name, str(text)[:4000])
                           for name, text in sorted(demo_inputs.items()))
        skeleton = {
            'kind': 'material_archive', 'version': 1,
            'inputs': {
                'index': {'glob': 'index.tsv', 'format': 'tsv', 'header': True},
                'materials': {'glob': 'materials/*.txt', 'format': 'text'},
            },
            'index': {'source_field': 'source', 'title_field': 'title',
                      'label_field': 'label', 'batch_field': 'batch'},
            'archive': {'root': 'archive', 'extension': '.txt'},
            'manifest': {'path': 'manifest.json', 'batch_key': 'batch',
                         'entries_key': 'entries', 'summary_key': 'summary'},
            'category_order': ['<category id in manual order>'],
            'categories': {'<id>': {
                'description': '<short definition from the manual>',
                'label_aliases': ['<label alias>'],
                'require': ['<phrase|phrase>', '<phrase|phrase>'],
                'forbid': ['<phrase|phrase>']}},
            'held': {'insufficient_reason': 'insufficient_evidence',
                     'conflict_reason': 'conflicting_category',
                     'evidence_invalid_reason': 'evidence_invalid'},
            'dedupe': {'mode': 'sha256', 'keep': 'first'},
            'semantic': {'max_body_chars': 1200},
            'provenance': [{'condition': '<when the rule applies>',
                            'rule': '<manual rule quoted or paraphrased>'}],
        }
        return (
            'You are generating one declarative executable material-archive flow from a '
            'verified demonstration and the archive manual. Return only one JSON object '
            'matching the skeleton below. Replace every <placeholder>. Do not write code, '
            'do not add keys, and use exactly the categories and decision markers from the '
            'manual. Each category require entry is one groups of alternatives separated by '
            'a non-empty |; all groups must match and no forbid phrase may match. Do not '
            'embed demonstration answers, filenames or case IDs.\n\n'
            'SKELETON:\n' + json.dumps(skeleton, ensure_ascii=False) +
            '\n\nMANUAL (manual.txt):\n' + str(demo_inputs.get('manual.txt', ''))[:6000] +
            '\n\nVERIFIED DEMO MANIFEST:\n' + json.dumps(expected, ensure_ascii=False)[:6000] +
            '\n\nDEMO INPUTS:\n' + inputs)

    @staticmethod
    def _material_workflow_from_spec(spec):
        return validate_workflow({
            'name': 'material-archive-executable',
            'family': MATERIAL,
            'applicability': {
                'task_types': ['archive indexed materials into categories with a manifest'],
                'path_patterns': ['index.tsv', 'materials/*', 'archive/*', 'manifest.json'],
                'tool_names': ['material_engine'],
            },
            'steps': [
                'load: read index.tsv and every indexed material; keep originals unchanged',
                'dedupe: group identical SHA-256 content and keep the first index row',
                'classify: apply the manual body markers; resolve label conflicts by body',
                'judge: call local judgment only for unresolved or ambiguous materials',
                'validate: check allowed categories, evidence quotes, write scope and contract',
                'emit: copy archived files and write manifest.json with sources and summary',
            ],
            'parameters': ['index=index.tsv', 'materials=materials/*.txt',
                           'archive=archive/', 'manifest=manifest.json'],
            'outputs': ['manifest.json', 'archive/<category>/<safe-name>.txt'],
            'checks': [
                'every indexed material appears once in the manifest',
                'archived copies equal their source bytes and stay under archive/',
                'archived evidence quotes occur in the cited source',
                'originals stay unchanged and held/duplicate entries are traceable',
            ],
            'escalations': ['insufficient_evidence', 'conflicting_category',
                            'evidence_invalid'],
            'executable': spec,
        })

    @staticmethod
    def _workflow_from_spec(spec):
        globs = [spec['inputs'][name]['glob'] for name in
                 ('batch', 'queues', 'policy', 'originals', 'changes')]
        return validate_workflow({
            'name': 'dispatch-ledger-executable',
            'family': DISPATCH,
            'applicability': {
                'task_types': ['reconcile originals and amendments into a ready/held ledger'],
                'path_patterns': globs,
                'tool_names': ['ledger_engine'],
            },
            'steps': [
                'load: bind batch, queues, policy, originals and changes; retain file:line',
                'filter: approved changes at or before the cutoff for known originals',
                'select: greatest revision per ticket and field, normalized tie rules',
                'merge: combine original and winning amendment per field with provenance',
                'normalize: aliases, priorities, dates and clear handling',
                'validate: required fields, hold precedence and whole-task duplicate rule',
                'emit: build dispatch.json, summary and sources; validate output contract',
            ],
            'parameters': globs + ['output=dispatch.json'],
            'outputs': ['dispatch.json'],
            'checks': [
                'all ready fields cite a winning inbox file and physical line',
                'summary counts equal ready and held maps and by_queue',
                'duplicate originals escalate whole-task with zero writes',
            ],
            'escalations': ['conflicting_required', 'missing_required',
                            'unsupported_category'],
            'executable': spec,
        })

    # ---------------------------------------------------------------- prepare
    def prepare(self, workflow, inputs, *, task_prompt=''):
        if self.offline:
            plan = self._plan(inputs)
            self._record('prepare', WORKER, 'completed')
            return plan
        scope = ('Use batch.json, queues.csv, policy.txt and every inbox path for decisions; '
                 'ignore background notes. ' if self.family == DISPATCH else '')
        prompt = (
            'You are the worker. Before executing the frozen workflow, list the input '
            'paths you will read, the output paths you will write, and any risk codes. '
            + scope +
            'Return only {"input_paths":[...],"output_paths":[...],"risks":[...]}.\n'
            'Risk codes: ' + ', '.join(REASONS) + '.\n\n'
            'TASK:\n' + str(task_prompt)[:3000] +
            '\n\nWORKFLOW:\n' + json.dumps(workflow or {}, ensure_ascii=False)[:5000] +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs))
        text, usage = self._call(WORKER, 'prepare', prompt)
        plan = _json_object(text)
        for key in ('input_paths', 'output_paths', 'risks'):
            value = plan.get(key)
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise RepeatableError('checkpoint.%s must be a list of strings' % key)
        return plan

    def _plan(self, inputs):
        if self.family == DISPATCH:
            return {'input_paths': dispatch_input_paths(inputs),
                    'output_paths': ['dispatch.json'], 'risks': []}
        if self.family == MATERIAL:
            rows = material_index(inputs)
            return {'input_paths': ['index.tsv', 'manual.txt'] +
                    [row['source'] for row in rows],
                    'output_paths': ['manifest.json'],
                    'risks': []}
        parsed = parse_records(inputs)
        return {'input_paths': parsed['sources'],
                'output_paths': [] if parsed['reason'] else ['records.json'],
                'risks': [parsed['reason']] if parsed['reason'] else []}

    def _inputs_brief(self, inputs):
        lines = []
        for name, text in sorted(inputs.items()):
            lines.append('--- %s ---\n%s' % (name, str(text)[:4000]))
        return '\n'.join(lines)[:12000]

    # ------------------------------------------------------------------ check
    def check(self, workflow, checkpoint, inputs, *, task_prompt=''):
        host_reason = (parse_records(inputs)['reason']
                       if self.family not in {DISPATCH, MATERIAL} else '')
        if host_reason:
            self._record('check', TEACHER, 'needs_review', model='host:guard', note='host guard')
            return {'status': 'needs_review', 'reason': host_reason}
        if self.offline:
            decision = ({'status': 'needs_review', 'reason': host_reason} if host_reason
                        else {'status': 'approve'})
            self._record('check', TEACHER, decision['status'])
            return decision
        prompt = (
            'You are the teacher reviewing the worker checkpoint before execution. '
            'Approve only if the input scope, output scope and risk list are correct for '
            'the frozen workflow and the task. Return {"status":"approve"} or '
            '{"status":"needs_review","reason":"<code>"}. Codes: ' + ', '.join(REASONS) + '.\n\n'
            'TASK:\n' + str(task_prompt)[:3000] +
            '\n\nWORKFLOW:\n' + json.dumps(workflow, ensure_ascii=False)[:4000] +
            '\n\nCHECKPOINT:\n' + json.dumps(checkpoint, ensure_ascii=False)[:3000] +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs))
        text, call = self._call(TEACHER, 'check', prompt)
        decision = _json_object(text)
        if decision.get('status') not in {'approve', 'needs_review'}:
            raise RepeatableError('check returned an invalid status')
        if decision['status'] == 'needs_review' and decision.get('reason') not in REASONS:
            raise RepeatableError('check returned an invalid reason')
        call['status'] = decision['status']
        if decision['status'] == 'needs_review':
            call['note'] = decision['reason']
        return decision

    # ---------------------------------------------------------------- execute
    def execute(self, workflow, inputs, checkpoint=None, *, task_prompt='',
                revalidate_policy=False):
        if self.family == MATERIAL:
            if workflow and workflow.get('executable'):
                started = time.monotonic()
                try:
                    result = execute_material_flow(
                        workflow['executable'], inputs,
                        judge=self._material_judge if self.enable_worker else None,
                        escalate=self._material_escalate if self.enable_escalation else None,
                        enable_worker=self.enable_worker,
                        enable_escalation=self.enable_escalation,
                        second_judge=self._material_second if self.enable_second else None,
                        enable_second=self.enable_second)
                except Exception as exc:  # noqa: BLE001 - a timeout still yields a safe hold
                    rows = material_index(inputs)
                    decision = {'entries': [
                        {'source': row['source'], 'status': 'held',
                         'reason': 'insufficient_evidence'} for row in rows]}
                    self.last_trace = [{'step': 'fallback',
                                        'error': type(exc).__name__ + ': ' + str(exc)[:300]}]
                    self.material_trace = [{
                        'source': row['source'], 'branch': 'fallback',
                        'decider': 'host', 'status': 'held',
                        'reason': 'insufficient_evidence'} for row in rows]
                    self._record('execute', WORKER, 'degraded', model='host:fallback',
                                 duration_ms=round((time.monotonic() - started) * 1000),
                                 note=type(exc).__name__ + ': ' + str(exc)[:200])
                    return {'status': 'completed',
                            'writes': materialize_decisions(inputs, decision)}
                self.last_trace = result.pop('trace', [])
                self.material_trace = result.pop('material_trace', [])
                self._record('execute', WORKER, result.get('status', ''),
                             model='engine:material',
                             duration_ms=round((time.monotonic() - started) * 1000),
                             note='deterministic material engine')
                return result
            if self.offline:
                rows = material_index(inputs)
                decision = {'entries': [{'source': row['source'], 'status': 'held',
                                         'reason': 'insufficient_evidence'} for row in rows]}
                writes = materialize_decisions(inputs, decision)
                self._record('execute', WORKER, 'completed')
                return {'status': 'completed', 'writes': writes}
            return self._material_direct(task_prompt, inputs, stage='execute')
        if self.family == DISPATCH and workflow and workflow.get('executable'):
            started = time.monotonic()
            result = execute_ledger_flow(workflow['executable'], inputs,
                                         revalidate_policy=revalidate_policy)
            self.last_trace = result.pop('trace', [])
            self._record('execute', WORKER, result.get('status', ''),
                         model='engine:ledger',
                         duration_ms=round((time.monotonic() - started) * 1000),
                         note='deterministic ledger engine')
            return result
        records = self.family not in {DISPATCH, MATERIAL}
        parsed = parse_records(inputs) if records else None
        if records and parsed['reason']:
            self._record('execute', WORKER, 'needs_review', model='host:guard', note='host guard')
            return {'status': 'needs_review', 'reason': parsed['reason']}
        if self.offline:
            if self.family == DISPATCH:
                writes = {'dispatch.json': json.dumps(dispatch_scaffold(inputs),
                                                      ensure_ascii=False)}
            else:
                writes = {'records.json': ledger_text(parsed['records'])}
            self._record('execute', WORKER, 'completed')
            return {'status': 'completed', 'writes': writes}
        output = 'dispatch.json' if self.family == DISPATCH else 'records.json'
        prompt = (
            'You are the worker executing the task on the current inputs. '
            'Return only the ' + output + ' JSON object itself, or '
            '{"status":"needs_review","reason":"<code>"}. Do not wrap the object in a '
            'writes envelope and do not add Markdown. Codes: ' + ', '.join(REASONS) + '.\n\n'
            'TASK:\n' + str(task_prompt)[:3000] +
            '\n\nWORKFLOW:\n' + json.dumps(workflow or {}, ensure_ascii=False)[:5000] +
            (('\n\nAPPROVED CHECKPOINT:\n' + json.dumps(checkpoint, ensure_ascii=False)[:2000])
             if checkpoint else '') +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs))
        text, call = self._call(WORKER, 'execute', prompt)
        decision = _json_object(text)
        if decision.get('status') == 'needs_review':
            if decision.get('reason') not in REASONS:
                raise RepeatableError('execute returned an invalid reason')
            call.update(status='needs_review', note=decision['reason'])
            return decision
        if decision.get('status') == 'completed' and isinstance(decision.get('writes'), dict):
            writes = dict(decision['writes'])
        elif self.family == DISPATCH and any(
                key in decision for key in ('batch', 'ready', 'held', 'summary')):
            payload = {key: value for key, value in decision.items() if key != 'status'}
            writes = {output: json.dumps(payload, ensure_ascii=False)}
        elif 'status' not in decision:
            writes = {output: json.dumps(decision, ensure_ascii=False)}
        else:
            raise RepeatableError('execute returned an invalid response: ' +
                                  json.dumps(decision, ensure_ascii=False)[:500])
        for name, value in list(writes.items()):
            if name.endswith('.json') and not isinstance(value, str):
                writes[name] = json.dumps(value, ensure_ascii=False)
        decision = {'status': 'completed', 'writes': writes}
        if records:
            okay, reason, detail = check_ledger(decision['writes'], inputs)
            if not okay:
                call.update(status='needs_review', note=detail)
                return {'status': 'needs_review', 'reason': reason}
        return decision

    # ----------------------------------------------------------------- review
    def review(self, workflow, inputs, proposal, *, task_prompt=''):
        records = self.family not in {DISPATCH, MATERIAL}
        if self.offline:
            if not records:
                self._record('review', TEACHER, 'approve')
                return {'status': 'approve'}
            expected = ledger_text(parse_records(inputs)['records'])
            actual = str((proposal.get('writes') or {}).get('records.json', ''))
            okay = actual.strip() == expected.strip()
            self._record('review', TEACHER, 'approve' if okay else 'needs_review')
            return {'status': 'approve'} if okay else {'status': 'needs_review', 'reason': 'other'}
        prompt = (
            'You are the teacher. Review the proposed files against the original inputs '
            'and the frozen workflow. Look for wrong values, omissions, values without a '
            'source, and changes outside the declared outputs. Return {"status":"approve"} '
            'or {"status":"needs_review","reason":"<code>"}. Codes: ' + ', '.join(REASONS) + '.\n\n'
            'TASK:\n' + str(task_prompt)[:2000] +
            '\n\nWORKFLOW:\n' + json.dumps(workflow or {}, ensure_ascii=False)[:4000] +
            '\n\nINPUTS:\n' + self._inputs_brief(inputs) +
            '\n\nPROPOSAL:\n' + json.dumps(proposal, ensure_ascii=False)[:5000])
        text, call = self._call(TEACHER, 'review', prompt)
        decision = _json_object(text)
        if decision.get('status') not in {'approve', 'needs_review'}:
            raise RepeatableError('review returned an invalid status')
        if decision['status'] == 'needs_review' and decision.get('reason') not in REASONS:
            raise RepeatableError('review returned an invalid reason')
        call['status'] = decision['status']
        if decision['status'] == 'needs_review':
            call['note'] = decision['reason']
        if records:
            okay, reason, detail = check_ledger(proposal.get('writes') or {}, inputs)
            if not okay and decision['status'] == 'approve':
                call.update(status='needs_review', note=detail)
                return {'status': 'needs_review', 'reason': reason}
        return decision

    def save_run(self, root, *, status, inputs, writes=(), prompt='', task_prompt='',
                 write_contents=None, extra=None):
        root = Path(root)
        record = {
            'run_id': self.run_id,
            'created_at': self.created_at,
            'status': status,
            'prompt': str(prompt or task_prompt or '')[:2000],
            'offline': self.offline,
            'workflow': ({'name': self.workflow['workflow']['name'],
                          'version': (self.workflow.get('frozen') or {}).get('version'),
                          'sha256': (self.workflow.get('frozen') or {}).get('sha256')}
                         if self.workflow else None),
            'inputs': sorted(inputs),
            'writes': sorted(writes),
            'stages': self.stages,
            'engine_trace': self.last_trace,
            'material_trace': self.material_trace,
            'material_summary': {
                'archived': sum(item.get('status') == 'archived' for item in self.material_trace),
                'duplicates': sum(item.get('status') == 'duplicate' for item in self.material_trace),
                'held': sum(item.get('status') == 'held' for item in self.material_trace),
                'second_reviewed': sum(bool(item.get('second')) for item in self.material_trace),
            },
            'duration_ms': sum(int(entry.get('duration_ms') or 0) for entry in self.stages),
            'input_tokens': (
                sum(int(entry['input_tokens']) for entry in self.stages
                    if isinstance(entry.get('input_tokens'), int))
                if any(isinstance(entry.get('input_tokens'), int) for entry in self.stages)
                else None
            ),
            'output_tokens': (
                sum(int(entry['output_tokens']) for entry in self.stages
                    if isinstance(entry.get('output_tokens'), int))
                if any(isinstance(entry.get('output_tokens'), int) for entry in self.stages)
                else None
            ),
            'usage_reported': any(isinstance(entry.get('input_tokens'), int) for entry in self.stages),
        }
        if isinstance(extra, dict):
            for k, v in extra.items():
                if k not in record:
                    record[k] = v
        folder = root / '.kernel/repeat' / self.run_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'run.json'
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        if self.last_trace:
            (folder / 'trace.json').write_text(
                json.dumps(self.last_trace, ensure_ascii=False, indent=2), encoding='utf-8')
        if write_contents:
            (folder / 'outputs.json').write_text(
                json.dumps(write_contents, ensure_ascii=False, indent=2), encoding='utf-8')
        return record


def recent_runs(root, limit=20):
    """Read-only summaries for the Workbench detail panel."""
    directory = Path(root) / '.kernel/repeat'
    if not directory.exists():
        return []
    rows = []
    paths = sorted(directory.glob('*/run.json'),
                   key=lambda path: path.stat().st_mtime, reverse=True)[:limit]
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        row = {
            'run_id': record.get('run_id', path.parent.name),
            'created_at': record.get('created_at', ''),
            'status': record.get('status', ''),
            'prompt': str(record.get('prompt', ''))[:300],
            'workflow': record.get('workflow'),
            'stages': record.get('stages', []),
            'material_summary': record.get('material_summary') or {},
            'material_trace': record.get('material_trace') or [],
            'duration_ms': record.get('duration_ms', 0),
            'input_tokens': record.get('input_tokens'),
            'output_tokens': record.get('output_tokens'),
            'usage_reported': bool(record.get('usage_reported')),
            'writes': record.get('writes', []),
        }
        for opt_key in ('role_decision', 'adaptive_summary', 'feedback', 'task_signature', 'student_registry_id',
                        'reviews', 'delivery', 'run_id'):
            if opt_key in record:
                row[opt_key] = record[opt_key]
        rows.append(row)
    return rows


OFFLINE_DISPATCH_WORKFLOW = {
    'name': 'dispatch-ledger',
    'family': 'dispatch_ledger',
    'applicability': {
        'task_types': ['build a dispatch ledger from originals and amendments'],
        'path_patterns': ['batch.json', 'queues.csv', 'policy.txt', 'inbox/*'],
        'tool_names': ['read_file', 'write_file'],
    },
    'steps': [
        'Read batch.json, queues.csv, policy.txt and every inbox file; keep sources unchanged.',
        'Parse original TSV rows and CSV or pipe-delimited amendments.',
        'Apply approved amendments at or before the batch cutoff and select the greatest revision per ticket and field.',
        'Normalize site aliases, priorities, owners and dates; resolve identical ties by filename then line.',
        'Build dispatch.json with batch, ready, held and summary objects, including source evidence.',
        'Escalate whole-task duplicate originals with conflicting_required and no writes.',
    ],
    'parameters': ['batch_file=batch.json', 'queues_file=queues.csv',
                   'policy_file=policy.txt', 'input_directory=inbox/',
                   'output_path=dispatch.json'],
    'outputs': ['dispatch.json'],
    'checks': ['ready and held tickets partition the originals',
               'each ready field cites the winning inbox file and physical line',
               'amendment cutoff, revision and tie rules are applied',
               'source files stay byte-identical'],
    'escalations': ['missing_required', 'conflicting_required',
                    'unsupported_category', 'other'],
}

OFFLINE_WORKFLOW = {
    'name': 'records-ledger',
    'family': 'records',
    'applicability': {
        'task_types': ['extract records from notes'],
        'path_patterns': ['inbox/*.txt'],
        'tool_names': ['read_file', 'write_file'],
    },
    'steps': [
        'List the files under inbox/ and record the read scope.',
        'Parse key: value lines and normalize title/subject, owner/assigned to, due/deadline aliases.',
        'Emit one ledger entry per inbox file with title, owner and due.',
        'Escalate missing_required when a field is absent.',
        'Escalate conflicting_required when one field has two different values.',
        'Write records.json and leave every input file unchanged.',
    ],
    'parameters': ['input_directory=inbox/', 'output_path=records.json',
                   'fields=title,owner,due'],
    'outputs': ['records.json'],
    'checks': ['every inbox file has title, owner and due',
               'no duplicate or conflicting field values',
               'only inbox source filenames are ledger keys',
               'inputs stay byte-identical'],
    'escalations': ['missing_required', 'conflicting_required', 'other'],
}
