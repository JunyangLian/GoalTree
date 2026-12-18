
import json

import pytest

from kernel.repeatable import RepeatableRunner
from kernel.schedule_flow import (FIELD_GROUPS, ScheduleFlowError, SearchLimit, compile_schedule_flow,
                                policy_digest, solve_schedule)


POLICY = "Cover all shifts and minimize avoidance and reassignment penalties."
FIELDS = {group: {key: key for key in keys} for group, keys in FIELD_GROUPS.items()}


def spec():
    return compile_schedule_flow({"kind": "shift_schedule", "version": 1,
                                  "policy_sha256": policy_digest(POLICY), "fields": FIELDS})


def staff(*, cap=2, avoid=()):
    return {"skills": ["desk"], "available": ["A", "B"], "max_shifts": cap, "avoid": list(avoid)}


def roster():
    return {
        "shifts": {"A": {"skill": "desk", "start": 8, "end": 10},
                   "B": {"skill": "desk", "start": 10, "end": 12}},
        "staff": {"Jo": staff(cap=1, avoid=("A",)), "Li": staff(cap=1)},
        "previous": {"A": "Jo", "B": "Li"},
        "policy": {"closed": [], "avoid_cost": 5, "change_cost": 1},
    }


def inputs(value):
    return {"roster.json": json.dumps(value), "policy.txt": POLICY}


def artifact(result):
    return json.loads(result["writes"]["schedule.json"])


def test_solver_uses_current_policy_weights_and_finds_global_minimum():
    problem = roster()
    result, _ = solve_schedule(spec(), inputs(problem))
    assert artifact(result) == {"assignments": {"A": "Li", "B": "Jo"}, "penalty": 2}
    problem["policy"]["change_cost"] = 10
    result, _ = solve_schedule(spec(), inputs(problem))
    assert artifact(result) == {"assignments": {"A": "Jo", "B": "Li"}, "penalty": 5}


def test_touching_intervals_are_allowed_but_overlap_and_closure_are_infeasible():
    problem = roster()
    problem["staff"] = {"Jo": staff()}
    assert solve_schedule(spec(), inputs(problem))[0]["status"] == "completed"
    problem["shifts"]["B"]["start"] = 9
    blocked, trace = solve_schedule(spec(), inputs(problem))
    assert blocked == {"status": "needs_review", "reason": "conflicting_required"}
    assert trace[-1]["outcome"] == "no_feasible_assignment"
    problem["policy"]["closed"] = ["A"]
    assert solve_schedule(spec(), inputs(problem))[1][-1]["outcome"] == "required_shift_closed"


def test_search_limit_is_distinguished_from_proven_infeasibility():
    with pytest.raises(SearchLimit, match="before proving optimality"):
        solve_schedule(spec(), inputs(roster()), node_limit=1)
    runner = RepeatableRunner(None, None, offline=True, family="shift_scheduling")
    changed = inputs(roster())
    changed["policy.txt"] += " New rule."
    result = runner.execute_schedule_contract({"executable": spec()}, changed)
    assert result == {"status": "needs_review", "reason": "other"}
    assert runner.last_trace[-1]["outcome"] == "invalid_inputs"


def test_solver_uses_compiled_field_names_and_rejects_wrong_input_shape():
    contract = spec()
    contract["fields"]["shift"]["skill"] = "required"
    problem = roster()
    with pytest.raises(ScheduleFlowError, match="missing fields"):
        solve_schedule(contract, inputs(problem))
    for row in problem["shifts"].values():
        row["required"] = row.pop("skill")
    result, _ = solve_schedule(contract, inputs(problem))
    assert artifact(result)["penalty"] == 2


class Teacher:
    model = "fixture"

    def complete(self, prompt, max_tokens):
        return json.dumps({"fields": FIELDS})


def test_learner_accepts_distinct_demo_optimum_and_reuses_without_model(tmp_path):
    problem = roster()
    problem["policy"]["avoid_cost"] = 0
    problem["policy"]["change_cost"] = 0
    sources = inputs(problem)
    candidate = artifact(solve_schedule(spec(), sources)[0])
    other_assignment = {key: "Jo" if value == "Li" else "Li"
                        for key, value in candidate["assignments"].items()}
    runner = RepeatableRunner(Teacher(), None, root=tmp_path, family="shift_scheduling")
    demonstration = {"writes": {"schedule.json": json.dumps({
        "assignments": other_assignment, "penalty": 0,
    })}}
    learned = runner.learn_schedule_contract(demonstration, sources)
    assert learned["status"] == "completed"
    offline = RepeatableRunner(None, None, offline=True, family="shift_scheduling")
    assert artifact(offline.execute_schedule_contract(learned["workflow"], sources)) == candidate
    assert {step["model"] for step in offline.stages} == {"engine:schedule"}
