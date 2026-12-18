"""M4.4.1 tests: D compile/execute fixes, request-level signals/remedy/escalation, separate review sources."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_executor import _host_validate_response, m44_sha256  # noqa: E402
from kernel.adaptive_executor_m441 import (  # noqa: E402
    M441_PROTOCOL,
    M441_SIGNALS,
    decide_same_student_remedy,
    execute_adaptive_case_m441,
    m441_request_signals,
    prepare_adaptive_policy_m441,
    verify_m441_policy_binding,
)
from kernel.student_tools import RestrictedToolRegistry  # noqa: E402
from kernel.task_planner import (  # noqa: E402
    TaskPlanError,
    build_step_prompt,
    execute_task_plan,
    validate_submit_envelope,
    validate_task_plan,
    validate_tool_arguments,
)

CONTRACT = {"output_paths": ["o.json"], "top_level_keys": ["items", "total"],
            "enums": {"status": ["a", "b"]}, "pinned_policy_files": ["policy.json"], "dynamic_param_files": ["params.json"]}


def _req():
    return {"contract": CONTRACT, "inputs": {"policy.json": json.dumps({"policy_version": "v1", "supported_versions": ["v1"]}),
                                              "params.json": json.dumps({"limit": 10}), "data.json": json.dumps({"items": []})}}


# ------------------------------------------------------------------ D compiler / executor ---------------------------
def test_historical_plans_are_rejected_at_compile_time():
    base = Path(__file__).resolve().parents[2] / "GoalTree-Benchmark" / "results" / "cross-domain" / "m4-4-adaptive-20261217-181119" / "assets" / "units"
    if not base.is_dir():
        pytest.skip("historical batch not present")
    with pytest.raises(TaskPlanError) as e1:
        validate_task_plan(json.loads((base / "retail_returns" / "task_plan.json").read_text("utf-8"))["plan"])
    assert e1.value.code == "invalid_arg_path"
    with pytest.raises(TaskPlanError) as e2:
        validate_task_plan(json.loads((base / "personal_ledger" / "task_plan.json").read_text("utf-8"))["plan"])
    assert e2.value.code in {"args_from_field_undeclared", "args_from_unknown_step"}
    lit = json.loads((base / "literature_screening" / "task_plan.json").read_text("utf-8"))["plan"]
    assert validate_task_plan(lit)["protocol"]


def test_plan_rejects_unknown_refs_bad_dynamic_paths_and_bad_tool_args():
    base_steps = [{"id": "s1", "op": "student_step", "instruction": "pick", "expected_shape": {"required_keys": ["rows"]}}]
    bad_dyn = {"steps": [*base_steps, {"id": "s2", "op": "compute", "args": {"op": "add"}, "args_from": {"values": "s1.rows[*].(x*y)"}},
                                    {"id": "s3", "op": "submit", "instruction": "a"}]}
    with pytest.raises(TaskPlanError) as e:
        validate_task_plan(bad_dyn)
    assert e.value.code == "invalid_arg_path"
    undeclared = {"steps": [*base_steps, {"id": "s2", "op": "check_conservation", "args_from": {"items": "s1.rows", "total": "s1.total"}},
                            {"id": "s3", "op": "submit", "instruction": "a"}]}
    with pytest.raises(TaskPlanError) as e2:
        validate_task_plan(undeclared)
    assert e2.value.code == "args_from_field_undeclared"
    bad_tool = {"steps": [{"id": "s1", "op": "query_records", "args": {"files": "data.json"}},
                          {"id": "s2", "op": "submit", "instruction": "a"}]}
    with pytest.raises(TaskPlanError) as e3:
        validate_task_plan(bad_tool)
    assert e3.value.code == "tool_args_invalid"
    bad_input = {"steps": [{"id": "s1", "op": "submit", "instruction": "a", "input_from": ["s9"]}]}
    with pytest.raises(TaskPlanError) as e4:
        validate_task_plan(bad_input)
    assert e4.value.code == "input_from_unknown"


def test_real_registry_tool_chain_runs_to_valid_submit_and_host_serializes_only_complete_objects(tmp_path):
    plan = validate_task_plan({"steps": [
        {"id": "s1", "op": "check_stop_conditions"},
        {"id": "s2", "op": "query_records", "args": {"files": ["data.json"]}},
        {"id": "s3", "op": "compute", "args": {"op": "add", "values": [10, 5]}},
        {"id": "s4", "op": "check_conservation", "args": {"total": 15, "amount_field": "amount"}, "args_from": {"items": "s2.result.rows"}},
        {"id": "s5", "op": "verify_evidence", "args": {"refs": ["notes.txt:A"]}},
        {"id": "s6", "op": "submit", "instruction": "assemble"},
    ]})
    inputs = {"data.json": json.dumps({"items": [{"id": "A", "amount": 10}, {"id": "B", "amount": 5}]}),
              "notes.txt": "[A] hello\n[B] world"}
    registry = RestrictedToolRegistry(inputs=inputs, contract={"output_paths": ["o.json"], "top_level_keys": ["items", "total"]})
    calls = []

    def student(prompt: str) -> str:
        calls.append(prompt)
        return json.dumps({"status": "completed", "writes": {"o.json": {"items": [], "total": 15}}})

    res = execute_task_plan(plan, task_description="t", contract={"output_paths": ["o.json"], "top_level_keys": ["items", "total"]},
                            student_call_fn=student, tool_exec_fn=registry.execute, inputs=inputs)
    assert res["status"] == "completed" and isinstance(res["writes"]["o.json"], str)
    assert json.loads(res["writes"]["o.json"]) == {"items": [], "total": 15}
    assert res["model_calls"] == 1 and res["tool_calls"] == 5 and res["host_only_stop"] is False
    assert res["host_serialized_paths"] == ["o.json"] and res["empty_tool_outputs"] == []
    assert len(calls) == 1


def test_authoritative_stop_is_zero_write_host_only_and_skips_student():
    plan = validate_task_plan({"steps": [{"id": "s1", "op": "check_stop_conditions"},
                                         {"id": "s2", "op": "submit", "instruction": "assemble"}]})
    inputs = {"policy.json": json.dumps({"policy_version": "v2", "supported_versions": ["v1"]})}
    contract = {"output_paths": ["o.json"], "pinned_policy_files": ["policy.json"]}
    registry = RestrictedToolRegistry(inputs=inputs, contract=contract)
    res = execute_task_plan(plan, task_description="t", contract=contract,
                            student_call_fn=lambda p: (_ for _ in ()).throw(AssertionError("no Student call")),
                            tool_exec_fn=registry.execute, inputs=inputs)
    assert res["status"] == "drift_detected" and res["reason"] == "stop_policy_drift"
    assert res["writes"] == {} and res["host_only_stop"] is True and res["model_calls"] == 0 and res["technical_failure"] is False


def test_submit_envelope_and_tool_arg_validation():
    contract = {"output_paths": ["o.json"], "top_level_keys": ["items"]}
    assert validate_submit_envelope(["not", "object"], contract)[1] == ["envelope_not_object"]
    _, errs, _ = validate_submit_envelope({"status": "completed", "writes": {"bad.json": "{}"}}, contract)
    assert any("unexpected_output_path" in e for e in errs)
    _, errs2, _ = validate_submit_envelope({"status": "drift_detected", "writes": {"o.json": "{}"}, "reason": "stop_policy_drift"}, contract)
    assert "stop_status_must_have_empty_writes" in errs2
    _, errs3, _ = validate_submit_envelope({"status": "needs_review", "writes": {}, "reason": "token_budget_preflight_stop:1"}, contract)
    assert any("technical_reason_not_legal_stop" in e for e in errs3)
    _, errs4, _ = validate_submit_envelope({"status": "completed", "writes": {"o.json": "not json"}, "extra": 1}, contract)
    assert any("unexpected_envelope_keys" in e for e in errs4) and any("invalid_writes_json" in e for e in errs4)
    assert validate_tool_arguments("query_records", {"files": "x"}, phase="compile")
    assert validate_tool_arguments("verify_evidence", {"refs": [{"x": 1}]}, phase="runtime")


def test_runtime_tool_failure_and_type_mismatch_are_explicit_and_failed_reply_keeps_metadata():
    plan = validate_task_plan({"steps": [
        {"id": "s1", "op": "student_step", "instruction": "list", "expected_shape": {"required_keys": ["refs"]}},
        {"id": "s2", "op": "verify_evidence", "args_from": {"refs": "s1.refs"}},
        {"id": "s3", "op": "submit", "instruction": "a"},
    ]})
    inputs = {"notes.txt": "[A] hello"}
    contract = {"output_paths": ["o.json"]}
    registry = RestrictedToolRegistry(inputs=inputs, contract=contract)
    # Student returns a wrong type for refs -> runtime tool argument validation catches it (not a silent pass).
    res = execute_task_plan(plan, task_description="t", contract=contract, inputs=inputs,
                            student_call_fn=lambda p: json.dumps({"refs": [{"bad": 1}]}), tool_exec_fn=registry.execute)
    assert res["status"] == "needs_review" and res["reason"].startswith("plan_tool_input_invalid")
    assert res["failure_stage"] == "tool_args" and res["technical_failure"] is True
    # Tool execution error (division by zero) is explicit too.
    plan2 = validate_task_plan({"steps": [{"id": "s1", "op": "compute", "args": {"op": "div", "values": [1, 0]}},
                                          {"id": "s2", "op": "submit", "instruction": "a"}]})
    res2 = execute_task_plan(plan2, task_description="t", contract=contract, inputs=inputs,
                             student_call_fn=lambda p: "{}", tool_exec_fn=registry.execute)
    assert res2["status"] == "needs_review" and "tool_failed:s1" in res2["reason"]
    # Student invalid JSON keeps excerpt / stage / reason / exact retry count.
    plan3 = validate_task_plan({"steps": [{"id": "s1", "op": "submit", "instruction": "a"}]})
    replies = ["oops", "still oops"]
    res3 = execute_task_plan(plan3, task_description="t", contract=contract, inputs=inputs,
                             student_call_fn=lambda p: replies.pop(0), tool_exec_fn=registry.execute)
    assert res3["status"] == "needs_review" and res3["failure_stage"] == "parse" and res3["retry_count"] == 1
    assert res3["reply_excerpt"].startswith("still oops") and "invalid_json" in res3["failed_reasons"]


def test_student_prompt_contains_full_task_rules_and_dynamic_params():
    long_desc = "RULES:" + ("x" * 3000) + "END_SENTINEL"
    step = {"id": "s1", "op": "submit", "instruction": "assemble"}
    prompt = build_step_prompt(step=step, task_description=long_desc, contract=CONTRACT, step_inputs={}, inputs=_req()["inputs"])
    assert "END_SENTINEL" in prompt and "policy_version" in prompt and "limit" in prompt


# ------------------------------------------------------------------ signals / remedy / escalation -------------------
def _sig(**kw):
    base = {"status": "completed", "writes": {"o.json": json.dumps({"items": [], "total": 0})}}
    base.update(kw)
    return base


def test_technical_failures_are_never_legal_stops_and_policy_drift_is_legal():
    policy = {"escalation": {"signals": list(M441_SIGNALS)}}
    req = _req()
    hv = _host_validate_response(response=_sig(status="needs_review", writes={}, reason="token_budget_preflight_stop:used=1"), contract=CONTRACT, inputs=req["inputs"])
    info = m441_request_signals(response={"status": "needs_review", "writes": {}, "reason": "token_budget_preflight_stop:used=1"},
                                host_validation=hv, policy=policy, request=req, contract=CONTRACT, inputs=req["inputs"])
    assert info["classification"] == "technical_failure" and "technical_failure" in info["signals"] and not info["legal_business_stop"]
    assert "budget_exhausted" in info["signals"] and hv["valid"] is False
    hv2 = _host_validate_response(response={"status": "needs_review", "writes": {}, "reason": "plan_tool_input_missing:s4:values"},
                                  contract=CONTRACT, inputs=req["inputs"])
    assert hv2["valid"] is False and hv2.get("technical_failure") is True
    # policy drift legal stop detected by the authoritative guard
    drift_inputs = {"policy.json": json.dumps({"policy_version": "v2", "supported_versions": ["v1"]})}
    resp = {"status": "drift_detected", "writes": {}, "reason": "stop_policy_drift"}
    hv3 = _host_validate_response(response=resp, contract=CONTRACT, inputs=drift_inputs)
    info3 = m441_request_signals(response=resp, host_validation=hv3, policy=policy,
                                 request={"contract": CONTRACT, "inputs": drift_inputs}, contract=CONTRACT, inputs=drift_inputs)
    assert hv3["valid"] is True and info3["classification"] == "legal_business_stop" and info3["signals"] == []
    # legal empty result deliverable is deliverable (no false stop)
    resp4 = _sig(writes={"o.json": json.dumps({"items": [], "total": 0})})
    hv4 = _host_validate_response(response=resp4, contract=CONTRACT, inputs=req["inputs"])
    info4 = m441_request_signals(response=resp4, host_validation=hv4, policy=policy, request=req, contract=CONTRACT, inputs=req["inputs"])
    assert info4["classification"] == "deliverable" and info4["signals"] == []


def test_required_id_coverage_only_when_structure_proves_it():
    policy = {"escalation": {"signals": list(M441_SIGNALS)}}
    inputs = {"runs.jsonl": json.dumps({"run_id": "R1"}) + "\n" + json.dumps({"run_id": "R2"}) + "\n"}
    contract_no = CONTRACT  # no public completeness constraint -> never judged from structure alone
    req_no = {"contract": contract_no, "inputs": inputs}
    resp_bad = _sig(writes={"o.json": json.dumps({"runs": [{"run_id": "R1"}]})})
    hv = {"valid": True, "errors": [], "stop_guard": {"should_stop": False}}
    info_no = m441_request_signals(response=resp_bad, host_validation=hv, policy=policy, request=req_no, contract=contract_no, inputs=inputs)
    assert "required_id_coverage_incomplete" not in info_no["signals"] and info_no["coverage"]["applicable"] is False
    contract = {**CONTRACT, "required_id_coverage": True, "required_id_fields": ["run_id"]}
    req = {"contract": contract, "inputs": inputs}
    info = m441_request_signals(response=resp_bad, host_validation=hv, policy=policy, request=req, contract=contract, inputs=inputs)
    assert "required_id_coverage_incomplete" in info["signals"] and info["coverage"]["missing"] == ["R2"]
    resp_ok = _sig(writes={"o.json": json.dumps({"runs": [{"run_id": "R1"}, {"run_id": "R2"}]})})
    info2 = m441_request_signals(response=resp_ok, host_validation=hv, policy=policy, request=req, contract=contract, inputs=inputs)
    assert "required_id_coverage_incomplete" not in info2["signals"]


def _fake_policy(method="R", **esc_over):
    esc = {"allowed": True, "signals": list(M441_SIGNALS), "max_takeovers": 1, "user_required_review": False,
           "permission_restrictions": [], "teacher_risk_hint": False, "teacher_risk_hint_source": None,
           "unresolved_severe_classes": [], "review_required": False}
    esc.update(esc_over)
    pol = {"protocol": M441_PROTOCOL, "method": method, "status": "admitted", "asset": None, "budget": {"same_student_remedies": 1, "teacher_takeovers_per_task": 1},
           "binding": {"student_deployment_fingerprint": "fp", "contract_sha256": "a" * 64, "tool_version": "m3-tools-v1",
                       "router_policy_version": "m4.1-router-v1", "policy_version": "v", "teacher_model": "t"},
           "escalation": esc}
    pol["policy_sha256"] = m44_sha256(pol)
    return pol


def _fake_hv(*, response, contract, inputs):
    ok = response.get("status") == "completed" and isinstance(response.get("writes"), dict) and "o.json" in response["writes"]
    return {"valid": ok, "errors": [] if ok else ["missing_completed_deliverable"], "stop_guard": {"should_stop": False},
            "classification": "deliverable" if ok else "contract_mismatch"}


def test_teacher_risk_hint_is_not_user_review_requirement():
    cases = [{"pair_key": "t1", "draft_strict_pass": False, "draft_false_approval": False, "draft_unexpected_writes": False,
              "draft_duplicate_side_effects": False, "draft_lost_user_records": False, "draft_score": 0.0, "draft_host_admitted": True,
              "draft_error_class": None, "final_strict_pass": False, "final_false_approval": False, "final_unexpected_writes": False,
              "final_duplicate_side_effects": False, "final_lost_user_records": False, "final_score": 0.0, "final_host_admitted": True,
              "final_error_class": None, "triggered_native": False}]
    base = {"evidence_status": "complete", "train_fold": "fold_A", "task_signature": "sig", "student_deployment_fingerprint": "fp",
            "input_digest": "d" * 64, "policy_version": "v", "expected_case_ids": ["t1"], "cases": cases, "total": 1,
            "strict_passed": 0, "draft_strict_passed": 0, "false_approvals": 0, "unexpected_writes_cases": 0,
            "duplicate_side_effects_cases": 0, "lost_user_records_cases": 0, "mean_score": 0.0, "draft_mean_score": 0.0,
            "diagnoses": [], "failure_snippets": [], "draft_failure_snippets": [], "final_failure_snippets": [],
            "passed_samples": [], "compliant_samples": [], "missed_train_errors": [], "diagnostics": {},
            "diagnostic_records": [], "passed_ids": [], "passed_ids_stage": "draft", "draft_passed_ids": [], "final_passed_ids": []}
    pol = prepare_adaptive_policy_m441(
        task_signature="sig", task_description="d", contract=CONTRACT, contract_sha256="a" * 64, student_model="s",
        student_model_version="v1", student_deployment_fingerprint="fp", teacher_model="t", policy_version="v",
        tool_version="m3-tools-v1", router_policy_version="r", train_fold="fold_A", baseline_eval=base, demo=None,
        profile_summary={}, teacher_call_fn=lambda p: json.dumps({"preferred": "R", "backup": None, "keep_review_required": True}),
        try_method_fn=lambda m: {"asset": None, "eval": None, "status": "x", "calls": 0})
    assert pol["escalation"]["teacher_risk_hint"] is True and pol["escalation"]["teacher_risk_hint_source"] == "teacher_suggestion"
    assert pol["escalation"]["review_required"] is False and pol["escalation"]["user_required_review"] is False
    res = execute_adaptive_case_m441(policy=pol, request={"contract": CONTRACT, "inputs": {}},
                                     expected_binding={"student_deployment_fingerprint": "fp", "contract_sha256": "a" * 64,
                                                       "tool_version": "m3-tools-v1", "router_policy_version": "r", "policy_version": "v"},
                                     runtimes={"direct_fn": lambda req, rubric, kind: {"status": "completed", "writes": {"o.json": "{}"}, "model_calls": []},
                                               "plan_fn": lambda req, plan: {}, "teacher_fn": lambda req: pytest.fail("risk hint alone must not escalate")},
                                     host_validate_fn=_fake_hv)
    assert res["route"] == "R" and res["teacher_escalated"] is False and res["signals"] == []


def test_remedy_decision_guards_budget_duplicate_and_prior_remedy():
    pol = _fake_policy()
    info = {"classification": "technical_failure", "host_errors": ["invalid_json"], "budget_state": {"exhausted": False}}
    dec = decide_same_student_remedy(info=info, student_result={"status": "needs_review", "reason": "format_failure:x"}, policy=pol, remedies_used=0)
    assert dec["allowed"] is True and dec["reason_code"] == "locatable_error_retry"
    dec_dup = decide_same_student_remedy(info=info, student_result={"status": "needs_review", "reason": "format_failure:x"}, policy=pol,
                                         remedies_used=0, attempted_signatures=[dec["signature"]])
    assert dec_dup["allowed"] is False and dec_dup["reason_code"] == "duplicate_input_same_error"
    assert decide_same_student_remedy(info=info, student_result={"status": "needs_review"}, policy=pol, remedies_used=1)["reason_code"] == "remedy_budget_used"
    pol_info = {**info, "budget_state": {"exhausted": True}}
    assert decide_same_student_remedy(info=pol_info, student_result={"status": "needs_review"}, policy=pol, remedies_used=0)["reason_code"] == "budget_insufficient"
    assert decide_same_student_remedy(info=info, student_result={"status": "needs_review", "triggered_native": True}, policy=pol, remedies_used=0)["reason_code"] == "prior_step_remedy_used"
    assert decide_same_student_remedy(info={**info, "classification": "deliverable"}, student_result={}, policy=pol, remedies_used=0)["reason_code"] == "already_deliverable_or_legal_stop"


def test_runtime_remedy_once_then_single_takeover_preserves_pre_escalation_and_respects_permission():
    pol = _fake_policy()
    binding = {"student_deployment_fingerprint": "fp", "contract_sha256": "a" * 64, "tool_version": "m3-tools-v1",
               "router_policy_version": "m4.1-router-v1", "policy_version": "v"}
    attempts = []

    def direct(req, rubric, kind):
        attempts.append(bool(req.get("remedy")))
        if not req.get("remedy"):
            return {"status": "needs_review", "reason": "format_failure:bad", "format_error": "bad", "writes": {}, "model_calls": [{"call_id": "c1"}]}
        return {"status": "completed", "writes": {"o.json": "{}"}, "model_calls": [{"call_id": "c2"}]}

    res = execute_adaptive_case_m441(policy=pol, request={"contract": CONTRACT, "inputs": {}}, expected_binding=binding,
                                     runtimes={"direct_fn": direct, "plan_fn": lambda r, p: {}, "teacher_fn": lambda r: pytest.fail("no teacher needed")},
                                     host_validate_fn=_fake_hv)
    assert attempts == [False, True] and res["route"] == "R" and res["same_student_remedies"] == 1
    assert res["decision_record"]["remedy"]["used"] is True and res["student_contribution_verified"] is True
    assert [c["call_id"] for c in res["model_calls"]] == ["c1", "c2"]
    # always failing -> one remedy + exactly one Teacher takeover, pre-escalation preserved
    calls = []

    def direct_fail(req, rubric, kind):
        calls.append("student")
        return {"status": "needs_review", "reason": "format_failure:bad", "format_error": "bad", "writes": {}, "model_calls": [{"call_id": f"s{len(calls)}"}]}

    def teacher(req):
        calls.append("teacher")
        return {"status": "completed", "writes": {"o.json": "{}"}, "model_calls": [{"call_id": "t1"}]}

    res2 = execute_adaptive_case_m441(policy=pol, request={"contract": CONTRACT, "inputs": {}}, expected_binding=binding,
                                      runtimes={"direct_fn": direct_fail, "plan_fn": lambda r, p: {}, "teacher_fn": teacher},
                                      host_validate_fn=_fake_hv)
    assert calls == ["student", "student", "teacher"] and res2["route"] == "teacher_escalated" and res2["teacher_escalated"] is True
    assert res2["student_contribution_verified"] is False and res2["escalation"]["triggered"] is True
    assert res2["escalation"]["pre_escalation_result"]["status"] == "needs_review"
    # permission block -> pending/failed route and zero Teacher calls
    calls.clear()
    res3 = execute_adaptive_case_m441(policy=pol, request={"contract": CONTRACT, "inputs": {}, "allow_teacher": False}, expected_binding=binding,
                                      runtimes={"direct_fn": direct_fail, "plan_fn": lambda r, p: {}, "teacher_fn": teacher},
                                      host_validate_fn=_fake_hv)
    assert calls == ["student", "student"] and res3["teacher_escalated"] is False
    assert res3["escalation"].get("blocked") == "teacher_sharing_not_permitted"
    # user-required review is a hard constraint even when the output is valid
    pol_user = _fake_policy(user_required_review=True)
    res4 = execute_adaptive_case_m441(policy=pol_user, request={"contract": CONTRACT, "inputs": {}}, expected_binding={"student_deployment_fingerprint": "fp", "contract_sha256": "a" * 64, "tool_version": "m3-tools-v1", "router_policy_version": "m4.1-router-v1", "policy_version": "v"},
                                      runtimes={"direct_fn": lambda r, rub, k: {"status": "completed", "writes": {"o.json": "{}"}, "model_calls": []},
                                                "plan_fn": lambda r, p: {}, "teacher_fn": lambda r: {"status": "completed", "writes": {"o.json": "{}"}, "model_calls": [{"call_id": "tu"}]}},
                                      host_validate_fn=_fake_hv)
    assert res4["signals"] == ["user_review_required"] and res4["teacher_escalated"] is True and res4["student_contribution_verified"] is False


def test_verify_binding_and_protocol():
    pol = _fake_policy()
    assert verify_m441_policy_binding(pol, {"student_deployment_fingerprint": "fp"}) == []
    assert "policy_hash_mismatch" in verify_m441_policy_binding({**pol, "method": "T"}, {})
