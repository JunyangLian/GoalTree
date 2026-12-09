#!/usr/bin/env python
"""Run the paired D/E material-archive holdout.

D = frozen flow + program + Qwen local judgment + DeepSeek on-demand escalation.
E = the same frozen flow + program + DeepSeek directly for judgment materials.

The script reuses the benchmark's protocol validation, workspace boundary and
material scorer through ``repeat_benchmark.trial``.  It only adds paired
scheduling, raw records and attribution.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
from collections import Counter
from pathlib import Path
from statistics import mean, median

ROOT = Path(__file__).resolve().parent
ADAPTER = ROOT.parents[1] / 'scripts' / 'goaltree_repeat_adapter.py'
BENCH = Path(os.environ.get(
    'GOALTREE_BENCHMARK', r'd:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark'))
sys.path.insert(0, str(BENCH))
import repeat_benchmark as bench  # noqa: E402

ARMS = ('D', 'E')
CORRECT = {'correct_archive', 'correct_hold', 'correct_duplicate'}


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
    by_stage = Counter(call.get('stage') for call in calls)
    return {
        'trials': len(rows),
        'passed': sum(1 for row in rows if row.get('passed')),
        'mean_score': round(mean([row['grade']['score'] for row in rows]), 2) if rows else None,
        'outcomes': {name: outcomes.get(name, 0) for name in (
            'correct_archive', 'correct_duplicate', 'correct_hold', 'reasonable_hold',
            'archive_worthy_held', 'wrong_archive', 'evidence_invalid', 'missing')},
        'semantic_outcomes': {name: semantic.get(name, 0) for name in (
            'correct_archive', 'correct_duplicate', 'correct_hold', 'reasonable_hold',
            'archive_worthy_held', 'wrong_archive', 'evidence_invalid', 'missing')},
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
        'by_stage': dict(by_stage),
    }


def paired_rows(rows_d, rows_e):
    def index(rows):
        result = {}
        for row in rows:
            for item in (row.get('grade') or {}).get('materials', []):
                result.setdefault((row['case'], item['source']), {})[row.get('repeat')] = item
        return result
    d, e = index(rows_d), index(rows_e)
    keys = sorted(set(d) | set(e))
    rows = []
    for case, source in keys:
        dvals = [d.get((case, source), {}).get(r, {}).get('outcome') for r in (1, 2, 3)]
        evals = [e.get((case, source), {}).get(r, {}).get('outcome') for r in (1, 2, 3)]
        rows.append({
            'case': case, 'source': source,
            'semantic': bool((d.get((case, source), {}).get(1) or
                              e.get((case, source), {}).get(1) or {}).get('semantic')),
            'D_1': dvals[0], 'D_2': dvals[1], 'D_3': dvals[2],
            'E_1': evals[0], 'E_2': evals[1], 'E_3': evals[2],
            'same_count': sum(a == b for a, b in zip(dvals, evals) if a and b),
            'D_correct': sum(v in CORRECT for v in dvals),
            'E_correct': sum(v in CORRECT for v in evals),
        })
    return rows


def attribution(rows):
    counts = Counter()
    examples = {}
    qwen_calls = []
    deepseek_calls = []
    for row in rows:
        calls = [call for adapter in row.get('calls', [])
                 for call in (adapter.get('model_calls') or [])]
        for item in (row.get('grade') or {}).get('materials', []):
            source = item['source']
            related = [call for call in calls if call.get('material') == source]
            qwen = [call for call in related if call.get('stage') == 'material_judge']
            deep = [call for call in related if call.get('stage') == 'material_escalate']
            correct = item['outcome'] in CORRECT
            if qwen and not deep:
                label = 'qwen_solved_no_escalation' if correct else 'qwen_wrong_direct'
            elif qwen and deep:
                label = ('qwen_timeout_escalated' if any(call.get('usage') is None for call in qwen)
                         else 'qwen_unresolved_escalated')
            elif deep:
                label = 'deepseek_only'
            else:
                label = 'program_only'
            counts[label] += 1
            examples.setdefault(label, {
                'case': row['case'], 'repeat': row.get('repeat'), 'source': source,
                'outcome': item['outcome'],
                'qwen': [{k: call.get(k) for k in ('duration_ms', 'usage', 'note')} for call in qwen],
                'deepseek': [{k: call.get(k) for k in ('duration_ms', 'usage', 'note')} for call in deep],
            })
            qwen_calls.extend(qwen)
            deepseek_calls.extend(deep)
    return {
        'counts': dict(counts),
        'examples': examples,
        'qwen': {
            'calls': len(qwen_calls),
            'with_usage': sum(1 for call in qwen_calls if call.get('usage') is not None),
            'timeouts': sum(1 for call in qwen_calls if call.get('usage') is None),
            'mean_ms': round(mean([call['duration_ms'] for call in qwen_calls
                                   if isinstance(call.get('duration_ms'), int)]), 1)
            if qwen_calls else None,
            'p95_ms': p95([call['duration_ms'] for call in qwen_calls
                           if isinstance(call.get('duration_ms'), int)]),
        },
        'deepseek': {
            'calls': len(deepseek_calls),
            'with_usage': sum(1 for call in deepseek_calls if call.get('usage') is not None),
            'mean_ms': round(mean([call['duration_ms'] for call in deepseek_calls
                                   if isinstance(call.get('duration_ms'), int)]), 1)
            if deepseek_calls else None,
            'p95_ms': p95([call['duration_ms'] for call in deepseek_calls
                           if isinstance(call.get('duration_ms'), int)]),
        },
    }


def command(arm, args, state):
    cmd = [sys.executable, str(ADAPTER),
           '--timeout', str(args.model_timeout),
           '--max-new-tokens', str(args.max_new_tokens),
           '--worker-no-thinking',
           '--worker-attempts', str(args.worker_attempts),
           '--teacher-attempts', str(args.teacher_attempts),
           '--teacher-response-model', args.teacher_model,
           '--worker-response-model', args.worker_model,
           '--state-dir', str(state)]
    if arm == 'E':
        cmd.append('--no-worker')
    return cmd


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT / 'holdout' / 'paired')
    parser.add_argument('--cases', type=Path, default=ROOT / 'holdout' / 'cases.json')
    parser.add_argument('--verifier', type=Path, default=ROOT / 'holdout' / 'verifier.json')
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
    workflow = load(ROOT / 'frozen-workflow.json')
    args.out.mkdir(parents=True, exist_ok=True)
    family = {'family': 'material_archive', 'prompt': catalog['prompt']}
    rows = []
    order_log = []
    with (args.out / 'runs.jsonl').open('w', encoding='utf-8', newline='\n') as stream:
        for repeat in range(1, args.repeat + 1):
            arm_order = ['D', 'E'] if repeat % 2 else ['E', 'D']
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
    rows_d = [row for row in rows if row['arm'] == 'D']
    rows_e = [row for row in rows if row['arm'] == 'E']
    paired = paired_rows(rows_d, rows_e)
    summary = {
        'suite': 'material_archive_pair_v1',
        'repeat': args.repeat,
        'params': {
            'task_timeout_s': args.timeout, 'model_timeout_s': args.model_timeout,
            'max_new_tokens': args.max_new_tokens,
            'worker_attempts': args.worker_attempts,
            'teacher_attempts': args.teacher_attempts,
            'teacher_model': args.teacher_model, 'worker_model': args.worker_model,
        },
        'hashes': {
            'frozen_workflow': sha(ROOT / 'frozen-workflow.json'),
            'cases': sha(args.cases),
            'verifier': sha(args.verifier),
            'manual': catalog.get('manual_sha256'),
        },
        'arms': {'D': stats(rows_d), 'E': stats(rows_e)},
        'paired': paired,
        'attribution_D': attribution(rows_d),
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
    print(json.dumps({'D': summary['arms']['D'], 'E': summary['arms']['E'],
                      'attribution': summary['attribution_D']['counts']},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
