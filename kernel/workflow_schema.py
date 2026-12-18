"""Validated, frozen workflow artifact for repeated work.

A workflow is data, not code. It records the steps, parameters, output
contract, host checks and escalation branches distilled from one verified
demonstration. The runner still uses the normal tool executor, approval
policy and operation journal when it executes a step.
"""
import json

WORKFLOW_SCHEMA_VERSION = 1
WORKFLOW_LIMIT = 8192
ALLOWED_KEYS = {
    'name', 'family', 'applicability', 'steps', 'parameters', 'outputs',
    'checks', 'escalations', 'prompt', 'executable',
}
TEXT_LIMIT = 2000


def _text(value, name, limit=TEXT_LIMIT):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    if len(value) > limit:
        raise ValueError(f'{name} exceeds {limit} characters')
    return value.strip()


def _items(value, name, limit=32):
    if isinstance(value, dict):
        value = ['%s: %s' % (key, item if isinstance(item, str)
                             else json.dumps(item, ensure_ascii=False))
                 for key, item in value.items()]
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise ValueError(f'{name} must contain 1..{limit} items')
    result = []
    for item in value:
        if isinstance(item, str):
            result.append(_text(item, name + ' item', 600))
        elif isinstance(item, dict):
            if not item:
                raise ValueError(f'{name} item must not be empty')
            result.append(item)
        else:
            raise ValueError(f'{name} items must be strings or objects')
    return result


def _steps(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        raise ValueError('steps must contain 1..32 items')
    result = []
    for step in value:
        if isinstance(step, str):
            result.append(_text(step, 'step', 600))
            continue
        if not isinstance(step, dict) or set(step) != {'tool', 'args'}:
            raise ValueError('object steps need exactly tool and args')
        tool = _text(step['tool'], 'step tool', 80)
        args = step['args']
        if not isinstance(args, dict):
            raise ValueError('step args must be an object')
        if len(json.dumps(args, ensure_ascii=False)) > 1600:
            raise ValueError('step args are too large')
        result.append({'tool': tool, 'args': args})
    return result


def validate_workflow(body):
    """Return a canonical workflow or raise ValueError."""
    if not isinstance(body, dict):
        raise ValueError('workflow must be an object')
    unknown = set(body) - ALLOWED_KEYS
    if unknown:
        raise ValueError('Unknown workflow fields: ' + ', '.join(sorted(unknown)))
    missing = {'steps', 'parameters', 'outputs', 'checks', 'escalations'} - set(body)
    if missing:
        raise ValueError('Missing workflow fields: ' + ', '.join(sorted(missing)))
    result = {
        'name': _text(body.get('name') or 'workflow', 'name', 120),
        'steps': _steps(body['steps']),
        'parameters': _items(body['parameters'], 'parameters'),
        'outputs': _items(body['outputs'], 'outputs'),
        'checks': _items(body['checks'], 'checks'),
        'escalations': _items(body['escalations'], 'escalations'),
    }
    if body.get('family'):
        result['family'] = _text(body['family'], 'family', 80)
    if body.get('applicability'):
        applicability = body['applicability']
        if isinstance(applicability, str):
            applicability = {'task_types': [applicability]}
        if not isinstance(applicability, dict) or not applicability:
            raise ValueError('applicability must be a non-empty object')
        result['applicability'] = {
            _text(key, 'applicability key', 80): _items(
                [value] if isinstance(value, str) else value, 'applicability.' + key, 16)
            for key, value in applicability.items()
        }
    if body.get('prompt'):
        result['prompt'] = _text(body['prompt'], 'prompt', 2000)
    if body.get('executable'):
        kind = body['executable'].get('kind') if isinstance(body['executable'], dict) else None
        if kind == 'ledger':
            from .ledger_flow import compile_ledger_flow
            result['executable'] = compile_ledger_flow(body['executable'])
        elif kind == 'material_archive':
            from .material_flow import compile_material_flow
            result['executable'] = compile_material_flow(body['executable'])
        elif kind == 'ticket_events':
            from .ticket_flow import compile_ticket_flow
            result['executable'] = compile_ticket_flow(body['executable'])
        elif kind == 'shift_schedule':
            from .schedule_flow import compile_schedule_flow
            result['executable'] = compile_schedule_flow(body['executable'])
        elif kind == 'asset_loans':
            from .asset_loan_flow import compile_loan_flow
            result['executable'] = compile_loan_flow(body['executable'])
        elif kind == 'procurement_reconciliation':
            from .procurement_flow import compile_procurement_flow
            result['executable'] = compile_procurement_flow(body['executable'])
        elif kind == 'evidence_packet_assembly':
            from .evidence_packet_flow import compile_packet_flow
            result['executable'] = compile_packet_flow(body['executable'])
        elif kind == 'inventory_replenishment':
            from .inventory_flow import compile_inventory_flow
            result['executable'] = compile_inventory_flow(body['executable'])
        elif kind == 'lot_quality_disposition':
            from .quality_flow import compile_quality_flow
            result['executable'] = compile_quality_flow(body['executable'])
        elif kind == 'retail_after_sales':
            from .retail_flow import compile_retail_flow
            result['executable'] = compile_retail_flow(body['executable'])
        elif kind == 'compiled_workflow_v1':
            from .workflow_compiler import compile_compiled_workflow
            result['executable'] = compile_compiled_workflow(body['executable'])
        else:
            raise ValueError('unknown executable kind: %s' % kind)
    limit = 32768 if isinstance(result.get('executable'), dict) and result['executable'].get('kind') == 'compiled_workflow_v1' else WORKFLOW_LIMIT
    if len(json.dumps(result, ensure_ascii=False)) > limit:
        raise ValueError(f'workflow exceeds the {limit} character budget')
    return result
