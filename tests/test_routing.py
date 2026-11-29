"""P5 routing policy: deterministic, local, Teacher never counted as Student."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pico.routing import RouteInputs, decide  # noqa: E402


def _inputs(**overrides):
    values = {'task_type': 'single_file_repair', 'student_success': False,
              'failure_class': 'output_format'}
    values.update(overrides)
    return RouteInputs(**values)


def test_verified_success_stops_and_counts_as_student():
    decision = decide(_inputs(student_success=True, verify_passed=True))
    assert decision.action == 'stop'
    assert decision.reason == 'verified_success'
    assert decision.counts_as_student is True


def test_teacher_assistance_is_never_a_student_success():
    decision = decide(_inputs(student_success=True, verify_passed=True,
                              teacher_intervention=True, teacher_available=True))
    assert decision.action == 'stop'
    assert decision.reason == 'teacher_assisted_not_student'
    assert decision.counts_as_student is False


def test_format_failures_retry_or_load_a_skill():
    assert decide(_inputs(failure_class='output_format')).action == 'retry_prompt'
    repeated = _inputs(failure_class='planning', repeated_failures=2, skill_available=True)
    assert decide(repeated).action == 'load_skill'


def test_reasoning_failures_escalate_to_sft_then_grpo():
    assert decide(_inputs(failure_class='capability_limit')).action == 'retry_prompt'
    repeated = _inputs(failure_class='capability_limit', repeated_failures=2)
    assert decide(repeated).action == 'sft_candidate'
    stable = _inputs(failure_class='insufficient_reasoning', repeated_failures=2,
                     sft_active=True, reward_stable=True)
    assert decide(stable).action == 'grpo_candidate'


def test_host_failures_do_not_trigger_training_or_teacher():
    for failure_class in ('constraint_violation', 'infrastructure', 'context_missing'):
        decision = decide(_inputs(failure_class=failure_class, repeated_failures=5,
                                  high_value=True, teacher_available=True))
        assert decision.action == 'stop'
        assert decision.reason == 'host_or_contract_issue'


def test_teacher_takeover_needs_repetition_value_and_availability():
    decision = decide(_inputs(failure_class='capability_limit', repeated_failures=3,
                              high_value=True, teacher_available=True))
    assert decision.action == 'teacher_takeover'
    assert decision.counts_as_student is False
    no_teacher = decide(_inputs(failure_class='capability_limit', repeated_failures=3,
                                high_value=True, teacher_available=False))
    assert no_teacher.action == 'sft_candidate'
