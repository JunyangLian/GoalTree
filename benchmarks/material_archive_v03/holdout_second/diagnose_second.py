#!/usr/bin/env python
"""Diagnose whether the second-review gain comes from content or one more call.

Candidates are fixed from the formal run's actual first-round holds.  Each
candidate is asked twice with the same model, temperature, timeout and output
limit, one call per variant:

  repeat    the original escalation request again (same prompt, same context);
  targeted  the targeted second-review prompt with the first hold reason,
            first response, and body-derived trigger clues.

The only intended difference is prompt content; call count is identical.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parent
CODE = ROOT.parents[2]
sys.path.insert(0, str(CODE))
from pico.material_flow import (  # noqa: E402
    _material_context, _second_trigger, _validate_decision, compile_material_flow)
from pico.providers.clients import OpenAICompatibleModelClient  # noqa: E402
from pico.repeatable import (  # noqa: E402
    RepeatableRunner, _json_object, _stage_usage)

CANDIDATES = ('sr10', 'sr16', 'sr19', 'sr22')


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def p95(values):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, max(0, int(0.95 * len(values)) - 1))]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--model', default=os.environ.get(
        'GOALTREE_TEACHER_MODEL', 'deepseek-v4-1-flash-261017'))
    parser.add_argument('--base-url', default=os.environ.get(
        'GOALTREE_TEACHER_BASE_URL', 'https://ark.cn-beijing.volces.com/api/v3'))
    parser.add_argument('--max-new-tokens', type=int, default=16384)
    parser.add_argument('--timeout', type=int, default=60)
    parser.add_argument('--out', type=Path, default=ROOT / 'diagnosis.json')
    args = parser.parse_args(argv)
    catalog = load(ROOT / 'cases.json')
    verifier = load(ROOT / 'verifier.json')
    workflow = load(ROOT.parent / 'frozen-workflow.json')
    spec = compile_material_flow(workflow['executable'])
    materials = {}
    expected = {}
    for case in catalog['cases']:
        index = {}
        for line in case['files']['index.tsv'].splitlines()[1:]:
            batch, source, title, label = line.split('\t')
            index[source] = {'title': title, 'label': label}
        for name, body in case['files'].items():
            if name.startswith('materials/'):
                materials[name.split('/')[-1][:-4]] = {
                    'source': name, 'body': body, **index[name]}
        for source, item in verifier[case['id']]['materials'].items():
            expected[source.split('/')[-1][:-4]] = item
    client = OpenAICompatibleModelClient(
        model=args.model, base_url=args.base_url,
        api_key=os.environ['GOALTREE_TEACHER_KEY'], temperature=0.2,
        timeout=args.timeout, api_format='chat_completions')
    rows = []
    for repeat in range(1, args.repeats + 1):
        for name in CANDIDATES:
            entry = materials[name]
            context = _material_context(spec, {**entry, 'body': entry['body']})
            trigger = _second_trigger(spec, entry['body'], 'insufficient_evidence')
            first = {'needs_review': True, 'reason': 'insufficient_evidence'}
            prompts = {
                'repeat': RepeatableRunner._material_escalate_prompt(context, {
                    'reason': 'insufficient_evidence', 'worker': None}),
                'targeted': RepeatableRunner._material_second_prompt(context, {
                    'first_reason': 'insufficient_evidence', 'first': first,
                    'trigger': trigger}),
            }
            order = ('repeat', 'targeted') if repeat % 2 else ('targeted', 'repeat')
            for arm in order:
                started = time.monotonic()
                error = ''
                response = None
                try:
                    text = client.complete(prompts[arm], args.max_new_tokens)
                    response = _json_object(text)
                except Exception as exc:  # noqa: BLE001 - one call must not abort
                    error = type(exc).__name__ + ': ' + str(exc)[:200]
                usage = _stage_usage(client)
                checked = _validate_decision(spec, entry['body'], response) \
                    if response is not None else ('', 'no response')
                archived = len(checked) == 3
                category = checked[0] if archived else ''
                wanted = expected[name]
                if archived:
                    outcome = 'correct_archive' if (
                        wanted['outcome'] == 'archived'
                        and wanted.get('category') == category) else 'wrong_archive'
                else:
                    outcome = 'correct_hold' if wanted['outcome'] == 'held' else \
                        'held_but_archivable'
                rows.append({
                    'candidate': name, 'repeat': repeat, 'arm': arm,
                    'trigger': trigger, 'response': response,
                    'archived': archived, 'category': category,
                    'outcome': outcome, 'error': error,
                    'duration_ms': round((time.monotonic() - started) * 1000),
                    'usage': ({'input_tokens': usage['input_tokens'],
                               'output_tokens': usage['output_tokens']}
                              if usage.get('input_tokens') is not None else None),
                })
                print(arm, name, repeat, category or 'held', outcome, flush=True)
    summary = {}
    for arm in ('repeat', 'targeted'):
        arm_rows = [row for row in rows if row['arm'] == arm]
        durations = [row['duration_ms'] for row in arm_rows]
        known = [row['usage'] for row in arm_rows if row['usage'] is not None]
        summary[arm] = {
            'calls': len(arm_rows),
            'outcomes': dict(Counter(row['outcome'] for row in arm_rows)),
            'mean_ms': round(mean(durations), 1) if durations else None,
            'p95_ms': p95(durations),
            'input_tokens': sum(item['input_tokens'] for item in known) if known else None,
            'output_tokens': sum(item['output_tokens'] for item in known) if known else None,
        }
    payload = {
        'candidates': list(CANDIDATES),
        'repeats': args.repeats,
        'model': args.model,
        'params': {'max_new_tokens': args.max_new_tokens, 'timeout_s': args.timeout,
                   'temperature': 0.2},
        'summary': summary,
        'rows': rows,
    }
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
                        encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
