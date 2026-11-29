"""Build repair-format SFT samples from HumanEval by deterministic mutation.

Each sample contains a syntactically valid buggy module, the original HumanEval
tests, and the canonical corrected module. A mutation is kept only when the buggy
module fails the tests and the canonical module passes them.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.build_humaneval_samples import (full_solution, load_tasks,  # noqa: E402
                                              module_name, unittest_source)
from training.validate_sft import validate_samples  # noqa: E402

MUTATIONS = (
    ('eq', lambda code: code.replace('==', '!=', 1)),
    ('ne', lambda code: code.replace('!=', '==', 1)),
    ('lt', lambda code: code.replace('<', '>', 1)),
    ('gt', lambda code: code.replace('>', '<', 1)),
    ('plus', lambda code: code.replace('+', '-', 1)),
    ('minus', lambda code: code.replace('-', '+', 1)),
    ('and', lambda code: re.sub(r'\band\b', 'or', code, count=1)),
    ('or', lambda code: re.sub(r'\bor\b', 'and', code, count=1)),
    ('true', lambda code: code.replace('True', 'False', 1)),
    ('false', lambda code: code.replace('False', 'True', 1)),
    ('not', lambda code: code.replace('return ', 'return not ', 1)),
)


def _run_tests(task, code):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / module_name(task)).write_text(code, encoding='utf-8')
        (root / 'test_case.py').write_text(unittest_source(task), encoding='utf-8')
        try:
            process = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-v'],
                                     cwd=root, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return False
        return process.returncode == 0


def mutate(task):
    fixed = full_solution(task)
    if not _run_tests(task, fixed):
        return None
    for name, mutate_code in MUTATIONS:
        candidate = mutate_code(fixed)
        if candidate == fixed:
            continue
        try:
            ast.parse(candidate)
        except SyntaxError:
            continue
        if not _run_tests(task, candidate):
            return name, candidate
    return None


def build_samples(tasks, holdout_every=7):
    samples, skipped = [], []
    for task in tasks:
        mutation = mutate(task)
        if mutation is None:
            skipped.append({'task_id': task['task_id'], 'reason': 'no_failing_mutation'})
            continue
        name, buggy = mutation
        number = int(task['task_id'].split('/')[-1])
        cohort = 'holdout' if number % holdout_every == 0 else 'train'
        module = module_name(task)
        samples.append({
            'task_id': 'humaneval_repair_' + task['task_id'].split('/')[-1],
            'cohort': cohort,
            'source': {'run_id': f"humaneval_mutation_{task['task_id'].split('/')[-1]}_{name}",
                       'trace_sha256': hashlib.sha256(buggy.encode('utf-8')).hexdigest(),
                       'verifier': 'python -B -m unittest discover -v'},
            'input': {'prompt': task['prompt'] + '\nFix the bug and return the complete corrected file.',
                      'files': {module: buggy, 'test_case.py': unittest_source(task)}},
            'target': {'editable_file': module, 'content': full_solution(task)},
            'verified': True,
        })
    errors, counts = validate_samples(samples)
    return samples, {'samples': len(samples), **counts, 'skipped': skipped, 'errors': errors}


def suite_tasks(samples):
    tasks = []
    for sample in samples:
        if sample['cohort'] != 'holdout':
            continue
        tasks.append({
            'id': sample['task_id'],
            'cohort': 'holdout',
            'category': 'single_file_repair',
            'files': sample['input']['files'],
            'prompt': sample['input']['prompt'],
            'editable_files': [sample['target']['editable_file']],
            'expected_tests': 1,
        })
    return tasks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--suite', default=None, help='Optional holdout tasks.json directory')
    parser.add_argument('--holdout-every', type=int, default=7)
    args = parser.parse_args(argv)
    samples, summary = build_samples(load_tasks(args.source), args.holdout_every)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(''.join(json.dumps(sample, ensure_ascii=False) + '\n' for sample in samples),
                   encoding='utf-8', newline='\n')
    if args.suite:
        suite = Path(args.suite)
        suite.mkdir(parents=True, exist_ok=True)
        tasks = suite_tasks(samples)
        (suite / 'tasks.json').write_text(
            json.dumps({'schema_version': 1, 'tasks': tasks}, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8', newline='\n')
        summary['suite_tasks'] = len(tasks)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary['errors'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
