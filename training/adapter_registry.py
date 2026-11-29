"""Append-only adapter registry with independent-evaluation gates (P3 interface).

No training, no model loading and no GPU usage happens here. Approval requires a
recorded independent evaluation that is not worse than its baseline; rollback
restores the previously approved adapter. The file is local JSON and is written
atomically.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

SHA256 = re.compile(r'^[a-f0-9]{64}$')
EVAL_FIELDS = {'independent', 'n', 'pass_rate', 'baseline_pass_rate', 'evidence'}
MAX_CONFIG_CHARS = 20000


def _text(value, name, limit=500):
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise ValueError(f'{name} must be a non-empty string of at most {limit} characters')
    return value.strip()


def _rate(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f'{name} must be a number between 0 and 1')
    return float(value)


def _validate_evaluation(evaluation):
    if not isinstance(evaluation, dict):
        raise ValueError('approval needs an independent evaluation object')
    unknown = set(evaluation) - EVAL_FIELDS
    if unknown:
        raise ValueError('unknown evaluation fields: ' + ', '.join(sorted(unknown)))
    if evaluation.get('independent') is not True:
        raise ValueError('approval needs an independent evaluation')
    n = evaluation.get('n')
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError('evaluation.n must be a positive integer')
    passed = _rate(evaluation.get('pass_rate'), 'pass_rate')
    baseline = _rate(evaluation.get('baseline_pass_rate'), 'baseline_pass_rate')
    _text(evaluation.get('evidence'), 'evaluation.evidence', 2000)
    if passed < baseline:
        raise ValueError('adapter approval would regress against its baseline')
    return {'independent': True, 'n': n, 'pass_rate': passed,
            'baseline_pass_rate': baseline, 'evidence': evaluation['evidence'].strip()}


class AdapterRegistry:
    def __init__(self, path):
        self.path = Path(path)
        self.state = self._load()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def _load(self):
        if not self.path.exists():
            return {'schema_version': 1, 'adapters': [], 'events': []}
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('schema_version') != 1:
            raise ValueError('Unsupported adapter registry file')
        if not isinstance(data.get('adapters'), list) or not isinstance(data.get('events'), list):
            raise ValueError('Adapter registry is malformed')
        return data

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + '.tmp')
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + '\n',
                             encoding='utf-8', newline='\n')
        os.replace(temporary, self.path)

    def _event(self, action, adapter_id, reviewer, detail=None):
        self.state['events'].append({'at': self._now(), 'action': action,
                                     'adapter_id': adapter_id, 'reviewer': reviewer,
                                     'detail': detail or {}})

    def _entry(self, adapter_id):
        for adapter in self.state['adapters']:
            if adapter['adapter_id'] == adapter_id:
                return adapter
        raise ValueError('Unknown adapter: ' + str(adapter_id))

    def get(self, adapter_id):
        return dict(self._entry(adapter_id))

    def register(self, adapter_id, *, base_model, adapter_path, dataset_sha256,
                 training_config, evaluation=None):
        adapter_id = _text(adapter_id, 'adapter_id', 200)
        if any(item['adapter_id'] == adapter_id for item in self.state['adapters']):
            raise ValueError('Adapter already registered: ' + adapter_id)
        base_model = _text(base_model, 'base_model', 200)
        adapter_path = _text(adapter_path, 'adapter_path', 500)
        if not isinstance(dataset_sha256, str) or not SHA256.match(dataset_sha256):
            raise ValueError('dataset_sha256 must be 64 lowercase hex characters')
        if not isinstance(training_config, dict):
            raise ValueError('training_config must be an object')
        if len(json.dumps(training_config, ensure_ascii=False)) > MAX_CONFIG_CHARS:
            raise ValueError('training_config exceeds its size budget')
        entry = {
            'adapter_id': adapter_id,
            'base_model': base_model,
            'adapter_path': adapter_path,
            'dataset_sha256': dataset_sha256,
            'training_config': training_config,
            'evaluation': evaluation,
            'status': 'candidate',
            'created_at': self._now(),
            'approved_at': None,
            'reviewer': '',
        }
        self.state['adapters'].append(entry)
        self._event('registered', adapter_id, '')
        self._save()
        return dict(entry)

    def approve(self, adapter_id, *, reviewer):
        reviewer = _text(reviewer, 'reviewer', 120)
        entry = self._entry(adapter_id)
        if entry['status'] == 'approved':
            raise ValueError('Adapter is already approved')
        if entry['status'] == 'rolled_back':
            raise ValueError('Rolled-back adapters need a new registration')
        entry['evaluation'] = _validate_evaluation(entry.get('evaluation'))
        for other in self.state['adapters']:
            if other is not entry and other['status'] == 'approved':
                other['status'] = 'superseded'
        entry['status'] = 'approved'
        entry['approved_at'] = self._now()
        entry['reviewer'] = reviewer
        self._event('approved', adapter_id, reviewer,
                    {'pass_rate': entry['evaluation']['pass_rate']})
        self._save()
        return dict(entry)

    def rollback(self, *, reviewer):
        reviewer = _text(reviewer, 'reviewer', 120)
        approved = [a for a in self.state['adapters'] if a['status'] == 'approved']
        if not approved:
            raise ValueError('No approved adapter to roll back')
        current = max(approved, key=lambda item: item.get('approved_at') or '')
        current['status'] = 'rolled_back'
        current['reviewer'] = reviewer
        previous = [a for a in self.state['adapters']
                    if a is not current and a['status'] == 'superseded' and a.get('approved_at')]
        restored = max(previous, key=lambda item: item['approved_at']) if previous else None
        if restored is not None:
            restored['status'] = 'approved'
            restored['reviewer'] = reviewer
        self._event('rolled_back', current['adapter_id'], reviewer,
                    {'restored': restored['adapter_id'] if restored else None})
        self._save()
        return dict(restored) if restored else None

    def approved(self):
        for adapter in self.state['adapters']:
            if adapter['status'] == 'approved':
                return dict(adapter)
        return None
