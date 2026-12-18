#!/usr/bin/env python
"""GoalTree adapter for the repeated-work benchmark (protocol v2).

Reads one JSON message from stdin and writes one JSON response to stdout.
All diagnostics go to stderr. In ``--offline`` mode the deterministic host
rules are used; otherwise teacher and worker clients are built from separate
endpoints and credentials.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kernel.evidence_packet_flow import FAMILY as EVIDENCE_PACKET  # noqa: E402
from kernel.inventory_flow import FAMILY as INVENTORY  # noqa: E402
from kernel.providers.clients import OpenAICompatibleModelClient  # noqa: E402
from kernel.procurement_flow import FAMILY as PROCUREMENT  # noqa: E402
from kernel.procurement_flow import FAMILIES as PROCUREMENT_FAMILIES  # noqa: E402
from kernel.quality_flow import FAMILY as QUALITY  # noqa: E402
from kernel.retail_flow import FAMILY as RETAIL  # noqa: E402
from kernel.repeatable import (DISPATCH, MATERIAL, RepeatableRunner,  # noqa: E402
                             RepeatableError, WorkflowStore, digest, slug)
from kernel.ticket_flow import TICKET_EXPORT_FAMILIES  # noqa: E402
from kernel.workflow_schema import validate_workflow  # noqa: E402

STAGES = {'demonstrate', 'learn', 'prepare', 'check', 'execute', 'review'}


def client(model, base_url, key, timeout, chat_options=None):
    return OpenAICompatibleModelClient(
        model=model, base_url=base_url, api_key=key, temperature=0.2,
        timeout=timeout, api_format='chat_completions', chat_options=chat_options)


def build_clients(args):
    teacher_model = args.teacher_model or os.environ.get('GOALTREE_TEACHER_MODEL', '')
    teacher_base = args.teacher_base_url or os.environ.get('GOALTREE_TEACHER_BASE_URL', '')
    teacher_key = os.environ.get(args.teacher_key_env, '')
    worker_model = args.worker_model or os.environ.get('GOALTREE_WORKER_MODEL', '')
    worker_base = args.worker_base_url or os.environ.get('GOALTREE_WORKER_BASE_URL', '')
    worker_key = os.environ.get(args.worker_key_env, '')
    missing = [name for name, value in (
        ('teacher model', teacher_model), ('teacher base URL', teacher_base),
        ('teacher key (%s)' % args.teacher_key_env, teacher_key),
        ('worker model', worker_model), ('worker base URL', worker_base),
        ('worker key (%s)' % args.worker_key_env, worker_key)) if not value]
    if missing:
        raise SystemExit('missing model configuration: ' + ', '.join(missing))
    teacher_options = (
        {'enable_thinking': False} if args.teacher_no_thinking else
        ({'enable_thinking': True, 'thinking_budget': args.teacher_thinking_budget}
         if args.teacher_thinking_budget else None))
    worker_options = (
        {'enable_thinking': False} if args.worker_no_thinking else
        ({'enable_thinking': True, 'thinking_budget': args.worker_thinking_budget}
         if args.worker_thinking_budget else None))
    return (client(teacher_model, teacher_base, teacher_key, args.timeout, teacher_options),
            client(worker_model, worker_base, worker_key, args.timeout, worker_options))


def usage_of(runner):
    for entry in reversed(runner.stages):
        input_tokens, output_tokens = entry.get('input_tokens'), entry.get('output_tokens')
        if isinstance(input_tokens, int) and isinstance(output_tokens, int):
            return {'input_tokens': input_tokens, 'output_tokens': output_tokens}
    return None


def model_of(runner, role):
    for entry in reversed(runner.stages):
        if entry.get('role') == role and entry.get('model'):
            return entry['model']
    return ''


def model_map(runner):
    result = {}
    for entry in runner.stages:
        role = entry.get('role')
        if role and role not in result:
            result[role] = {'requested': entry.get('requested_model') or entry.get('model') or '',
                            'returned': entry.get('response_model') or ''}
    return result


def check_model_ids(runner, expected):
    problems = []
    for role, wanted in expected.items():
        if not wanted:
            continue
        entries = [entry for entry in runner.stages
                   if entry.get('role') == role
                   and entry.get('model') not in {'', 'offline', 'host:guard'}
                   and not str(entry.get('model', '')).startswith('engine:')
                   and entry.get('status') in {'completed', 'needs_review', 'invalid_response'}]
        if not entries:
            continue
        seen = {entry.get('response_model') or '' for entry in entries}
        seen.discard('')
        if not seen:
            problems.append('%s returned no model id (expected %s)' % (role, wanted))
        elif any(value != wanted for value in seen):
            problems.append('%s returned %s (expected %s)' % (role, sorted(seen), wanted))
    if problems:
        raise RepeatableError('model id mismatch: ' + '; '.join(problems))


def bind_workflow(runner, state_dir, workflow):
    """Attach the frozen artifact identity to this run when it exists on disk."""
    if not workflow:
        return
    try:
        clean = validate_workflow(workflow)
    except ValueError:
        return
    sha256 = digest(clean)
    frozen = {'name': slug(clean['name']), 'version': None, 'sha256': sha256}
    try:
        for item in WorkflowStore(state_dir).list(200):
            if item.get('sha256') == sha256:
                frozen.update(name=item.get('name') or frozen['name'],
                              version=item.get('version'), path=item.get('path'),
                              receipt_id=item.get('receipt_id', ''),
                              learning_item_id=item.get('learning_item_id', ''))
                break
    except (OSError, ValueError):
        pass
    runner.workflow = {'workflow': clean, 'frozen': frozen}


def write_inputs(root, inputs):
    for name, text in inputs.items():
        if not isinstance(name, str) or not isinstance(text, str):
            raise RepeatableError('inputs must map relative paths to text')
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise RepeatableError('input path escapes the workspace: %s' % name)
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')


def append_stages(state_dir, family, case_id, runner):
    if not state_dir:
        return
    folder = Path(state_dir) / '.kernel/repeat' / ('%s-%s' % (slug(family), slug(case_id)))
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'stages.jsonl').open('a', encoding='utf-8') as stream:
        for entry in runner.stages:
            stream.write(json.dumps(dict(entry, run_id=runner.run_id,
                                         at=time.strftime('%Y-%m-%dT%H:%M:%S')),
                                    ensure_ascii=False) + '\n')


def handle(request, args):
    if request.get('version') != 2 or request.get('stage') not in STAGES:
        raise RepeatableError('unsupported adapter message')
    stage, family, case_id = request['stage'], request.get('family', ''), request.get('case_id', '')
    inputs = request.get('inputs') or {}
    prompt = request.get('prompt') or ''
    file_contract = request.get('output_paths')
    workflow = request.get('workflow')
    ticket_family = (family == 'ticket_updates' or family in TICKET_EXPORT_FAMILIES) and file_contract is not None
    procurement_family = family in PROCUREMENT_FAMILIES and file_contract is not None
    packet_family = family == EVIDENCE_PACKET and file_contract is not None
    inventory_family = family == INVENTORY and file_contract is not None
    quality_family = family == QUALITY and file_contract is not None
    retail_family = family == RETAIL and file_contract is not None
    schedule_family = family == 'shift_scheduling' and file_contract is not None
    asset_family = family == 'asset_loans' and file_contract is not None
    workflow_kind = ((workflow or {}).get('executable') or {}).get('kind')
    if args.compile_ticket_flow and not ticket_family:
        raise RepeatableError('--compile-ticket-flow requires the ticket file contract')
    if args.compile_procurement_flow and not procurement_family:
        raise RepeatableError('--compile-procurement-flow requires the procurement file contract')
    if args.compile_packet_flow and not packet_family:
        raise RepeatableError('--compile-packet-flow requires the evidence packet file contract')
    if args.compile_inventory_flow and not inventory_family:
        raise RepeatableError('--compile-inventory-flow requires the inventory file contract')
    if args.compile_quality_flow and not quality_family:
        raise RepeatableError('--compile-quality-flow requires the lot quality file contract')
    if args.compile_retail_flow and not retail_family:
        raise RepeatableError('--compile-retail-flow requires the retail after-sales file contract')
    if args.compile_schedule_flow and not schedule_family:
        raise RepeatableError('--compile-schedule-flow requires the schedule file contract')
    if args.compile_asset_loan_flow and not asset_family:
        raise RepeatableError('--compile-asset-loan-flow requires the asset loan file contract')
    routing_families = {'workflow_selection', 'workflow_selection_language', 'workflow_selection_coverage',
                        'workflow_selection_hold_recheck', 'workflow_selection_live_holds'}
    if args.workflow_registry and (family not in routing_families or stage != 'execute'
                                   or file_contract is None or workflow is not None or args.offline):
        raise RepeatableError('--workflow-registry requires a model-backed direct routing run')
    if args.verify_route_intent and not args.workflow_registry:
        raise RepeatableError('--verify-route-intent requires --workflow-registry')
    if args.reconsider_route_hold and not args.verify_route_intent:
        raise RepeatableError('--reconsider-route-hold requires --verify-route-intent')
    if args.replay_route_hold is not None and not args.workflow_registry:
        raise RepeatableError('--replay-route-hold requires --workflow-registry')
    role = 'teacher' if stage in {'demonstrate', 'learn', 'check', 'review'} else 'worker'
    if file_contract is not None:
        if (not isinstance(file_contract, list) or not file_contract
                or not all(isinstance(path, str) for path in file_contract)):
            raise RepeatableError('invalid file contract')
        if stage not in {'demonstrate', 'learn', 'execute'}:
            raise RepeatableError('file contracts support direct execution and workflow reuse')
        if stage == 'execute' and request.get('workflow') is None:
            role = args.direct_role
    if args.offline:
        teacher = worker = None
    else:
        teacher, worker = build_clients(args)
        for client, attempts in ((teacher, args.teacher_attempts),
                                 (worker, args.worker_attempts)):
            if client is not None:
                client.max_transport_attempts = max(1, attempts)
    runner = RepeatableRunner(teacher, worker, root=Path(args.state_dir), offline=args.offline,
                              family=family, max_new_tokens=args.max_new_tokens,
                              max_steps=args.max_steps,
                              enable_worker=not args.no_worker,
                              enable_escalation=not args.no_escalation,
                              enable_second=args.second_review)
    if stage not in {'demonstrate', 'learn'}:
        bind_workflow(runner, Path(args.state_dir), request.get('workflow'))
    with tempfile.TemporaryDirectory(prefix='goaltree-repeat-') as directory:
        workspace = Path(directory)
        write_inputs(workspace, inputs)
        if args.workflow_registry:
            registry = json.loads(Path(args.workflow_registry).read_text(encoding='utf-8'))
            result = runner.execute_guarded_route(
                role, inputs, file_contract, registry, verify_intent=args.verify_route_intent,
                reconsider_hold=args.reconsider_route_hold, replay_hold=args.replay_route_hold)
        elif stage == 'learn' and args.compile_ticket_flow:
            result = runner.learn_ticket_contract(request.get('verified_demonstration') or {}, inputs)
        elif stage == 'learn' and args.compile_procurement_flow:
            result = runner.learn_procurement_contract(request.get('verified_demonstration') or {}, inputs)
        elif stage == 'learn' and args.compile_packet_flow:
            result = runner.learn_packet_contract(request.get('verified_demonstration') or {}, inputs, file_contract)
        elif stage == 'learn' and args.compile_inventory_flow:
            result = runner.learn_inventory_contract(request.get('verified_demonstration') or {}, inputs, file_contract)
        elif stage == 'learn' and args.compile_quality_flow:
            result = runner.learn_quality_contract(request.get('verified_demonstration') or {}, inputs, file_contract)
        elif stage == 'learn' and args.compile_retail_flow:
            result = runner.learn_retail_contract(request.get('verified_demonstration') or {}, inputs, file_contract)
        elif stage == 'learn' and args.compile_schedule_flow:
            result = runner.learn_schedule_contract(request.get('verified_demonstration') or {}, inputs)
        elif stage == 'learn' and args.compile_asset_loan_flow:
            result = runner.learn_asset_loan_contract(request.get('verified_demonstration') or {}, inputs)
        elif stage == 'execute' and asset_family and workflow_kind == 'asset_loans':
            result = runner.execute_asset_loan_contract(workflow, inputs, file_contract)
        elif stage == 'execute' and ticket_family and workflow_kind == 'ticket_events':
            result = runner.execute_ticket_contract(workflow, inputs)
        elif stage == 'execute' and procurement_family and workflow_kind == PROCUREMENT:
            result = runner.execute_procurement_contract(
                workflow, inputs, model_seconds=args.procurement_model_seconds,
                judgment_seconds=args.procurement_judgment_seconds)
        elif stage == 'execute' and packet_family and workflow_kind == EVIDENCE_PACKET:
            result = runner.execute_packet_contract(workflow, inputs, file_contract)
        elif stage == 'execute' and inventory_family and workflow_kind == INVENTORY:
            result = runner.execute_inventory_contract(workflow, inputs, file_contract)
        elif stage == 'execute' and quality_family and workflow_kind == QUALITY:
            result = runner.execute_quality_contract(workflow, inputs, file_contract)
        elif stage == 'execute' and retail_family and workflow_kind == RETAIL:
            result = runner.execute_retail_contract(workflow, inputs, file_contract)
        elif stage == 'execute' and schedule_family and workflow_kind == 'shift_schedule':
            result = runner.execute_schedule_contract(workflow, inputs)
        elif stage == 'demonstrate' and args.compile_packet_flow:
            result = runner.demonstrate_packet_contract(inputs, file_contract)
        elif file_contract is not None and stage in {'demonstrate', 'execute'}:
            result = runner.execute_file_contract(stage, role, prompt, inputs, file_contract, workflow)
        elif stage == 'demonstrate':
            result = runner.demonstrate(prompt, workspace, inputs)
            if family in {DISPATCH, MATERIAL} and result.get('status') == 'completed':
                folder = Path(args.state_dir) / '.kernel/repeat'
                folder.mkdir(parents=True, exist_ok=True)
                (folder / ('%s_demo_inputs.json' % family)).write_text(
                    json.dumps(inputs, ensure_ascii=False), encoding='utf-8')
                (folder / ('%s_demo_artifact.json' % family)).write_text(
                    json.dumps(result.get('writes') or {}, ensure_ascii=False), encoding='utf-8')
            if result.get('status') != 'completed':
                raise RepeatableError('demonstration did not complete: %s' % result.get('status'))
        elif stage == 'learn':
            demo_inputs = inputs if file_contract is not None else None
            demo_writes = None
            if family in {DISPATCH, MATERIAL}:
                folder = Path(args.state_dir) / '.kernel/repeat'
                inputs_path = folder / ('%s_demo_inputs.json' % family)
                artifact_path = folder / ('%s_demo_artifact.json' % family)
                if inputs_path.exists() and artifact_path.exists():
                    demo_inputs = json.loads(inputs_path.read_text(encoding='utf-8'))
                    demo_writes = json.loads(artifact_path.read_text(encoding='utf-8'))
            result = runner.learn(request.get('verified_demonstration') or {},
                                  demo_inputs=demo_inputs, demo_writes=demo_writes)
            result = {'status': 'completed', 'workflow': result['workflow']}
        elif stage == 'prepare':
            checkpoint = runner.prepare(request.get('workflow'), inputs, task_prompt=prompt)
            result = {'status': 'completed', 'checkpoint': checkpoint}
        elif stage == 'check':
            result = runner.check(request.get('workflow'), request.get('checkpoint') or {},
                                  inputs, task_prompt=prompt)
        elif stage == 'execute':
            result = runner.execute(request.get('workflow'), inputs,
                                    request.get('approved_checkpoint'), task_prompt=prompt,
                                    revalidate_policy=args.revalidate_policy)
        else:
            result = runner.review(request.get('workflow'), inputs,
                                   request.get('proposal') or {}, task_prompt=prompt)
        if args.offline:
            labels = {'teacher': 'offline:teacher', 'worker': 'offline:worker'}
            for entry in runner.stages:
                if entry.get('model') == 'offline':
                    entry['model'] = labels.get(entry.get('role'), 'offline')
        append_stages(args.state_dir, family, case_id, runner)
        status = result.get('status')
        runner.save_run(Path(args.state_dir), status=status, inputs=inputs,
                        writes=(result.get('writes') or {}).keys(), prompt=prompt,
                        write_contents=result.get('writes') or {})
        check_model_ids(runner, {
            'teacher': args.teacher_response_model or os.environ.get('GOALTREE_TEACHER_RESPONSE_MODEL', ''),
            'worker': args.worker_response_model or os.environ.get('GOALTREE_WORKER_RESPONSE_MODEL', ''),
        })
    response = dict(result)
    if args.workflow_registry:
        primary = next((entry for entry in runner.stages if entry['stage'] == 'route_intent'), {})
        proposal = primary.get('intent_reply') or {}
        route = json.loads(result['writes']['route.json'])
        # An initial review with invalid fields returns intent_unavailable, not this reason.
        reason = proposal.get('reason')
        response['initial_route_review'] = (
            reason if primary.get('status') == 'completed' and proposal.get('intent') == 'review'
            and reason in {'ambiguous_intent', 'no_match'} and route['reason'] == reason else None)
    response['usage'] = usage_of(runner)
    response['model'] = model_of(runner, role)
    response['models'] = model_map(runner)
    calls = []
    for entry in runner.stages:
        model = entry.get('model') or ''
        if entry.get('role') not in {'teacher', 'worker'}:
            continue
        if model in {'offline', 'host:guard'} or model.startswith('engine:'):
            continue
        calls.append({key: entry.get(key) for key in (
            'stage', 'role', 'status', 'model', 'duration_ms', 'input_tokens', 'output_tokens',
            'requested_model', 'response_model', 'material', 'note')})
    response['model_calls'] = calls
    known = [call for call in calls
             if isinstance(call.get('input_tokens'), int)
             and isinstance(call.get('output_tokens'), int)]
    response['usage_total'] = {
        'calls': len(calls), 'calls_with_usage': len(known),
        'input_tokens': sum(call['input_tokens'] for call in known) if known else None,
        'output_tokens': sum(call['output_tokens'] for call in known) if known else None,
    }
    if ticket_family or procurement_family or quality_family or retail_family or args.verify_route_intent:
        response['usage'] = ({key: response['usage_total'][key] for key in
                              ('input_tokens', 'output_tokens')}
                             if known and len(known) == len(calls) else None)
    return response


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--goaltree', default=str(ROOT))
    parser.add_argument('--state-dir', default=str(ROOT),
                        help='Where .kernel/repeat run records are appended (default: GoalTree checkout)')
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--workflow-registry', help='Verified executable registry for guarded routing')
    parser.add_argument('--verify-route-intent', action='store_true',
                        help='Confirm executable intent with an independent teacher call')
    parser.add_argument('--reconsider-route-hold', action='store_true',
                        help='Ask the teacher once to reconsider an ambiguous initial review')
    parser.add_argument('--replay-route-hold', choices=('ambiguous_intent', 'no_match'),
                        help='Replay a fixed initial review instead of calling the first model')
    compiler = parser.add_mutually_exclusive_group()
    compiler.add_argument('--compile-ticket-flow', action='store_true',
                          help='Compile an executable ticket workflow after a verified demonstration')
    compiler.add_argument('--compile-procurement-flow', action='store_true',
                          help='Compile a procurement workflow after a verified demonstration')
    compiler.add_argument('--compile-packet-flow', action='store_true',
                          help='Compile an evidence packet workflow after a verified demonstration')
    compiler.add_argument('--compile-inventory-flow', action='store_true',
                          help='Compile an inventory workflow after a verified demonstration')
    compiler.add_argument('--compile-quality-flow', action='store_true',
                          help='Compile a lot quality workflow after a verified demonstration')
    compiler.add_argument('--compile-retail-flow', action='store_true',
                          help='Compile a retail after-sales workflow after a verified demonstration')
    compiler.add_argument('--compile-schedule-flow', action='store_true',
                          help='Compile an executable schedule workflow after a verified demonstration')
    compiler.add_argument('--compile-asset-loan-flow', action='store_true',
                          help='Compile an executable loan workflow after a verified demonstration')
    parser.add_argument('--direct-role', choices=('teacher', 'worker'), default='worker',
                        help='Model role for direct file-contract runs without a workflow')
    parser.add_argument('--teacher-model', default='')
    parser.add_argument('--teacher-base-url', default='')
    parser.add_argument('--teacher-key-env', default='GOALTREE_TEACHER_KEY')
    parser.add_argument('--teacher-response-model', default='',
                        help='Expected provider-returned model id for the teacher (optional)')
    parser.add_argument('--teacher-no-thinking', action='store_true',
                        help='Send enable_thinking=false for the teacher client')
    parser.add_argument('--teacher-thinking-budget', type=int, default=0,
                        help='Send enable_thinking=true with this budget for the teacher')
    parser.add_argument('--worker-model', default='')
    parser.add_argument('--worker-base-url', default='')
    parser.add_argument('--worker-key-env', default='GOALTREE_WORKER_KEY')
    parser.add_argument('--worker-response-model', default='',
                        help='Expected provider-returned model id for the worker (optional)')
    parser.add_argument('--worker-no-thinking', action='store_true',
                        help='Send enable_thinking=false for the worker client')
    parser.add_argument('--worker-thinking-budget', type=int, default=0,
                        help='Send enable_thinking=true with this budget for the worker')
    parser.add_argument('--max-new-tokens', type=int, default=1400)
    parser.add_argument('--max-steps', type=int, default=8)
    parser.add_argument('--no-worker', action='store_true',
                        help='Disable the local Qwen judgment branch')
    parser.add_argument('--no-escalation', action='store_true',
                        help='Disable the on-demand DeepSeek escalation branch')
    parser.add_argument('--second-review', action='store_true',
                        help='Enable one targeted second judgment for qualifying holds')
    parser.add_argument('--revalidate-policy', action='store_true',
                        help='Explicitly accept a changed policy digest for this run')
    parser.add_argument('--teacher-attempts', type=int, default=3,
                        help='Transport attempts for the teacher client')
    parser.add_argument('--worker-attempts', type=int, default=3,
                        help='Transport attempts for the worker client')
    parser.add_argument('--timeout', type=int, default=60)
    parser.add_argument('--procurement-model-seconds', type=float, default=60.0,
                        help='Cumulative model wait budget for a frozen procurement batch')
    parser.add_argument('--procurement-judgment-seconds', type=float, default=12.0,
                        help='Maximum wait for any one procurement judgment')
    args = parser.parse_args(argv)
    if any(not math.isfinite(value) or value <= 0
           for value in (args.procurement_model_seconds, args.procurement_judgment_seconds)):
        parser.error('procurement wait limits must be finite and positive')
    args.goaltree = str(Path(args.goaltree).resolve())
    if args.state_dir:
        args.state_dir = str(Path(args.state_dir).resolve())
    out = sys.stdout
    try:
        with contextlib.redirect_stdout(sys.stderr):
            request = json.load(sys.stdin)
            response = handle(request, args)
        out.write(json.dumps(response, ensure_ascii=False))
        out.flush()
        return 0
    except Exception as exc:  # noqa: BLE001 - the protocol needs a specific failure reason
        import traceback
        message = 'GoalTree repeat adapter failed: %s: %s' % (type(exc).__name__, exc)
        print(message, file=sys.stderr)
        log_path = os.environ.get('GOALTREE_ADAPTER_ERROR_LOG')
        if log_path:
            try:
                with open(log_path, 'a', encoding='utf-8') as stream:
                    stream.write(message + '\n' + traceback.format_exc() + '\n')
            except OSError:
                pass
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
