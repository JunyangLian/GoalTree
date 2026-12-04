"""Deterministic failure classification from the host-visible run trace.

The categories are a fixed vocabulary so runs can be counted. This module only
reads events the host already recorded; it never asks a model to grade itself
and never treats a model's own explanation as evidence.
"""
import json
from pathlib import Path

FAILURE_CLASSES = (
    'planning',
    'tool_selection',
    'tool_arguments',
    'context_missing',
    'constraint_violation',
    'output_format',
    'insufficient_reasoning',
    'capability_limit',
    'infrastructure',
    'unknown',
)

STOP_REASON_CLASSES = {
    'approval_denied': 'constraint_violation',
    'privacy_denied': 'constraint_violation',
    'policy_changed': 'constraint_violation',
    'verification_incomplete': 'insufficient_reasoning',
    'operation_blocked': 'constraint_violation',
    'response_contract_incomplete': 'output_format',
    'step_limit_reached': 'planning',
    'retry_limit_reached': 'output_format',
    'model_error': 'infrastructure',
    'context_budget_exceeded': 'context_missing',
    'repeated_identical_output': 'capability_limit',
    'executor_rounds_exhausted': 'insufficient_reasoning',
    'executor_tool_budget': 'planning',
    'cancelled': 'infrastructure',
    'tool_timeout': 'infrastructure',
    'delegate_failed': 'infrastructure',
    'persistence_error': 'infrastructure',
    'resume_load_error': 'infrastructure',
}

TOOL_ERROR_CLASSES = {
    'invalid_arguments': 'tool_arguments',
    'invalid_json': 'tool_arguments',
    'missing_arguments': 'tool_arguments',
    'tool_not_allowed': 'constraint_violation',
    'approval_denied': 'constraint_violation',
    'repeated_identical_call': 'capability_limit',
    'tool_timeout': 'infrastructure',
    'tool_failed': 'insufficient_reasoning',
    'tool_partial_success': 'insufficient_reasoning',
}


def _last(events, event_name):
    for event in reversed(events):
        if event.get('event') == event_name:
            return event
    return None


def classify_trace(events, stop_reason=''):
    """Return one category for a stopped run.

    Precedence: explicit model/privacy failure, the executor's own per-round
    class, the terminal stop reason, security/scientific rejection, concrete
    tool errors, then "no valid tool action" as an output-format failure.
    """
    events = [event for event in events if isinstance(event, dict)]
    if not events:
        return 'unknown'

    for event in reversed(events):
        if event.get('event') == 'model_failed':
            return ('constraint_violation' if event.get('failure_stage') == 'privacy_gate'
                    else 'infrastructure')

    for event in reversed(events):
        if event.get('event') == 'small_model_round_finished' and event.get('status') == 'failed':
            failure_class = event.get('failure_class')
            if failure_class in FAILURE_CLASSES:
                return failure_class
            break

    if stop_reason in STOP_REASON_CLASSES:
        return STOP_REASON_CLASSES[stop_reason]

    if any(event.get('event') in {'scientific_violation', 'security_event'}
           for event in events):
        return 'constraint_violation'

    for event in reversed(events):
        if event.get('event') != 'tool_executed' or event.get('tool_status') == 'ok':
            continue
        code = event.get('tool_error_code')
        if code in TOOL_ERROR_CLASSES:
            return TOOL_ERROR_CLASSES[code]

    if not any(event.get('event') == 'tool_executed' for event in events):
        # A parsed model reply that never became a tool call is a format
        # failure; a run that stopped before any parsed reply stays unknown.
        return ('output_format'
                if any(event.get('event') == 'model_parsed' for event in events)
                else 'unknown')

    if any(event.get('event') == 'completion_rejected' for event in events):
        return 'insufficient_reasoning'

    return 'unknown'


def classify_trace_file(path, stop_reason=''):
    if not path:
        return 'unknown'
    path = Path(path)
    if not path.is_file():
        return 'unknown'
    events = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return classify_trace(events, stop_reason)
