"""Failure classification is deterministic and only reads host trace events."""
from kernel.failure_analysis import classify_trace


def test_model_failure_is_infrastructure():
    events = [
        {'event': 'run_started'},
        {'event': 'model_failed', 'failure_stage': 'model_request'},
    ]
    assert classify_trace(events, 'model_error') == 'infrastructure'


def test_privacy_gate_is_a_constraint_violation():
    events = [{'event': 'model_failed', 'failure_stage': 'privacy_gate'}]
    assert classify_trace(events, 'privacy_denied') == 'constraint_violation'


def test_executor_round_class_wins_over_stop_reason():
    events = [
        {'event': 'small_model_round_finished', 'status': 'failed',
         'failure_class': 'capability_limit'},
    ]
    assert classify_trace(events, 'repeated_identical_output') == 'capability_limit'


def test_stop_reason_fallbacks():
    events = [{'event': 'tool_executed', 'tool_status': 'ok', 'tool_error_code': ''}]
    assert classify_trace(events, 'step_limit_reached') == 'planning'
    assert classify_trace(events, 'verification_incomplete') == 'insufficient_reasoning'
    assert classify_trace(events, 'response_contract_incomplete') == 'output_format'


def test_invalid_tool_arguments_are_distinguished_from_permission_denials():
    invalid = [{'event': 'tool_executed', 'tool_status': 'error',
                'tool_error_code': 'invalid_arguments'}]
    denied = [{'event': 'tool_executed', 'tool_status': 'rejected',
               'tool_error_code': 'approval_denied'}]
    assert classify_trace(invalid, '') == 'tool_arguments'
    assert classify_trace(denied, '') == 'constraint_violation'


def test_no_tool_event_is_an_output_format_failure():
    events = [{'event': 'run_started'}, {'event': 'model_parsed', 'kind': 'retry'}]
    assert classify_trace(events, '') == 'output_format'


def test_empty_trace_is_unknown():
    assert classify_trace([], '') == 'unknown'
    assert classify_trace([{'event': 'run_started'}], '') == 'unknown'
