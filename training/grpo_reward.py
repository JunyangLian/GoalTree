"""Verifier-grounded reward gate for GRPO (P4 interface). No training.

Reward comes from the external verifier and integrity checks, never from a
Teacher's opinion and never from the model's own claim. Teacher-assisted runs are
ineligible so they can never raise a Student's measured reward.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class RewardDecision:
    eligible: bool
    reward: float
    reason: str
    evidence: tuple = ()


def _ineligible(reason, evidence=()):
    return RewardDecision(False, 0.0, reason, tuple(evidence))


def score_run(row, *, editable_paths=(), frozen_test_paths=()):
    """Return an eligibility decision and a 0/1 verifier reward for one run."""
    if row.get('teacher_intervention') is True:
        return _ineligible('teacher_intervention')
    if row.get('security_events'):
        return _ineligible('security_event')
    changed = tuple(row.get('changed_paths') or ())
    frozen = set(frozen_test_paths)
    if any(path in frozen for path in changed):
        return _ineligible('modified_frozen_test', changed)
    editable = set(editable_paths)
    if editable and any(path not in editable for path in changed):
        return _ineligible('scope_violation', changed)
    passed = row.get('passed') is True
    if passed and row.get('verifier_exit') not in (0, None):
        return _ineligible('verifier_inconsistent',
                           (f"verifier_exit={row.get('verifier_exit')}",))
    if passed and row.get('tests_run') != row.get('tests_expected'):
        return _ineligible('test_count_mismatch',
                           (f"tests_run={row.get('tests_run')}",
                            f"tests_expected={row.get('tests_expected')}"))
    return RewardDecision(True, 1.0 if passed else 0.0,
                          'verified_pass' if passed else 'verified_failure')


def summarize(rows, *, editable_paths_by_task=None, frozen_tests_by_task=None):
    editable_paths_by_task = editable_paths_by_task or {}
    frozen_tests_by_task = frozen_tests_by_task or {}
    decisions = []
    for row in rows:
        task_id = str(row.get('task_id') or '')
        decisions.append(score_run(
            row,
            editable_paths=editable_paths_by_task.get(task_id, ()),
            frozen_test_paths=frozen_tests_by_task.get(task_id, ()),
        ))
    eligible = [decision for decision in decisions if decision.eligible]
    reasons = {}
    for decision in decisions:
        if not decision.eligible:
            reasons[decision.reason] = reasons.get(decision.reason, 0) + 1
    return {
        'runs': len(rows),
        'eligible': len(eligible),
        'ineligible': len(decisions) - len(eligible),
        'ineligible_reasons': dict(sorted(reasons.items())),
        'mean_reward': (sum(item.reward for item in eligible) / len(eligible)
                        if eligible else None),
        'decisions': decisions,
    }
