"""Build verified SFT samples from one evaluation output directory.

A row is accepted only when the evaluation runner marked it passed (the pristine
external verifier, not the model's claim). The target is the final workspace file
from that run, the source carries the real run ID and trace SHA256, and the
sample is immediately checked by ``training/validate_sft.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.validate_sft import validate_samples  # noqa: E402

VERIFY_COMMAND = 'python -B -m unittest discover -v'


def _json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _run_dir(workspace):
    runs = Path(workspace) / '.pico' / 'runs'
    candidates = [path for path in runs.iterdir() if (path / 'trace.jsonl').is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path / 'trace.jsonl').stat().st_mtime)


def build_samples(eval_root, suite, mode='small-executor', cohort='all', allow_multiple=False):
    eval_root = Path(eval_root)
    suite = Path(suite)
    tasks = {task['id']: task for task in _json(suite / 'tasks.json')['tasks']}
    rows = [json.loads(line) for line in (eval_root / 'runs.jsonl').read_text(
        encoding='utf-8').splitlines() if line.strip()]
    samples, skipped, seen = [], [], set()
    for row in rows:
        if row.get('mode') != mode or row.get('passed') is not True:
            continue
        task = tasks.get(row.get('task_id'))
        if task is None:
            skipped.append({'task_id': row.get('task_id'), 'reason': 'unknown_task'})
            continue
        sample_cohort = 'train' if task['cohort'] == 'dev' else 'holdout'
        if cohort != 'all' and sample_cohort != cohort:
            continue
        workspace = eval_root / 'runs' / f"{mode}-{task['id']}-r{row.get('repeat', 0)}" / 'workspace'
        run_dir = _run_dir(workspace) if workspace.is_dir() else None
        key = (task['id'], sample_cohort, run_dir.name if allow_multiple and run_dir else '')
        if key in seen:
            skipped.append({'task_id': task['id'], 'reason': 'duplicate_run'})
            continue
        module = task['editable_files'][0]
        target = workspace / module
        if run_dir is None or not target.is_file():
            skipped.append({'task_id': task['id'], 'reason': 'missing_run_or_target'})
            continue
        samples.append({
            'task_id': task['id'],
            'cohort': sample_cohort,
            'source': {
                'run_id': run_dir.name,
                'trace_sha256': hashlib.sha256((run_dir / 'trace.jsonl').read_bytes()).hexdigest(),
                'verifier': VERIFY_COMMAND,
            },
            'input': {'prompt': task['prompt'], 'files': task['files']},
            'target': {'editable_file': module,
                       'content': target.read_text(encoding='utf-8', errors='replace')},
            'verified': True,
        })
        seen.add(key)
    errors, counts = validate_samples(samples)
    return samples, {'samples': len(samples), **counts, 'skipped': skipped, 'errors': errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--eval-root', required=True,
                        help='Directory containing runs.jsonl and runs/<mode>-<task>-r<k>/')
    parser.add_argument('--suite', default=str(ROOT / 'benchmarks' / 'small_model_v1'))
    parser.add_argument('--mode', default='small-executor')
    parser.add_argument('--cohort', choices=('all', 'train', 'holdout'), default='all')
    parser.add_argument('--allow-multiple', action='store_true',
                        help='Keep one verified sample per run instead of one per task')
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    samples, summary = build_samples(args.eval_root, args.suite, args.mode, args.cohort,
                                     args.allow_multiple)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(''.join(json.dumps(sample, ensure_ascii=False) + '\n' for sample in samples),
                   encoding='utf-8', newline='\n')
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not summary['errors'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
