"""Summarize an evaluation directory with P2 failure classes, P4 rewards and P5 routes.

Host-side only: it reads real run records and files, applies the deterministic
reward gate and routing policy, and writes a JSON report. No model calls.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.routing import RouteInputs, decide  # noqa: E402
from training.grpo_reward import score_run  # noqa: E402

IGNORED_PARTS = {'.pico', '__pycache__', '.pytest_cache'}


def _changed_paths(workspace, task_files):
    changed = []
    if not workspace.is_dir():
        return changed
    for path in workspace.rglob('*'):
        if not path.is_file() or any(part in IGNORED_PARTS for part in path.relative_to(workspace).parts):
            continue
        relative = path.relative_to(workspace).as_posix()
        if task_files.get(relative) != path.read_text(encoding='utf-8', errors='replace'):
            changed.append(relative)
    return changed


def build_report(eval_root, suite):
    eval_root = Path(eval_root)
    tasks = {task['id']: task for task in json.loads(
        (Path(suite) / 'tasks.json').read_text(encoding='utf-8'))['tasks']}
    rows = [json.loads(line) for line in (eval_root / 'runs.jsonl').read_text(
        encoding='utf-8').splitlines() if line.strip()]
    records = []
    for row in rows:
        task = tasks.get(row.get('task_id'))
        if task is None:
            continue
        workspace = eval_root / 'runs' / f"{row.get('mode')}-{task['id']}-r{row.get('repeat', 0)}" / 'workspace'
        changed = _changed_paths(workspace, task['files'])
        editable = task['editable_files']
        frozen = [name for name in task['files'] if name not in editable]
        reward = score_run({**row, 'changed_paths': changed},
                           editable_paths=editable, frozen_test_paths=frozen)
        repeated = sum(1 for other in rows
                       if other.get('task_id') == row.get('task_id')
                       and other.get('passed') is not True
                       and other.get('repeat', 0) < row.get('repeat', 0))
        route = decide(RouteInputs(
            task_type='single_file_repair' if len(editable) == 1 else 'multi_file',
            student_success=row.get('passed') is True,
            failure_class=str(row.get('failure_class') or 'unknown'),
            teacher_intervention=bool(row.get('teacher_intervention')),
            verify_passed=row.get('passed') is True,
            repeated_failures=repeated,
        ))
        records.append({
            'task_id': task['id'],
            'cohort': task['cohort'],
            'repeat': row.get('repeat', 0),
            'passed': row.get('passed') is True,
            'failure_class': row.get('failure_class', ''),
            'changed_paths': changed,
            'reward': {'eligible': reward.eligible, 'reward': reward.reward, 'reason': reward.reason},
            'route': {'action': route.action, 'reason': route.reason,
                      'counts_as_student': route.counts_as_student},
        })
    eligible = [record for record in records if record['reward']['eligible']]
    rewards = {}
    routes = {}
    for record in records:
        key = record['reward']['reason']
        rewards[key] = rewards.get(key, 0) + 1
        action = record['route']['action']
        routes[action] = routes.get(action, 0) + 1
    summary = {
        'runs': len(records),
        'eligible': len(eligible),
        'ineligible': len(records) - len(eligible),
        'mean_reward': (sum(record['reward']['reward'] for record in eligible) / len(eligible)
                        if eligible else None),
        'reward_reasons': dict(sorted(rewards.items())),
        'routes': dict(sorted(routes.items())),
    }
    return {'runs': records, 'summary': summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--eval-root', required=True)
    parser.add_argument('--suite', default=str(ROOT / 'benchmarks' / 'small_model_v1'))
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    report = build_report(args.eval_root, args.suite)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                   encoding='utf-8', newline='\n')
    print(json.dumps(report['summary'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
