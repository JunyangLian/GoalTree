"""Validated skill record schema (P2).

Steps are templates, not executable code: recording a tool name and a small
argument template never grants a tool, a permission or a bypass. The existing
EvolutionStore evidence gate still decides whether a candidate becomes active.
"""
import json

SKILL_SCHEMA_VERSION = 1
SKILL_BODY_KEYS = {
    'description',
    'applicability',
    'preconditions',
    'steps',
    'verify',
    'failure_conditions',
    'source_trace',
    'independent_test',
    'prompt_hint',
}
OPTIONAL_BODY_KEYS = {'prompt_hint'}
APPLICABILITY_KEYS = {'task_types', 'path_patterns', 'tool_names'}


def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    if len(value) > limit:
        raise ValueError(f'{name} exceeds {limit} characters')
    return value.strip()


def _texts(value, name, limit, item_limit):
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= limit:
        raise ValueError(f'{name} must contain 1..{limit} items')
    return [_text(item, name + ' item', item_limit) for item in value]


def validate_skill_body(body):
    """Return a canonical skill body or raise ValueError."""
    if not isinstance(body, dict):
        raise ValueError('Skill body must be an object')
    unknown = set(body) - SKILL_BODY_KEYS
    if unknown:
        raise ValueError('Unknown skill fields: ' + ', '.join(sorted(unknown)))
    missing = (SKILL_BODY_KEYS - OPTIONAL_BODY_KEYS) - set(body)
    if missing:
        raise ValueError('Missing skill fields: ' + ', '.join(sorted(missing)))

    applicability = body['applicability']
    if not isinstance(applicability, dict) or not applicability:
        raise ValueError('applicability must be a non-empty object')
    unknown_applicability = set(applicability) - APPLICABILITY_KEYS
    if unknown_applicability:
        raise ValueError('Unknown applicability keys: ' + ', '.join(sorted(unknown_applicability)))
    clean_applicability = {}
    for key, values in applicability.items():
        clean_applicability[key] = _texts(values, 'applicability.' + key, 16, 200)

    steps = body['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
        raise ValueError('steps must contain 1..8 items')
    clean_steps = []
    for step in steps:
        if not isinstance(step, dict) or set(step) != {'tool', 'args'}:
            raise ValueError('each step needs exactly tool and args')
        tool = _text(step['tool'], 'step tool', 80)
        args = step['args']
        if not isinstance(args, dict):
            raise ValueError('step args must be an object')
        if len(json.dumps(args, ensure_ascii=False)) > 1200:
            raise ValueError('step args are too large')
        clean_steps.append({'tool': tool, 'args': args})

    source_trace = body['source_trace']
    if not isinstance(source_trace, dict) or set(source_trace) - {'run_id', 'task_id', 'trace_sha256'}:
        raise ValueError('source_trace has unsupported fields')
    if not {'run_id', 'task_id'} <= set(source_trace):
        raise ValueError('source_trace needs run_id and task_id')
    clean_trace = {'run_id': _text(source_trace['run_id'], 'source_trace.run_id', 200),
                   'task_id': _text(source_trace['task_id'], 'source_trace.task_id', 200)}
    if source_trace.get('trace_sha256'):
        clean_trace['trace_sha256'] = _text(source_trace['trace_sha256'], 'source_trace.trace_sha256', 128)

    independent_test = body['independent_test']
    if (not isinstance(independent_test, dict) or
            set(independent_test) != {'task_id', 'run_id', 'passed'} or
            not isinstance(independent_test['passed'], bool)):
        raise ValueError('independent_test needs task_id, run_id and a boolean passed')
    clean_test = {'task_id': _text(independent_test['task_id'], 'independent_test.task_id', 200),
                  'run_id': _text(independent_test['run_id'], 'independent_test.run_id', 200),
                  'passed': independent_test['passed']}

    result = {
        'description': _text(body['description'], 'description', 1200),
        'applicability': clean_applicability,
        'preconditions': _texts(body['preconditions'], 'preconditions', 8, 600),
        'steps': clean_steps,
        'verify': _text(body['verify'], 'verify', 600),
        'failure_conditions': _texts(body['failure_conditions'], 'failure_conditions', 8, 600),
        'source_trace': clean_trace,
        'independent_test': clean_test,
    }
    if 'prompt_hint' in body:
        result['prompt_hint'] = _text(body['prompt_hint'], 'prompt_hint', 400)
    if len(json.dumps(result, ensure_ascii=False)) > 6000:
        raise ValueError('Skill body exceeds the 6000 character budget')
    return result
