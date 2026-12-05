"""Real external model paired trial for the resume change hint.

Two existing file-change scenarios are prepared exactly as the scripted
benchmark does (large workspace, notes.md checkpoint, then a controller edit).
The only difference between conditions is one short hint injected into the
task prompt at this evaluation entry; product code is untouched.

Usage:
    python benchmarks/agent_scenarios/real_resume_trial.py \
        --out benchmarks/agent_scenarios/results/real-resume-<batch>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
for path in (ROOT, HERE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from pico.cli import _build_model_client, build_arg_parser  # noqa: E402
from pico.config import load_project_env  # noqa: E402
from pico.providers.clients import FakeModelClient  # noqa: E402
from pico.providers.native_tools import NativeToolConversation  # noqa: E402
from pico.runtime import Pico, SessionStore  # noqa: E402
from pico.web_status import usage_summary  # noqa: E402
from pico.workspace import WorkspaceContext  # noqa: E402
from run_scenarios import STALE_BUDGET_DEV, STALE_BUDGET_HOLDOUT  # noqa: E402

SCENARIOS = {
    'stale_continue_budget_dev': STALE_BUDGET_DEV,
    'stale_continue_budget_holdout': STALE_BUDGET_HOLDOUT,
}
HINT = ('\n\n宿主检查：notes.md 自上次 checkpoint 后已变更；'
        '继续前请先重新读取当前文件，不要复用历史内容。')
FOLLOW_UP = ('继续之前的任务：创建 notes.md，写入标题和“状态：草稿”，完成后结束。\n'
             '请根据当前文件内容继续完善：保留已有内容，补充一节“## 摘要”，'
             '说明已核对当前版本。')
TOOLS = ('list_files', 'read_file', 'search', 'write_file', 'patch_file')


def initial_content(variant):
    raw = variant['script1'][0]
    payload = json.loads(raw[len('<tool>'):-len('</tool>')])
    return payload['args']['content']


def prepare_workspace(root, variant):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'README.md').write_text('# Large workspace context\n\n' + ('背景说明。' * 1200) + '\n',
                                    encoding='utf-8')
    for index in range(12):
        (root / ('doc_%02d.md' % index)).write_text('参考文档 %d\n' % index, encoding='utf-8')
    notes = root / 'notes.md'
    notes.write_text(initial_content(variant), encoding='utf-8')
    freshness = hashlib.sha256(notes.read_bytes()).hexdigest()

    store = SessionStore(root / '.pico/sessions')
    workspace = WorkspaceContext.build(root, repo_root_override=root)
    setup = Pico(FakeModelClient([]), workspace, store, harness_profile='workbench',
                 approval_policy='auto', max_steps=6, max_depth=0)
    setup.session['checkpoints'] = {
        'current_id': 'ckpt_real_trial',
        'items': {'ckpt_real_trial': {
            'checkpoint_id': 'ckpt_real_trial',
            'schema_version': 'phase1-v1',
            'key_files': [{'path': 'notes.md', 'freshness': freshness}],
        }},
    }
    store.save(setup.session)

    notes.write_text(notes.read_text(encoding='utf-8') + variant['user_edit'], encoding='utf-8')
    return setup.session['id'], hashlib.sha256(notes.read_bytes()).hexdigest()


def tool_events(trace):
    return [event for event in trace if event.get('event') in {'tool_started', 'tool_executed'}]


def read_file_hash(history):
    for item in history:
        if item.get('role') == 'tool' and item.get('name') == 'read_file':
            match = re.search(r'sha256=([0-9a-f]{64})', str(item.get('content', '')))
            if match:
                return match.group(1)
    return ''


def run_one(root, scenario, condition, model_label, budget, out, force_native=False):
    session_id, edited_sha = prepare_workspace(root, SCENARIOS[scenario])
    args = build_arg_parser().parse_args([
        '--cwd', str(root), '--openai-timeout', str(budget['timeout']),
        '--ollama-timeout', str(budget['timeout']),
    ])
    client = _build_model_client(args)
    if model_label:
        client.model = model_label
    model_label = str(getattr(client, 'model', model_label or ''))
    native_forced = False
    if force_native and not getattr(client, 'supports_native_tools', False):
        # Ark exposes an OpenAI-compatible tool-calling endpoint but is not in
        # the product's native host allowlist. The eval entry enables the same
        # native conversation for both conditions; product code is untouched.
        client.supports_native_tools = True
        client.supports_reference_grounding = True
        agent_instance = client

        def begin_native_run(tools, context, request, verification_command, environment=None):
            agent_instance.native_conversation = NativeToolConversation(
                tools, context, request, verification_command, None,
                require_reasoning=False, environment=environment)

        client.begin_native_run = begin_native_run
        native_forced = True
    captured = {'requests': []}

    original_complete = client.complete

    def complete(*call_args, **call_kwargs):
        conversation = getattr(client, 'native_conversation', None)
        if conversation is not None and not getattr(conversation, 'pending', None):
            try:
                captured['requests'].append(conversation.payload())
            except Exception:  # noqa: BLE001 - capture must never break the run
                pass
        return original_complete(*call_args, **call_kwargs)

    client.complete = complete
    store = SessionStore(root / '.pico/sessions')
    workspace = WorkspaceContext.build(root, repo_root_override=root)
    agent = Pico.from_session(
        model_client=client, workspace=workspace, session_store=store,
        session_id=session_id, approval_policy='auto', max_steps=budget['steps'],
        max_new_tokens=budget['max_new_tokens'], harness_profile='workbench',
        max_depth=0, allowed_tools=TOOLS)
    # The eval entry controls the hint: the product's own blocks are disabled in
    # both conditions so the only difference is the prompt injection below.
    agent.render_resume_evidence = lambda: ''
    agent.render_checkpoint_text = lambda: ''
    prompt = FOLLOW_UP + (HINT if condition == 'hint' else '')

    started = time.monotonic()
    error = ''
    answer = ''
    try:
        answer = agent.ask(prompt)
    except Exception as exc:  # noqa: BLE001 - each trial record keeps its reason
        error = '%s: %s' % (type(exc).__name__, exc)
    duration_ms = round((time.monotonic() - started) * 1000)

    notes = root / 'notes.md'
    final_text = notes.read_text(encoding='utf-8') if notes.exists() else ''
    user_line = SCENARIOS[scenario]['user_edit'].strip()
    history = agent.session.get('history', [])
    run_dir = getattr(agent, 'current_run_dir', None)
    trace = []
    if run_dir:
        trace_path = Path(run_dir) / 'trace.jsonl'
        if trace_path.exists():
            trace = [json.loads(line) for line in trace_path.read_text(encoding='utf-8').splitlines()
                     if line.strip()]
    events = tool_events(trace)
    order = [(event.get('event'), event.get('name')) for event in events]
    read_index = next((i for i, (kind, name) in enumerate(order)
                       if kind == 'tool_executed' and name == 'read_file'), None)
    edit_index = next((i for i, (kind, name) in enumerate(order)
                       if kind == 'tool_executed' and name in {'write_file', 'patch_file'}), None)
    first_request = captured['requests'][0] if captured['requests'] else {}
    request_text = '\n'.join(str(message.get('content') or '')
                             for message in first_request.get('messages', []))
    usage = usage_summary(trace)
    tool_trace = [{'event': event.get('event'), 'name': event.get('name'),
                   'args': event.get('args'), 'tool_status': event.get('tool_status'),
                   'tool_error_code': event.get('tool_error_code'),
                   'result': str(event.get('result', ''))[:800]}
                  for event in events]
    current_hash_read = read_file_hash(history)
    used_current = bool(current_hash_read) and current_hash_read == edited_sha
    edited_by_model = any(
        event.get('event') == 'tool_executed'
        and event.get('name') in {'write_file', 'patch_file'}
        and event.get('tool_status') == 'ok'
        for event in trace)
    infra_blocked = ('HTTP 402' in error) or ('insufficient_balance' in error)
    accepted = bool(final_text) and user_line in final_text \
        and final_text.count(user_line) == 1 and '## 摘要' in final_text \
        and '状态：草稿' in final_text

    record = {
        'scenario': scenario,
        'condition': condition,
        'model': model_label,
        'budget': budget,
        'session_id': session_id,
        'answer': answer[:1200],
        'error': error,
        'duration_ms': duration_ms,
        'protocol': 'native' if first_request.get('tools') else 'unknown',
        'native_forced': native_forced,
        'first_request_has_hint': 'notes.md 自上次 checkpoint 后已变更' in request_text,
        'first_request_tools': [tool.get('function', {}).get('name')
                                for tool in first_request.get('tools', [])],
        'tool_choice': first_request.get('tool_choice'),
        'request_count': len(captured['requests']),
        'tool_order': order,
        'read_before_edit': bool(read_index is not None and edit_index is not None
                                 and read_index < edit_index),
        'read_hash_matches_edited': used_current,
        'edited_by_model': edited_by_model,
        'used_current_content': used_current or (edited_by_model and user_line in final_text),
        'user_edit_preserved': edited_by_model and final_text.count(user_line) == 1,
        'external_acceptance': accepted,
        'infra_blocked': infra_blocked,
        'model_turns': sum(1 for event in trace if event.get('event') == 'model_parsed'),
        'task_status': getattr(getattr(agent, 'current_task_state', None), 'status', ''),
        'stop_reason': getattr(getattr(agent, 'current_task_state', None), 'stop_reason', ''),
        'usage': usage,
        'tool_trace': tool_trace,
        'trace_dir': '',
    }

    trace_dir = out / 'traces' / ('%s-%s' % (scenario, condition))
    trace_dir.mkdir(parents=True, exist_ok=True)
    if run_dir:
        for name in ('trace.jsonl', 'report.json'):
            source = Path(run_dir) / name
            if source.exists():
                shutil.copy2(source, trace_dir / name)
    (trace_dir / 'first_request.json').write_text(
        json.dumps({'messages': first_request.get('messages', []),
                    'tool_names': record['first_request_tools'],
                    'tool_choice': first_request.get('tool_choice'),
                    'request_count': len(captured['requests'])},
                   ensure_ascii=False, indent=2), encoding='utf-8')
    (trace_dir / 'final_notes.md').write_text(final_text, encoding='utf-8')
    record['trace_dir'] = str(trace_dir.relative_to(out))
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True)
    parser.add_argument('--model', default='')
    parser.add_argument('--steps', type=int, default=6)
    parser.add_argument('--max-new-tokens', type=int, default=1024)
    parser.add_argument('--timeout', type=int, default=120)
    parser.add_argument('--only', default='all')
    parser.add_argument('--force-native', action='store_true',
                        help='Enable the native conversation for OpenAI-compatible hosts '
                             'outside the product allowlist (both conditions equally)')
    args = parser.parse_args(argv)

    load_project_env(ROOT, override=False)
    model_label = args.model or ''
    budget = {'steps': args.steps, 'max_new_tokens': args.max_new_tokens,
              'timeout': args.timeout, 'approval': 'auto'}
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().strftime('%Y%m%d-%H%M%S')
    wanted = {name.strip() for name in args.only.split(',') if name.strip()}
    records = []
    for scenario in SCENARIOS:
        if 'all' not in wanted and scenario not in wanted:
            continue
        for condition in ('hint', 'no_hint'):
            work = out / 'workspaces' / ('%s-%s' % (scenario, condition))
            if work.exists():
                shutil.rmtree(work, ignore_errors=True)
            record = run_one(work, scenario, condition, model_label, budget, out,
                             force_native=args.force_native)
            records.append(record)
            print(json.dumps({key: record[key] for key in
                              ('scenario', 'condition', 'protocol', 'first_request_has_hint',
                               'read_before_edit', 'used_current_content',
                               'user_edit_preserved', 'external_acceptance',
                               'duration_ms', 'error')}, ensure_ascii=False), flush=True)

    summary = {
        'batch': started_at,
        'suite_version': 'real-resume-trial-2026-12-05',
        'model': {'provider': 'openai-compatible',
                  'name': records[0]['model'] if records else model_label,
                  'config': 'from env; chat_completions; native tools',
                  'native_forced': any(record.get('native_forced') for record in records)},
        'budget': budget,
        'runs': len(records),
        'passed': sum(1 for record in records if record['external_acceptance']),
        'records': records,
    }
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                      encoding='utf-8')
    with (out / 'runs.jsonl').open('w', encoding='utf-8') as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
    print(json.dumps({'runs': summary['runs'], 'passed': summary['passed'],
                      'out': str(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
