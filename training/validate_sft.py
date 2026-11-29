"""Validate verified SFT samples against training/sft_schema.json.

Standard library only: this is a data gate, not a training runtime. It rejects
unverified, oversized or duplicated samples, and refuses task IDs that appear in
both the train and holdout cohorts.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

MAX_PROMPT_CHARS = 20000
MAX_FILE_CHARS = 40000
MAX_SAMPLE_CHARS = 60000
SHA256 = re.compile(r'^[a-f0-9]{64}$')
SAMPLE_FIELDS = {'task_id', 'cohort', 'source', 'input', 'target', 'verified'}


def _string(value, name, errors, limit=None):
    if type(value) is not str or not value.strip():
        errors.append(f'{name} must be a non-empty string')
        return
    if limit and len(value) > limit:
        errors.append(f'{name} exceeds {limit} characters')


def validate_sample(sample):
    errors = []
    if not isinstance(sample, dict):
        return ['sample must be an object']
    unknown = set(sample) - SAMPLE_FIELDS
    missing = SAMPLE_FIELDS - set(sample)
    if unknown:
        errors.append('unknown fields: ' + ', '.join(sorted(unknown)))
    if missing:
        errors.append('missing fields: ' + ', '.join(sorted(missing)))
        return errors
    _string(sample['task_id'], 'task_id', errors, 200)
    if sample['cohort'] not in {'train', 'holdout'}:
        errors.append('cohort must be train or holdout')
    if sample['verified'] is not True:
        errors.append('verified must be true')

    source = sample['source']
    if not isinstance(source, dict):
        errors.append('source must be an object')
    else:
        unknown = set(source) - {'run_id', 'trace_sha256', 'verifier'}
        if unknown:
            errors.append('unknown source fields: ' + ', '.join(sorted(unknown)))
        _string(source.get('run_id'), 'source.run_id', errors, 200)
        _string(source.get('verifier'), 'source.verifier', errors, 2000)
        if source.get('trace_sha256') and not SHA256.match(str(source['trace_sha256'])):
            errors.append('source.trace_sha256 must be 64 lowercase hex characters')

    data = sample['input']
    if not isinstance(data, dict):
        errors.append('input must be an object')
        data = {}
    else:
        unknown = set(data) - {'prompt', 'files'}
        if unknown:
            errors.append('unknown input fields: ' + ', '.join(sorted(unknown)))
        _string(data.get('prompt'), 'input.prompt', errors, MAX_PROMPT_CHARS)
        files = data.get('files')
        if not isinstance(files, dict) or not 1 <= len(files) <= 16:
            errors.append('input.files must contain 1..16 files')
            files = {}
        for name, content in files.items():
            _string(name, 'input.files key', errors, 200)
            _string(content, f'input.files[{name}]', errors, MAX_FILE_CHARS)

    target = sample['target']
    if not isinstance(target, dict):
        errors.append('target must be an object')
        target = {}
    else:
        unknown = set(target) - {'editable_file', 'content'}
        if unknown:
            errors.append('unknown target fields: ' + ', '.join(sorted(unknown)))
        _string(target.get('editable_file'), 'target.editable_file', errors, 200)
        _string(target.get('content'), 'target.content', errors, MAX_FILE_CHARS)
        editable = target.get('editable_file')
        if editable and isinstance(data.get('files'), dict) and editable not in data['files']:
            errors.append('target.editable_file must be one of input.files')
    if len(json.dumps(sample, ensure_ascii=False)) > MAX_SAMPLE_CHARS:
        errors.append(f'sample exceeds {MAX_SAMPLE_CHARS} characters')
    return errors


def validate_samples(samples):
    errors = []
    counts = {'train': 0, 'holdout': 0}
    seen = {'train': set(), 'holdout': set()}
    tasks_by_cohort = {'train': set(), 'holdout': set()}
    for index, sample in enumerate(samples, 1):
        sample_errors = validate_sample(sample)
        for message in sample_errors:
            errors.append(f'line {index}: {message}')
        if sample_errors or not isinstance(sample, dict):
            continue
        cohort, task_id = sample['cohort'], sample['task_id']
        run_id = sample['source']['run_id']
        counts[cohort] += 1
        # The same task may have several independently verified solutions; the
        # run identity is what must be unique, not the task id.
        if (task_id, run_id) in seen[cohort]:
            errors.append(f'line {index}: duplicate task_id/run_id {task_id!r}/{run_id!r} in {cohort}')
        seen[cohort].add((task_id, run_id))
        tasks_by_cohort[cohort].add(task_id)
    leaked = tasks_by_cohort['train'] & tasks_by_cohort['holdout']
    for task_id in sorted(leaked):
        errors.append(f'task_id {task_id!r} appears in both train and holdout')
    return errors, counts


def load_jsonl(path):
    samples = []
    for line_number, line in enumerate(Path(path).read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            samples.append(json.loads(line))
        except ValueError as exc:
            raise ValueError(f'line {line_number}: invalid JSON: {exc}') from exc
    return samples


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('samples', help='JSONL file of verified SFT samples')
    args = parser.parse_args(argv)
    try:
        samples = load_jsonl(args.samples)
    except (OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 2
    errors, counts = validate_samples(samples)
    print(json.dumps({'samples': len(samples), **counts, 'errors': errors},
                     ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == '__main__':
    raise SystemExit(main())
