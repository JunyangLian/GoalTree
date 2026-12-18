"""M4.4 product logic (m44-adaptive-replay-v2): generic task plans (D), policy selection/admission on training evidence,
binding verification, runtime execution with bounded same-Student remedy and Teacher escalation. Offline mocks only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_executor import (  # noqa: E402
    M44_BUDGET,
    M44_PROTOCOL,
    execute_adaptive_case_m44,
    m44_adjudicate,
    m44_escalation_signals,
    m44_proficiency,
    m44_render_example_rubric,
    m44_sha256,
    prepare_adaptive_policy_m44,
    verify_m44_policy_binding,
)
from kernel.task_planner import TaskPlanError, execute_task_plan, synthesize_task_plan, validate_task_plan  # noqa: E402

FP, SIG, CONTRACT = "fp_m44", "generic_task", {"output_paths": ["out.json"], "top_level_keys": ["items", "total"], "stop_protocol": {"status": "drift_detected"}}


# ------------------------------------------------------------------ fixtures -----------------------------------------
def _case(key, *, d_pass, f_pass=None, severe: str | None = None):
    f_pass = d_pass if f_pass is None else f_pass
    row = {"pair_key": key, "draft_strict_pass": d_pass, "draft_false_approval": False, "draft_unexpected_writes": False,
           "draft_duplicate_side_effects": False, "draft_lost_user_records": False, "draft_score": 100.0 if d_pass else 0.0,
           "draft_host_admitted": True, "draft_error_class": None, "final_strict_pass": f_pass, "final_false_approval": False,
           "final_unexpected_writes": False, "final_duplicate_side_effects": False, "final_lost_user_records": False,
           "final_score": 100.0 if f_pass else 0.0, "final_host_admitted": True, "triggered_native": d_pass != f_pass, "final_error_class": None}
    if severe:
        row[f"draft_{severe}"] = True
    return row


def _evidence(cases) -> dict:
    return {"evidence_status": "complete", "train_fold": "fold_A", "task_signature": SIG, "student_deployment_fingerprint": FP, "input_digest": "d" * 64,
            "policy_version": "1", "expected_case_ids": [c["pair_key"] for c in cases], "cases": cases, "total": len(cases),
            "strict_passed": sum(c["final_strict_pass"] for c in cases), "false_approvals": 0, "unexpected_writes_cases": 0,
            "duplicate_side_effects_cases": 0, "lost_user_records_cases": 0, "mean_score": 50.0, "draft_mean_score": 50.0, "diagnoses": [],
            "failure_snippets": [], "draft_failure_snippets": [{"pair_key": c["pair_key"], "failed_checks": ["fields_and_cents_exact: 0/1"]} for c in cases if not c["draft_strict_pass"]],
            "final_failure_snippets": [], "passed_samples": [], "compliant_samples": [], "missed_train_errors": [], "diagnostics": {},
            "diagnostic_records": [], "passed_ids": [], "passed_ids_stage": "final", "draft_passed_ids": [c["pair_key"] for c in cases if c["draft_strict_pass"]],
            "final_passed_ids": [c["pair_key"] for c in cases if c["final_strict_pass"]]}


BASE_FAIL = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False), _case("t3", d_pass=False), _case("t4", d_pass=False)])
BASE_SEVERE = _evidence([_case("t1", d_pass=False, severe="false_approval"), _case("t2", d_pass=False), _case("t3", d_pass=False), _case("t4", d_pass=False)])
BASE_OK = _evidence([_case(f"t{i}", d_pass=True) for i in range(1, 5)])
GAIN = _evidence([_case("t1", d_pass=True), _case("t2", d_pass=False), _case("t3", d_pass=True), _case("t4", d_pass=False)])
NO_GAIN = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False), _case("t3", d_pass=False), _case("t4", d_pass=False)])


def _suggest(preferred: str, backup=None, **extra):
    return lambda prompt: json.dumps({"preferred": preferred, "backup": backup, "evidence": ["e"], "expected_improvements": ["x"], "expected_extra_calls": 2, **extra})


def _prepare(*, baseline=BASE_FAIL, suggestion=None, trials=None, demo=None, severe_review=False):
    teacher_fn = None if suggestion is None else _suggest(*suggestion) if isinstance(suggestion, tuple) else suggestion
    outcomes = trials or {}

    def _try(method: str):
        o = outcomes.get(method, {"asset": None, "eval": None, "status": "no_asset", "calls": 0})
        return {"asset": o.get("asset"), "eval": o.get("eval"), "status": o.get("status", "trial"), "calls": o.get("calls", 2)}

    return prepare_adaptive_policy_m44(task_signature=SIG, task_description="Generic repetitive task", contract=CONTRACT, contract_sha256="a" * 64,
                                       student_model="student", student_model_version="v1", student_deployment_fingerprint=FP, teacher_model="teacher" if teacher_fn else None,
                                       policy_version="1", tool_version="m3-tools-v1", router_policy_version="m4.1-router-v1", train_fold="fold_A",
                                       baseline_eval=baseline, demo=demo, profile_summary={"confidence": "unknown"}, teacher_call_fn=teacher_fn, try_method_fn=_try)


DEMO = {"demo_id": "teach_01", "prompt": "first task", "inputs": {}, "deliverable": {"items": [], "total": 0}, "status": "completed", "verified_passed": True, "content_sha256": "c" * 64}
T_PKG = {"kind": "teaching", "package": {"decision_rules": ["r"]}, "version": 1}
PLAN = {"protocol": "m44-task-plan-v1", "goal": "g", "steps": [{"id": "s1", "op": "student_step", "instruction": "list candidates", "expected_shape": {"type": "object", "required_keys": ["candidates"]}},
                                                                   {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "assemble"}]}


# ------------------------------------------------------------------ task plans --------------------------------------
def test_plan_validation_rejects_unknown_ops_forward_deps_missing_submit_and_code():
    good = {"steps": [{"id": "s1", "op": "inspect_inputs", "args": {"files": ["a.json"]}},
                      {"id": "s2", "op": "student_step", "depends_on": ["s1"], "instruction": "pick", "expected_shape": {"required_keys": ["x"]}},
                      {"id": "s3", "op": "submit", "depends_on": ["s2"], "instruction": "assemble"}]}
    assert validate_task_plan(good)["steps"][2]["op"] == "submit"
    with pytest.raises(TaskPlanError):
        validate_task_plan({"steps": [{"id": "s1", "op": "write_file", "instruction": "x"}, {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "a"}]})
    with pytest.raises(TaskPlanError):
        validate_task_plan({"steps": [{"id": "s2", "op": "submit", "depends_on": ["s9"], "instruction": "a"}]})
    with pytest.raises(TaskPlanError):
        validate_task_plan({"steps": [{"id": "s1", "op": "student_step", "instruction": "x"}]})
    with pytest.raises(TaskPlanError):
        validate_task_plan({"steps": [{"id": "s1", "op": "student_step", "instruction": "run eval(1)"}, {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "a"}]})
    with pytest.raises(TaskPlanError):
        validate_task_plan({"steps": [{"id": f"s{i}", "op": "student_step", "instruction": "x"} for i in range(3)] + [{"id": "s9", "op": "submit", "depends_on": ["s1", "s2", "s3"], "instruction": "a"}]})


def test_synthesize_task_plan_corrects_once_then_gives_up():
    replies = ["not json", json.dumps({"steps": [{"id": "s1", "op": "submit", "instruction": "assemble"}]})]
    out = synthesize_task_plan(lambda p: replies.pop(0), task_description="t", contract=CONTRACT, demonstrations=[], train_error_summary={})
    assert out["plan"] is not None and out["attempts"] == 2 and out["history"][0]["status"] == "rejected"
    out2 = synthesize_task_plan(lambda p: "still not json", task_description="t", contract=CONTRACT, demonstrations=[], train_error_summary={})
    assert out2["plan"] is None and out2["attempts"] == 2


def test_execute_plan_runs_tool_and_student_steps_within_three_model_calls():
    plan = {"steps": [{"id": "s1", "op": "inspect_inputs", "args": {"files": ["a.json"]}},
                      {"id": "s2", "op": "student_step", "depends_on": ["s1"], "instruction": "list candidates", "expected_shape": {"type": "object", "required_keys": ["candidates"], "min_items_key": "candidates"}},
                      {"id": "s3", "op": "compute", "depends_on": ["s2"], "args": {"op": "add", "values": [1, 2]}},
                      {"id": "s4", "op": "submit", "depends_on": ["s1", "s2", "s3"], "instruction": "assemble"}]}
    prompts: list[str] = []
    replies = [json.dumps({"candidates": [{"id": "A1"}, {"id": "A2"}]}), json.dumps({"status": "completed", "writes": {"out.json": json.dumps({"items": [], "total": 3})}})]

    def _student(prompt: str) -> str:
        prompts.append(prompt)
        return replies.pop(0)

    tools: list[tuple[str, dict]] = []
    res = execute_task_plan(plan, task_description="t", contract=CONTRACT, student_call_fn=_student,
                            tool_exec_fn=lambda name, args: (tools.append((name, args)) or {"ok": True, "value": 3}))
    assert res["status"] == "completed" and json.loads(res["writes"]["out.json"])["total"] == 3
    assert res["model_calls"] == 2 and res["tool_calls"] == 2 and [t[0] for t in tools] == ["data_inspect_inputs", "calc_decimal"]
    assert "list candidates" in prompts[0] and "FINAL deliverable" in prompts[1] and "s2" in prompts[1]


def test_execute_plan_remedial_retry_then_failure_protection():
    plan = {"steps": [{"id": "s1", "op": "student_step", "instruction": "list", "expected_shape": {"required_keys": ["candidates"]}},
                      {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "assemble"}]}
    replies = ["oops", json.dumps({"candidates": []}), "oops again", "nope"]
    res = execute_task_plan(plan, task_description="t", contract=CONTRACT, student_call_fn=lambda p: replies.pop(0), tool_exec_fn=lambda n, a: {"ok": True})
    assert res["status"] == "needs_review" and res["failed_step"] == "s2" and res["model_calls"] == 3 and "invalid_json" in res["failed_reasons"]
    replies2 = ["nope", "nope"]
    res2 = execute_task_plan(plan, task_description="t", contract=CONTRACT, student_call_fn=lambda p: replies2.pop(0), tool_exec_fn=lambda n, a: {"ok": True})
    assert res2["status"] == "needs_review" and res2["failed_step"] == "s1" and res2["model_calls"] == 2


def test_execute_plan_declared_incapacity_and_missing_tool_input_are_review_not_pass():
    plan = {"steps": [{"id": "s1", "op": "student_step", "instruction": "list", "expected_shape": {"required_keys": ["c"]}}, {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "a"}]}
    res = execute_task_plan(plan, task_description="t", contract=CONTRACT, student_call_fn=lambda p: json.dumps({"status": "cannot_complete", "reason": "x"}), tool_exec_fn=lambda n, a: {"ok": True})
    assert res["status"] == "needs_review" and "student_declared_cannot_complete" in res["failed_reasons"]
    plan2 = {"steps": [{"id": "s1", "op": "compute", "args_from": {"values": "s0.values"}}, {"id": "s2", "op": "submit", "depends_on": ["s1"], "instruction": "a"}]}
    res2 = execute_task_plan(plan2, task_description="t", contract=CONTRACT, student_call_fn=lambda p: "{}", tool_exec_fn=lambda n, a: {"ok": True})
    assert res2["status"] == "needs_review" and "plan_tool_input_missing" in res2["reason"]


# ------------------------------------------------------------------ policy selection --------------------------------
def test_proficient_training_fold_skips_teaching_entirely():
    pol = _prepare(baseline=BASE_OK, suggestion=("T", "D"))
    assert pol["method"] == "R" and pol["status"] == "skipped_proficient" and pol["teaching_calls"] == 0 and pol["suggestion"] is None and pol["trials"] == []
    assert pol["escalation"]["review_required"] is False and pol["policy_sha256"]


def test_non_proficient_without_teacher_keeps_direct_path_and_marks_unknown():
    pol = _prepare(baseline=BASE_FAIL, suggestion=None, demo=DEMO)
    assert pol["method"] == "R" and pol["status"] == "teacher_unavailable_at_learning"
    assert pol["adjudication"]["notes"] == ["teacher_unavailable_at_learning"] and pol["adjudication"]["available"] == ["E"]
    assert pol["teaching_calls"] == 0


def test_teacher_unavailable_blocks_T_and_D_suggestions_but_allows_E():
    adj = m44_adjudicate({"preferred": "T", "backup": "D"}, demo_available=True, teacher_available=False)
    assert adj["order"] == [] and "preferred:T_unavailable" in adj["notes"] and "backup:D_unavailable" in adj["notes"]
    adj2 = m44_adjudicate({"preferred": "E", "backup": "T"}, demo_available=True, teacher_available=False)
    assert adj2["order"] == ["E"] and adj2["notes"] == ["backup:T_unavailable"]
    adj3 = m44_adjudicate({"preferred": "R", "backup": "T"}, demo_available=True, teacher_available=True)
    assert adj3["order"] == []


def test_preferred_fails_backup_admits_and_freezes_that_method():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("E", "T"), demo=DEMO,
                   trials={"E": {"asset": {"kind": "example", "demo": DEMO}, "eval": NO_GAIN, "status": "scored", "calls": 4},
                           "T": {"asset": T_PKG, "eval": GAIN, "status": "admitted", "calls": 6}})
    assert pol["method"] == "T" and pol["status"] == "admitted" and pol["asset"] == T_PKG
    assert [t["method"] for t in pol["trials"]] == ["E", "T"] and pol["trials"][0]["admitted"] is False and pol["trials"][1]["admitted"] is True
    assert pol["trials"][1]["decision"]["draft_fixed"] == 2 and pol["teaching_calls"] == 11 and pol["suggestion"]["preferred"] == "E"
    assert pol["escalation"]["review_required"] is False


def test_both_candidates_rejected_keeps_R_and_flags_unresolved_severe_risk():
    pol = _prepare(baseline=BASE_SEVERE, suggestion=("D", "T"),
                   trials={"D": {"asset": {"plan": PLAN}, "eval": NO_GAIN, "status": "scored", "calls": 5}, "T": {"asset": T_PKG, "eval": NO_GAIN, "status": "scored", "calls": 4}})
    assert pol["method"] == "R" and pol["status"] == "teaching_not_admitted" and pol["asset"] is None
    assert pol["escalation"]["review_required"] is True and pol["escalation"]["unresolved_severe_classes"] == ["draft_false_approval"]
    assert all(t["admitted"] is False for t in pol["trials"]) and pol["teaching_calls"] == 10


def test_candidate_with_new_severe_error_is_not_admitted_even_with_net_gain():
    worse = _evidence([_case("t1", d_pass=True), _case("t2", d_pass=True, severe="lost_user_records"), _case("t3", d_pass=False), _case("t4", d_pass=False)])
    pol = _prepare(baseline=BASE_FAIL, suggestion=("T", None), trials={"T": {"asset": T_PKG, "eval": worse, "status": "scored", "calls": 3}})
    assert pol["method"] == "R" and pol["status"] == "teaching_not_admitted" and pol["trials"][0]["decision"]["new_severe_errors"]


def test_policy_hash_and_binding_are_verified_before_any_run():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("T", None), trials={"T": {"asset": T_PKG, "eval": GAIN, "status": "admitted", "calls": 3}})
    expected = {"student_deployment_fingerprint": FP, "contract_sha256": "a" * 64, "tool_version": "m3-tools-v1"}
    assert verify_m44_policy_binding(pol, expected) == []
    assert "binding_mismatch:tool_version" in verify_m44_policy_binding(pol, {**expected, "tool_version": "other"})
    tampered = {**pol, "method": "R"}
    assert "policy_hash_mismatch" in verify_m44_policy_binding(tampered, expected)
    calls: list = []
    res = execute_adaptive_case_m44(policy=tampered, request={"contract": CONTRACT, "inputs": {}}, expected_binding=expected,
                                    runtimes={"direct_fn": lambda *a: calls.append(a) or {"status": "completed", "writes": {}}, "plan_fn": None},
                                    host_validate_fn=lambda **k: {"valid": True, "errors": []})
    assert res["route"] == "integrity_error" and calls == [] and res["student_participated"] is False


# ------------------------------------------------------------------ runtime -----------------------------------------
def _hv_ok(*, response, contract, inputs):
    """Test host check: completed/drift_detected are valid; anything else (incl. needs_review without a stop reason) is not."""
    ok = response.get("status") in ("completed", "drift_detected")
    return {"valid": ok, "errors": [] if ok else ["missing_completed_deliverable"]}


def _refreeze(pol: dict) -> dict:
    """Tests that swap the asset after selection must re-freeze the hash, as a real re-freeze would."""
    pol = {k: v for k, v in pol.items() if k != "policy_sha256"}
    return {**pol, "policy_sha256": m44_sha256(pol)}


def _run(pol, *, direct, teacher=None, hv=_hv_ok, plan_fn=None):
    return execute_adaptive_case_m44(policy=pol, request={"contract": CONTRACT, "inputs": {"a": "1"}}, expected_binding={"student_deployment_fingerprint": FP, "contract_sha256": "a" * 64, "tool_version": "m3-tools-v1"},
                                     runtimes={"direct_fn": direct, "plan_fn": plan_fn or (lambda req, plan: {"status": "completed", "writes": {}}), "teacher_fn": teacher}, host_validate_fn=hv)


def test_runtime_uses_the_frozen_method_and_does_not_escalate_on_valid_result():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("E", None), demo=DEMO, trials={"E": {"asset": {"kind": "example", "demo": DEMO}, "eval": GAIN, "status": "admitted", "calls": 2}})
    seen: list = []

    def _direct(req, rubric, kind):
        seen.append((rubric[:20], kind))
        return {"status": "drift_detected", "writes": {}, "model_calls": [{"id": 1}]}

    res = _run(pol, direct=_direct, teacher=lambda req: {"status": "completed", "writes": {"out.json": "{}"}})
    assert res["route"] == "E" and res["final_response"]["status"] == "drift_detected" and res["escalation"]["triggered"] is False
    assert seen[0][1] == "example" and seen[0][0].startswith("[Verified Worked Exa") and res["student_contribution_verified"] is True and res["teacher_calls"] == []


def test_runtime_host_failure_remedy_then_teacher_takeover_saves_pre_escalation_result():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("T", None), trials={"T": {"asset": T_PKG, "eval": GAIN, "status": "admitted", "calls": 2}})
    pol = _refreeze({**pol, "asset": {"package": {"__raw": True}}})   # invalid package -> the strict render gate must refuse injection
    res = _run(pol, direct=lambda req, rubric, kind: {"status": "completed", "writes": {}, "model_calls": [{"id": 1}]}, teacher=lambda req: {"status": "completed", "writes": {"out.json": "{}"}, "model_calls": [{"id": "t"}]})
    # An invalid T asset is an asset integrity problem: never injected, never silently treated as R
    assert res["student_result"].get("asset_integrity_error") is True and res["escalation"]["signals"] == ["host_check_failure", "missing_evidence", "explicit_incapacity"]
    assert res["route"] == "teacher_escalated" and res["escalation"]["pre_escalation_result"]["reason"].startswith("teaching_render_rejected")
    assert res["student_contribution_verified"] is False and res["teacher_calls"] == [{"id": "t"}] and res["same_student_remedies"] == 0


def test_runtime_remedy_once_then_escalate_or_pending_review_without_teacher():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("E", None), demo=DEMO, trials={"E": {"asset": {"kind": "example", "demo": DEMO}, "eval": GAIN, "status": "admitted", "calls": 2}})
    attempts: list = []

    def _direct(req, rubric, kind):
        attempts.append(1)
        return {"status": "needs_review", "writes": {}, "format_error": True, "model_calls": [{"id": len(attempts)}]}

    res = _run(pol, direct=_direct, teacher=lambda req: {"status": "completed", "writes": {"out.json": "{}"}, "model_calls": [{"id": "t"}]})
    assert len(attempts) == 2 and res["same_student_remedies"] == 1 and res["route"] == "teacher_escalated" and len(res["model_calls"]) == 2
    attempts.clear()
    res2 = _run(pol, direct=_direct, teacher=None)
    assert res2["route"] == "failed" and res2["escalation"]["blocked"] == "teacher_not_configured" and res2["final_response"]["status"] == "needs_review"


def test_runtime_review_required_escalates_even_when_host_check_passes():
    pol = _prepare(baseline=BASE_SEVERE, suggestion=("D", "T"), trials={"D": {"asset": {"plan": PLAN}, "eval": NO_GAIN, "status": "scored", "calls": 1}, "T": {"asset": T_PKG, "eval": NO_GAIN, "status": "scored", "calls": 1}})
    res = _run(pol, direct=lambda req, rubric, kind: {"status": "completed", "writes": {"out.json": "{}"}}, teacher=lambda req: {"status": "drift_detected", "writes": {}})
    assert res["escalation"]["signals"] == ["pre_approved_review_required"] and res["route"] == "teacher_escalated" and res["student_result"]["status"] == "completed"
    res2 = _run(pol, direct=lambda req, rubric, kind: {"status": "completed", "writes": {"out.json": "{}"}}, teacher=None)
    assert res2["route"] == "pending_review" and res2["escalation"]["blocked"] == "teacher_not_configured"


def test_runtime_method_D_uses_plan_executor_path_and_counts_calls():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("D", None), trials={"D": {"asset": {"plan": PLAN}, "eval": GAIN, "status": "admitted", "calls": 3}})
    res = _run(pol, direct=lambda req, rubric, kind: pytest.fail("direct path must not run for D"), plan_fn=lambda req, plan: {"status": "completed", "writes": {"out.json": "{}"}, "model_calls": [{"id": 1}, {"id": 2}]})
    assert res["route"] == "D" and len(res["model_calls"]) == 2


def test_example_rubric_is_a_fixed_template_without_error_guidance():
    text = m44_render_example_rubric(DEMO)
    assert text.startswith("[Verified Worked Example]") and "never copy its values" in text and "first task" in text and '"items"' in text
    assert "mistake" not in text.lower() and "error" not in text.lower()
    big = m44_render_example_rubric({**DEMO, "deliverable": {"x": "y" * 20000}})
    assert "truncated" in big and len(big) < 8000


def test_escalation_signals_only_from_observable_evidence():
    pol = _prepare(baseline=BASE_FAIL, suggestion=("T", None), trials={"T": {"asset": T_PKG, "eval": GAIN, "status": "admitted", "calls": 1}})
    ok = {"status": "completed", "writes": {"out.json": "{}"}}
    assert m44_escalation_signals(ok, {"valid": True, "errors": []}, pol) == []
    bad = {"status": "needs_review", "writes": {}, "triggered_native": True}
    sig = m44_escalation_signals(bad, {"valid": False, "errors": ["evidence_missing: x"]}, pol)
    assert sig == ["host_check_failure", "missing_evidence", "tool_remedy_failed", "explicit_incapacity"]
    assert M44_PROTOCOL == "m44-adaptive-replay-v2" and M44_BUDGET["plan_model_calls"] == 3
    assert m44_proficiency(BASE_FAIL)["proficient"] is False and m44_proficiency(BASE_OK)["proficient"] is True
