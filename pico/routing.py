"""Deterministic strategy routing for evolution decisions (P5 interface).

This module is a pure policy table: no model calls, no file writes and no
permission changes. A Teacher-assisted success is explicitly not counted as a
Student success, and infrastructure/contract failures never trigger training.
"""
from dataclasses import dataclass

ACTIONS = ('retry_prompt', 'load_skill', 'sft_candidate', 'grpo_candidate',
           'teacher_takeover', 'stop')

FORMAT_CLASSES = {'output_format', 'planning', 'tool_arguments', 'tool_selection'}
REASONING_CLASSES = {'insufficient_reasoning', 'capability_limit'}
HOST_CLASSES = {'constraint_violation', 'infrastructure', 'context_missing'}


@dataclass(frozen=True)
class RouteInputs:
    task_type: str
    student_success: bool
    failure_class: str = ''
    teacher_intervention: bool = False
    verify_passed: bool = False
    repeated_failures: int = 0
    sft_active: bool = False
    reward_stable: bool = False
    high_value: bool = False
    skill_available: bool = False
    teacher_available: bool = False


@dataclass(frozen=True)
class RouteDecision:
    action: str
    reason: str
    counts_as_student: bool


def decide(inputs: RouteInputs):
    if inputs.teacher_intervention:
        return RouteDecision('stop', 'teacher_assisted_not_student', False)
    if inputs.student_success and inputs.verify_passed:
        return RouteDecision('stop', 'verified_success', True)
    if inputs.failure_class in HOST_CLASSES:
        return RouteDecision('stop', 'host_or_contract_issue', True)
    if (inputs.high_value and inputs.teacher_available and
            inputs.repeated_failures >= 3):
        return RouteDecision('teacher_takeover', 'repeated_high_value_failure', False)
    if inputs.failure_class in FORMAT_CLASSES:
        if inputs.skill_available and inputs.repeated_failures >= 2:
            return RouteDecision('load_skill', 'repeated_format_failure', True)
        return RouteDecision('retry_prompt', 'format_failure', True)
    if inputs.failure_class in REASONING_CLASSES:
        if inputs.sft_active and inputs.reward_stable:
            return RouteDecision('grpo_candidate', 'sft_active_with_stable_reward', True)
        if inputs.repeated_failures >= 2:
            return RouteDecision('sft_candidate', 'repeated_reasoning_failure', True)
        return RouteDecision('retry_prompt', 'reasoning_failure', True)
    return RouteDecision('retry_prompt', 'unknown_failure', True)
