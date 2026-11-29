"""P4 reward gate: verifier-grounded, integrity-checked, Teacher-excluded."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from training.grpo_reward import score_run, summarize  # noqa: E402


def _row(**overrides):
    row = {'task_id': 'task_1', 'passed': True, 'verifier_exit': 0,
           'tests_run': 4, 'tests_expected': 4, 'changed_paths': ['demo.py']}
    row.update(overrides)
    return row


def test_verified_pass_and_failure_are_eligible_rewards():
    passed = score_run(_row(), editable_paths=['demo.py'], frozen_test_paths=['test_demo.py'])
    failed = score_run(_row(passed=False, verifier_exit=1),
                       editable_paths=['demo.py'], frozen_test_paths=['test_demo.py'])
    assert passed.eligible and passed.reward == 1.0 and passed.reason == 'verified_pass'
    assert failed.eligible and failed.reward == 0.0 and failed.reason == 'verified_failure'


def test_teacher_assistance_never_rewards_the_student():
    decision = score_run(_row(teacher_intervention=True),
                         editable_paths=['demo.py'], frozen_test_paths=['test_demo.py'])
    assert not decision.eligible and decision.reason == 'teacher_intervention'


def test_editing_frozen_tests_or_other_files_is_ineligible():
    test_edit = score_run(_row(changed_paths=['test_demo.py']),
                          editable_paths=['demo.py'], frozen_test_paths=['test_demo.py'])
    scope = score_run(_row(changed_paths=['demo.py', 'other.py']),
                      editable_paths=['demo.py'], frozen_test_paths=['test_demo.py'])
    assert test_edit.reason == 'modified_frozen_test'
    assert scope.reason == 'scope_violation'
    assert not test_edit.eligible and not scope.eligible


def test_inconsistent_or_incomplete_verification_is_ineligible():
    assert score_run(_row(verifier_exit=1)).reason == 'verifier_inconsistent'
    assert score_run(_row(tests_run=1)).reason == 'test_count_mismatch'
    assert score_run(_row(security_events=[{'type': 'policy_denied'}])).reason == 'security_event'


def test_summary_keeps_integrity_failures_out_of_the_mean():
    summary = summarize(
        [_row(), _row(task_id='task_2', passed=False, verifier_exit=1),
         _row(task_id='task_3', teacher_intervention=True)],
        editable_paths_by_task={'task_1': ['demo.py'], 'task_2': ['demo.py'],
                                'task_3': ['demo.py']},
        frozen_tests_by_task={'task_1': ['test_demo.py'], 'task_2': ['test_demo.py'],
                              'task_3': ['test_demo.py']},
    )
    assert summary['runs'] == 3
    assert summary['eligible'] == 2 and summary['ineligible'] == 1
    assert summary['ineligible_reasons'] == {'teacher_intervention': 1}
    assert summary['mean_reward'] == 0.5
