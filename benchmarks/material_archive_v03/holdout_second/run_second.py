#!/usr/bin/env python
"""Run the paired E vs E+second-review material-archive holdout.

E  = frozen flow + program + DeepSeek on-demand escalation only
E2 = the same first-round configuration plus one targeted second judgment for
     qualifying ``insufficient_evidence`` holds.

Both arms share the frozen workflow, cases, verifier, model parameters and
trigger implementation.  Runs are interleaved per repeat and use independent
adapter state directories.  Raw adapter rows, per-material outcomes, paired
outcomes and the second-review attribution are all written under ``paired/``.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parent
ADAPTER = ROOT.parents[2] / 'scripts' / 'goaltree_repeat_adapter.py'
BENCH = Path(os.environ.get(
    'GOALTREE_BENCHMARK', r'd:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark'))
sys.path.insert(0, str(BENCH))
import repeat_benchmark as bench  # noqa: E402

ARMS = ('E', 'E2')
CORRECT = {'correct_archive', 'correct_hold', 'correct_duplicate'}
OUTCOMES = ('correct_archive', 'correct_duplicate', 'correct_hold', 'reasonable_hold',
            'archive_worthy_held', 'wrong_archive', 'evidence_invalid', 'missing')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def p95(values):
    if not values:
        return None
    values = sorted(values)
    index = min(len(values) - 1, max(0, math.ceil(0.95 * len(values)) - 1))
    return values[index]


def flatten_calls(rows):
    return [call for row in rows for adapter in row.get('calls', [])
            for call in (adapter.get('model_calls') or [])]


def material_rows(rows):
    return [item for row in rows for item in (row.get('grade') or {}).get('materials', [])]


def stats(rows):
    materials = material_rows(rows)
    outcomes = Counter(item['outcome'] for item in materials)
    semantic = Counter(item['outcome'] for item in materials if item.get('semantic'))
    times = [row.get('duration_ms') for row in rows if isinstance(row.get('duration_ms'), int)]
    calls = flatten_calls(rows)
    known = [call['usage'] for call in calls if call.get('usage') is not None]
    by_model = {}
    for call in calls:
        model = call.get('model') or 'unknown'
        entry = by_model.setdefault(model, {'calls': 0, 'with_usage': 0,
                                            'input_tokens': 0, 'output_tokens': 0,
                                            'durations': []})
        entry['calls'] += 1
        if isinstance(call.get('duration_ms'), int):
            entry['durations'].append(call['duration_ms'])
        if call.get('usage') is not None:
            entry['with_usage'] += 1
            entry['input_tokens'] += call['usage']['input_tokens']
            entry['output_tokens'] += call['usage']['output_tokens']
    for entry in by_model.values():
        durations = entry.pop('durations')
        entry['mean_ms'] = round(mean(durations), 1) if durations else None
    return {
        'trials': len(rows),
        'passed': sum(1 for row in rows if row.get('passed')),
        'mean_score': round(mean([row['grade']['score'] for row in rows]), 2) if rows else None,
        'outcomes': {name: outcomes.get(name, 0) for name in OUTCOMES},
        'semantic_outcomes': {name: semantic.get(name, 0) for name in OUTCOMES},
        'mean_ms': round(mean(times), 1) if times else None,
        'median_ms': median(times) if times else None,
        'p95_ms': p95(times),
        'min_ms': min(times) if times else None,
        'max_ms': max(times) if times else None,
        'total_ms': sum(times),
        'calls': len(calls),
        'calls_with_usage': len(known),
        'usage_coverage': round(100 * len(known) / len(calls), 2) if calls else None,
        'input_tokens': sum(item['input_tokens'] for item in known) if known else None,
        'output_tokens': sum(item['output_tokens'] for item in known) if known else None,
        'by_model': by_model,
        'by_stage': dict(Counter(call.get('stage') for call in calls)),
    }


def per_material(rows):
    result = {}
    for row in rows:
        for item in (row.get('grade') or {}).get('materials', []):
            result[(row['case'], row.get('repeat'), item['source'])] = item
    return result


def second_calls(rows):
    calls = {}
    for row in rows:
        if row.get('arm') != 'E2':
            continue
        for adapter in row.get('calls', []):
            for call in (adapter.get('model_calls') or []):
                if call.get('stage') == 'material_second':
                    calls[(row['case'], row.get('repeat'), call.get('material'))] = call
    return calls


def paired_rows(rows):
    by_arm = {arm: per_material([row for row in rows if row['arm'] == arm]) for arm in ARMS}
    triggers = second_calls(rows)
    keys = sorted(set(by_arm['E']) | set(by_arm['E2']))
    output = []
    for case, repeat, source in keys:
        e = by_arm['E'].get((case, repeat, source), {})
        e2 = by_arm['E2'].get((case, repeat, source), {})
        triggered = (case, repeat, source) in triggers
        e_ok, e2_ok = e.get('outcome') in CORRECT, e2.get('outcome') in CORRECT
        e_actual, e2_actual = e.get('actual') or '', e2.get('actual') or ''
        output.append({
            'case': case, 'repeat': repeat, 'source': source,
            'semantic': bool(e.get('semantic') or e2.get('semantic')),
            'E': e.get('outcome'), 'E2': e2.get('outcome'),
            'E_actual': e_actual, 'E2_actual': e2_actual,
            'expected': e.get('expected') or e2.get('expected'),
            'triggered': triggered,
            'recovered_hold': bool(triggered and e_actual == 'held'
                                   and e2_actual == 'archived' and e2_ok),
            'corrected_wrong_archive': bool(triggered and e_actual == 'archived'
                                            and e2_actual == 'held' and e2_ok),
            'kept_correct_hold': bool(triggered and e_actual == 'held'
                                      and e2_actual == 'held' and e_ok),
            'harmful': bool(triggered and e_ok and not e2_ok),
            'still_wrong': bool(triggered and not e2_ok),
            'E_ok': e_ok, 'E2_ok': e2_ok,
            'E_category': e.get('actual_category'), 'E2_category': e2.get('actual_category'),
        })
    return output


def second_stats(paired):
    triggered = [row for row in paired if row['triggered']]
    e_holds = [row for row in paired if row['E_actual'] == 'held']
    return {
        'triggered': len(triggered),
        'triggered_materials': sorted({row['source'] for row in triggered}),
        'first_round_holds_E': len(e_holds),
        'trigger_share_of_E_holds': round(100 * len(triggered) / len(e_holds), 2) if e_holds else None,
        'recovered_hold': sum(row['recovered_hold'] for row in triggered),
        'corrected_wrong_archive': sum(row['corrected_wrong_archive'] for row in triggered),
        'kept_correct_hold': sum(row['kept_correct_hold'] for row in triggered),
        'harmful': sum(row['harmful'] for row in triggered),
        'still_wrong': sum(row['still_wrong'] for row in triggered),
        'hit_rate': round(100 * sum(row['recovered_hold'] for row in triggered) / len(triggered), 2)
        if triggered else None,
        'extra_calls': len(triggered),
    }


def attribution(rows):
    counts = Counter()
    examples = {}
    for row in rows:
        calls = [call for adapter in row.get('calls', [])
                 for call in (adapter.get('model_calls') or [])]
        for item in (row.get('grade') or {}).get('materials', []):
            related = [call for call in calls if call.get('material') == item['source']]
            second = [call for call in related if call.get('stage') == 'material_second']
            escalate = [call for call in related if call.get('stage') == 'material_escalate']
            correct = item['outcome'] in CORRECT
            actual = item.get('actual') or ''
            if second:
                label = 'second_resolved_archive' if correct and actual == 'archived' else \
                    'second_kept_hold' if actual == 'held' else 'second_wrong'
            elif escalate:
                label = 'deepseek_first_resolved' if correct and actual == 'archived' else \
                    'deepseek_first_held'
            else:
                label = 'program_only'
            counts[label] += 1
            examples.setdefault(label, {
                'case': row['case'], 'repeat': row.get('repeat'), 'source': item['source'],
                'outcome': item['outcome'],
                'second': [{k: call.get(k) for k in ('duration_ms', 'usage', 'note')}
                           for call in second],
                'escalate': [{k: call.get(k) for k in ('duration_ms', 'usage', 'note')}
                             for call in escalate],
            })
    return {'counts': dict(counts), 'examples': examples}


def command(arm, args, state):
    cmd = [sys.executable, str(ADAPTER),
           '--timeout', str(args.model_timeout),
           '--max-new-tokens', str(args.max_new_tokens),
           '--worker-no-thinking',
           '--worker-attempts', str(args.worker_attempts),
           '--teacher-attempts', str(args.teacher_attempts),
           '--teacher-response-model', args.teacher_model,
           '--worker-response-model', args.worker_model,
           '--state-dir', str(state),
           '--no-worker']
    if arm == 'E2':
        cmd.append('--second-review')
    return cmd


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT / 'paired')
    parser.add_argument('--cases', type=Path, default=ROOT / 'cases.json')
    parser.add_argument('--verifier', type=Path, default=ROOT / 'verifier.json')
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--model-timeout', type=int, default=60)
    parser.add_argument('--max-new-tokens', type=int, default=16384)
    parser.add_argument('--worker-attempts', type=int, default=1)
    parser.add_argument('--teacher-attempts', type=int, default=1)
    parser.add_argument('--teacher-model', default='deepseek-v4-1-flash-261017')
    parser.add_argument('--worker-model', default='Qwen/Qwen3.5-4B')
    args = parser.parse_args(argv)
    catalog = load(args.cases)
    verifier = load(args.verifier)
    workflow = load(ROOT.parent / 'frozen-workflow.json')
    args.out.mkdir(parents=True, exist_ok=True)
    config = {
        'suite': 'material_archive_second_review_v1',
        'started_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'arms': {'E': 'frozen + program + DeepSeek escalation',
                 'E2': 'E + one targeted second judgment for qualifying holds'},
        'params': {
            'repeat': args.repeat, 'task_timeout_s': args.timeout,
            'model_timeout_s': args.model_timeout,
            'max_new_tokens': args.max_new_tokens,
            'worker_attempts': args.worker_attempts,
            'teacher_attempts': args.teacher_attempts,
            'teacher_model': args.teacher_model, 'worker_model': args.worker_model,
        },
        'hashes': {
            'frozen_workflow': sha(ROOT.parent / 'frozen-workflow.json'),
            'cases': sha(args.cases),
            'verifier': sha(args.verifier),
            'manual': catalog.get('manual_sha256'),
            'material_flow': sha(ROOT.parents[2] / 'pico' / 'material_flow.py'),
            'repeatable': sha(ROOT.parents[2] / 'pico' / 'repeatable.py'),
        },
    }
    (args.out / 'run_config.json').write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    family = {'family': 'material_archive', 'prompt': catalog['prompt']}
    rows = []
    order_log = []
    with (args.out / 'runs.jsonl').open('w', encoding='utf-8', newline='\n') as stream:
        for repeat in range(1, args.repeat + 1):
            arm_order = ['E', 'E2'] if repeat % 2 else ['E2', 'E']
            cases = catalog['cases'] if repeat % 2 else list(reversed(catalog['cases']))
            for case in cases:
                for arm in arm_order:
                    state = args.out / ('_state_' + arm)
                    state.mkdir(parents=True, exist_ok=True)
                    row, _ = bench.trial(
                        family, case, verifier[case['id']], stage='execute', mode='reuse',
                        workflow=workflow, command=command(arm, args, state),
                        timeout=args.timeout)
                    row.update({'arm': arm, 'batch': case['id'],
                                'repeat': repeat, 'order': arm_order})
                    rows.append(row)
                    order_log.append({'repeat': repeat, 'case': case['id'],
                                      'arm': arm, 'order': arm_order})
                    stream.write(json.dumps(row, ensure_ascii=False) + '\n')
                    stream.flush()
                    print(('PASS' if row.get('passed') else 'FAIL'),
                          arm, case['id'], 'repeat', repeat, row['grade']['score'], flush=True)
    rows_e = [row for row in rows if row['arm'] == 'E']
    rows_e2 = [row for row in rows if row['arm'] == 'E2']
    paired = paired_rows(rows)
    summary = {
        'suite': config['suite'],
        'config': config,
        'arms': {'E': stats(rows_e), 'E2': stats(rows_e2)},
        'second': second_stats(paired),
        'paired': paired,
        'attribution': {'E': attribution(rows_e), 'E2': attribution(rows_e2)},
        'order_log': order_log,
    }
    (args.out / 'summary.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    with (args.out / 'per-material.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        fields = ['arm', 'case', 'repeat', 'source', 'semantic', 'expected', 'actual',
                  'outcome', 'passed', 'detail', 'evidence_ok', 'actual_category',
                  'actual_archive_path']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            for item in (row.get('grade') or {}).get('materials', []):
                writer.writerow({'arm': row['arm'], 'case': row['case'],
                                 'repeat': row.get('repeat'), **item})
    with (args.out / 'paired.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(paired[0].keys()) if paired else ['case'])
        writer.writeheader()
        writer.writerows(paired)
    print(json.dumps({
        'E': summary['arms']['E'], 'E2': summary['arms']['E2'],
        'second': summary['second'],
        'attribution_E2': summary['attribution']['E2']['counts'],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
