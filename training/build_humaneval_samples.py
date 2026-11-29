"""Convert HumanEval canonical solutions into verified SFT samples.

Each sample asks for one function and targets the canonical solution. A sample is
kept only after its own HumanEval `check` passes in a pristine unittest run.
"""
from __future__ import annotations

import argparse
import gzip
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

from training.validate_sft import validate_samples  # noqa: E402

VERIFY_COMMAND = 'python -B -m unittest discover -v'


def module_name(task):
    return 'he_' + re.sub(r'[^a-zA-Z0-9_]', '_', task['task_id'].split('/')[-1]) + '.py'


def full_solution(task):
    prompt = task['prompt']
    if not prompt.endswith('\n'):
        prompt += '\n'
    return prompt + task['canonical_solution']


def unittest_source(task):
    return ('import unittest\n'
            f"from {module_name(task)[:-3]} import {task['entry_point']}\n\n"
            + task['test'] +
            '\n\nclass HumanEvalCase(unittest.TestCase):\n'
            '    def test_candidate(self):\n'
            f"        check({task['entry_point']})\n\n"
            "if __name__ == '__main__':\n"
            '    unittest.main()\n')


def verify_task(task):
    module = module_name(task)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / module).write_text(full_solution(task), encoding='utf-8')
        (root / 'test_case.py').write_text(unittest_source(task), encoding='utf-8')
        try:
            process = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-v'],
                                     cwd=root, capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return False, 'timeout'
        output = (process.stdout + process.stderr).decode('utf-8', errors='replace')
        return process.returncode == 0, output[-600:]


def load_tasks(path):
    path = Path(path)
    if path.suffix == '.gz':
        text = gzip.open(path, 'rt', encoding='utf-8').read()
    else:
        text = path.read_text(encoding='utf-8')
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def build_samples(tasks, holdout_every=7):
    samples, skipped = [], []
    for index, task in enumerate(tasks):
        passed, output = verify_task(task)
        if not passed:
            skipped.append({'task_id': task['task_id'], 'reason': 'canonical_failed',
                            'output_tail': output})
            continue
        number = int(task['task_id'].split('/')[-1])
        cohort = 'holdout' if number % holdout_every == 0 else 'train'
        module = module_name(task)
        solution = full_solution(task)
        samples.append({
            'task_id': 'humaneval_' + task['task_id'].split('/')[-1],
            'cohort': cohort,
            'source': {'run_id': 'humaneval_canonical_' + task['task_id'].split('/')[-1],
                       'trace_sha256': hashlib.sha256(task['test'].encode('utf-8')).hexdigest(),
                       'verifier': VERIFY_COMMAND},
            'input': {'prompt': task['prompt'], 'files': {module: task['prompt']}},
            'target': {'editable_file': module, 'content': solution},
            'verified': True,
        })
    errors, counts = validate_samples(samples)
    return samples, {'samples': len(samples), **counts, 'skipped': skipped, 'errors': errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='HumanEval.jsonl or .jsonl.gz')
    parser.add_argument('--out', required=True)
    parser.add_argument('--holdout-every', type=int, default=7)
    args = parser.parse_args(argv)
    samples, summary = build_samples(load_tasks(args.source), args.holdout_every)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(''.join(json.dumps(sample, ensure_ascii=False) + '\n' for sample in samples),
                   encoding='utf-8', newline='\n')
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary['errors'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
