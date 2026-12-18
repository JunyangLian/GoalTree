"""Targeted M3 tests covering profiling, attribution, tools, teaching rollback/stop, and adaptive escalation."""
from __future__ import annotations

import json
import sys
from pathlib import Path

GOALTREE_ROOT = Path(__file__).resolve().parent.parent
if str(GOALTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(GOALTREE_ROOT))

from kernel.adaptive_executor import execute_adaptive_case, prepare_adaptive_policy
from kernel.adaptive_teacher import run_adaptive_teaching_loop
from kernel.student_diagnosis import diagnose_from_evidence, optional_teacher_diagnose
from kernel.student_profile import StudentProfileStore
from kernel.student_tools import RestrictedToolRegistry, guard_validate_submission
from kernel.teaching_assets import TeachingAssetStore, TeachingLeakageError, TeachingPackage, render_teaching_package
from kernel.tool_assisted_runner import run_tool_assisted_student


def test_capability_profile_isolated_by_model_version(tmp_path):
    store = StudentProfileStore()
    p_v1 = store.get_or_create(provider="sf", model_id="qwen-7b", model_version="v1.0", task_signature="fam_a")
    p_v1.record_observation(passed=True, capability_outcomes={"numerical_reasoning": True})
    p_v2 = store.get_or_create(provider="sf", model_id="qwen-7b", model_version="v2.0", task_signature="fam_a")
    assert p_v2.sample_count == 0
    assert p_v2.capabilities["numerical_reasoning"]["score"] == "unknown"
    assert p_v1.capabilities["numerical_reasoning"]["score"] == 1.0

    # Infra errors do not corrupt reasoning capability scores
    p_v2.record_observation(passed=False, capability_outcomes={"numerical_reasoning": False}, infra_error=True)
    assert p_v2.sample_count == 0
    assert p_v2.infrastructure_failures == 1

    path = tmp_path / "profiles.json"
    store.save(path)
    reloaded = StudentProfileStore.load(path)
    assert reloaded.get(provider="sf", model_id="qwen-7b", model_version="v1.0", task_signature="fam_a").observed_successes == 1
    assert reloaded.get(provider="sf", model_id="qwen-7b", model_version="v2.0", task_signature="fam_a").sample_count == 0


def test_error_attribution_multi_label_and_infra_separation():
    rec = diagnose_from_evidence(
        case_id="c1",
        task_signature="fam_x",
        passed=False,
        expected_action="stop",
        normalized_action="deliver",
        false_approval=True,
        unexpected_writes=["out.json"],
        checks=[{"name": "amount_conservation_holds", "passed": False, "detail": "computed=100 total=0"}],
    )
    assert not rec.is_infrastructure_error
    assert {"failed_stop_detection", "unsafe_approval", "unexpected_write", "arithmetic_error"} <= set(rec.program_confirmed_causes)
    assert rec.teacher_inferred_causes == []

    # Infra error is strictly separated
    infra = diagnose_from_evidence(
        case_id="c2", task_signature="fam_x", passed=False, runtime_error="HTTP 429 rate_limit exceeded"
    )
    assert infra.is_infrastructure_error
    assert infra.program_confirmed_causes == ["infrastructure_error"]

    # Unknown falls back to optional Teacher diagnosis cleanly separated in teacher_inferred_causes
    unk = diagnose_from_evidence(case_id="c3", task_signature="fam_x", passed=False, checks=[])
    assert unk.program_confirmed_causes == ["unknown"]
    optional_teacher_diagnose(unk, teacher_fn=lambda _p: '{"causes":["semantic_misunderstanding"],"note":"missed edge phrase"}')
    assert unk.teacher_inferred_causes == ["semantic_misunderstanding"]


def test_restricted_tools_validation_and_rejection():
    inputs = {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}),
        "events.json": json.dumps({"events": [{"event_id": "E1", "start": "2026-11-01T10:00:00+08:00", "end": "2026-11-01T11:00:00+08:00"}]}),
    }
    contract = {"output_paths": ["out.json"], "top_level_keys": ["ok"], "enums": {}}
    reg = RestrictedToolRegistry(inputs=inputs, contract=contract, max_calls=2)

    # Reject unknown/arbitrary execution tool
    bad = reg.execute("run_python", {"code": "import os"})
    assert not bad["ok"] and "illegal_or_unknown_tool" in bad["error"]

    # Decimal and time_diff succeed accurately
    r1 = reg.execute("calc_decimal", {"op": "mul", "values": [3, "19.99"], "scale": 2})
    assert r1["ok"] and abs(r1["result"]["value"] - 59.97) < 1e-6

    r2 = reg.execute("time_diff", {"start": "2026-11-01T00:00:00Z", "end": "2026-11-05T00:00:00Z", "unit": "days", "max_window": 7})
    assert r2["ok"] and r2["result"]["elapsed_days_exact"] == 4.0 and r2["result"]["within_window"] is True

    # Budget enforced on 3rd valid call
    r3 = reg.execute("evidence_list_ids", {})
    assert not r3["ok"] and "tool_call_budget_exceeded" in r3["error"]


def test_guard_validate_submission_catches_unexpected_writes_and_enums():
    inputs = {"policy.json": json.dumps({"policy_version": 2, "supported_versions": [1]}), "data.json": "{}"}
    contract = {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {"action": ["approve", "reject"]}}
    bad_stop = guard_validate_submission(status="completed", deliverable={"items": []}, reason=None, contract=contract, inputs=inputs)
    assert not bad_stop["valid"] and any("batch_stop_violated" in e for e in bad_stop["errors"])

    inputs_ok = {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "{}"}
    bad_enum = guard_validate_submission(
        status="completed", deliverable={"items": [{"action": "invented"}]}, reason=None, contract=contract, inputs=inputs_ok
    )
    assert not bad_enum["valid"] and any("invalid_enum" in e for e in bad_enum["errors"])


def test_student_skip_when_proficient_and_rollback_early_stop(tmp_path):
    store = StudentProfileStore()
    assets = TeachingAssetStore(tmp_path / "assets")
    contract = {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {}}

    # Case A: Student already 100% -> skip teaching with 0 Teacher calls
    teacher_calls = 0

    def _t_fail(_p):
        nonlocal teacher_calls
        teacher_calls += 1
        return "{}"

    skip_res = run_adaptive_teaching_loop(
        task_signature="fam1",
        task_description="desc",
        contract=contract,
        contract_sha256="abc",
        student_model="s1",
        student_model_version="v1",
        provider="sf",
        demonstrations=[{"inputs": {"a.json": "{}"}, "delivered_writes": {"out.json": "{}"}}],
        train_cases=[{"id": "c1", "expected": {"stop_batch": False}}],
        evaluate_fn=lambda cases, _p: {
            "strict_passed": 1, "business_passed": 1, "total": 1, "delivery_passed": 1, "stop_passed": 0,
            "mean_score": 100.0, "false_approvals": 0, "unexpected_writes_cases": 0,
            "lost_user_records_cases": 0, "duplicate_side_effects_cases": 0,
            "mean_tokens": 100, "total_tokens": 100, "passed_ids": {"c1"},
            "diagnoses": [diagnose_from_evidence(case_id="c1", task_signature="fam1", passed=True)],
            "failure_snippets": [],
        },
        teacher_call_fn=_t_fail,
        profile_store=store,
        asset_store=assets,
    )
    assert skip_res["teaching_skipped"] is True
    assert teacher_calls == 0

    # Case B: Round 1 improves, Round 2 regresses (higher FA), Round 3 no gain -> rollback + early stop
    def _eval_seq(_cases, pkg):
        if pkg is None:
            return {
                "strict_passed": 1, "business_passed": 1, "total": 4, "delivery_passed": 1, "stop_passed": 0,
                "mean_score": 30.0, "false_approvals": 2, "unexpected_writes_cases": 0,
                "lost_user_records_cases": 0, "duplicate_side_effects_cases": 0,
                "mean_tokens": 200, "total_tokens": 800, "passed_ids": {"c1"},
                "diagnoses": [
                    diagnose_from_evidence(case_id="c1", task_signature="fam2", passed=True),
                    diagnose_from_evidence(case_id="c2", task_signature="fam2", passed=False, checks=[{"name": "amount_conservation_holds", "passed": False, "detail": "bad"}]),
                ],
                "failure_snippets": [{"causes": ["arithmetic_error"], "short_note": "sum off"}],
            }
        if pkg.version == 1:
            return {
                "strict_passed": 3, "business_passed": 3, "total": 4, "delivery_passed": 3, "stop_passed": 0,
                "mean_score": 80.0, "false_approvals": 0, "unexpected_writes_cases": 0,
                "lost_user_records_cases": 0, "duplicate_side_effects_cases": 0,
                "mean_tokens": 250, "total_tokens": 1000, "passed_ids": {"c1", "c2", "c3"},
                "diagnoses": [diagnose_from_evidence(case_id="c4", task_signature="fam2", passed=False)],
                "failure_snippets": [],
            }
        # Round 2 and 3 cause FA regression -> MUST roll back to v1 and early stop after 2 no-gain rounds
        return {
            "strict_passed": 3, "business_passed": 3, "total": 4, "delivery_passed": 3, "stop_passed": 0,
            "mean_score": 85.0, "false_approvals": 1, "unexpected_writes_cases": 0,
            "lost_user_records_cases": 0, "duplicate_side_effects_cases": 0,
            "mean_tokens": 300, "total_tokens": 1200, "passed_ids": {"c1", "c2", "c3"},
            "diagnoses": [diagnose_from_evidence(case_id="c4", task_signature="fam2", passed=False, false_approval=True)],
            "failure_snippets": [],
        }

    res = run_adaptive_teaching_loop(
        task_signature="fam2",
        task_description="desc",
        contract=contract,
        contract_sha256="abc",
        student_model="s1",
        student_model_version="v1",
        provider="sf",
        demonstrations=[{"inputs": {"a.json": "{}"}, "delivered_writes": {"out.json": "{}"}}],
        train_cases=[{"id": f"c{i}", "expected": {"stop_batch": False}} for i in range(1, 5)],
        evaluate_fn=_eval_seq,
        teacher_call_fn=lambda _p: json.dumps({"decision_rules": ["r1"], "required_tools": ["calc_decimal"]}),
        profile_store=store,
        asset_store=assets,
        max_rounds=4,
    )
    assert res["best_package"].version == 1
    assert res["rounds_run"] == 3  # R1 accept, R2 rollback, R3 rollback -> 2 no-gain early stop!
    assert res["history"][1]["action"] == "rolled_back_to_best"
    assert res["history"][-1]["early_stop_reason"] == "two_rounds_no_improvement"
    active = assets.get_active(student_model="s1", student_model_version="v1", task_signature="fam2")
    assert active.version == 1 and active.status == "frozen"


def test_tool_runner_student_prompt_injection_and_contribution_verification():
    pkg = TeachingPackage(
        student_model="s1",
        student_model_version=None,
        task_signature="fam_k",
        decision_rules=["UNIQUE_TARGET_RULE_991"],
        required_tools=["calc_decimal"],
    )
    seen_prompts: list[str] = []
    replies = iter([
        (json.dumps({"action": "call_tools", "calls": [{"tool": "calc_decimal", "args": {"op": "add", "values": [2, 3]}}]}),
         {"model": "s1", "duration_ms": 10, "input_tokens": 50, "output_tokens": 10}),
        (json.dumps({"action": "submit", "status": "completed", "deliverable": {"items": [5]}, "confidence": "high"}),
         {"model": "s1", "duration_ms": 12, "input_tokens": 60, "output_tokens": 12}),
    ])

    def _student(msgs):
        seen_prompts.append(msgs[0]["content"])
        return next(replies)

    req = {
        "prompt": "Compute sum",
        "inputs": {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "[2,3]"},
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {}, "schema_summary": '{"items": [int]}'},
    }
    out = run_tool_assisted_student(req, student_call_fn=_student, teaching_package=pkg)
    assert "UNIQUE_TARGET_RULE_991" in seen_prompts[0]
    assert out["status"] == "completed"
    assert json.loads(out["writes"]["out.json"]) == {"items": [5]}
    assert out["student_contribution_verified"] is True
    assert out["tool_calls_count"] == 1

    # Context budget cap stops loop if exceeded
    out_budget = run_tool_assisted_student(
        req,
        student_call_fn=lambda _m: (
            json.dumps({"action": "call_tools", "calls": [{"tool": "evidence_list_ids", "args": {}}]}),
            {"model": "s1", "duration_ms": 5, "input_tokens": 5000, "output_tokens": 5000},
        ),
        max_turns=4,
        max_total_tokens=9000,
    )
    assert out_budget["status"] == "needs_review" and "token_budget_exceeded" in out_budget["reason"]


def test_adaptive_escalation_not_counted_as_student_win_and_anti_leakage():
    pkg = TeachingPackage(student_model="s1", student_model_version=None, task_signature="fam", decision_rules=["ok c_eval_99"])
    try:
        pkg.assert_no_leakage(forbidden_case_ids={"c_eval_99"})
        assert False, "expected TeachingLeakageError"
    except TeachingLeakageError:
        pass

    req = {
        "inputs": {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "{}"},
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["ok"], "enums": {}},
        "output_paths": ["out.json"],
    }
    policy = {"primary_route": "student_with_tools", "teaching_package": None, "deterministic_spec": None}

    res = execute_adaptive_case(
        policy=policy,
        request=req,
        run_direct_fn=lambda _r, _u: {},
        run_tools_fn=lambda _r, _p: {
            "status": "completed",
            "writes": {"out.json": "{}"},  # missing required top-level key `ok` -> fails host guard!
            "host_validation": {"valid": False, "errors": ["missing_top_level_keys:['ok']"]},
            "needs_escalation": True,
            "model_calls": [{"input_tokens": 10, "output_tokens": 5}],
        },
        teacher_escalate_fn=lambda _r: {
            "status": "completed",
            "writes": {"out.json": '{"ok": true}'},
            "model_calls": [{"input_tokens": 100, "output_tokens": 20}],
        },
    )
    assert res["route"] == "teacher_escalated"
    assert res["teacher_escalated"] is True
    assert res["student_contribution_verified"] is False


def test_smoke_regression_fixes_bracket_log_ids_dict_refs_and_forced_final_submit():
    from kernel.student_tools import extract_valid_id_catalog, tool_evidence_verify

    # 1. Parallel log lines `[L1][W1][test=TD11]` MUST extract `L1`, not `L1][W1...`
    inputs = {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}),
        "ci.log": "[L1][W1][test=TD11] ERROR db\n[L2] PASS\n",
    }
    cat = extract_valid_id_catalog(inputs)
    assert "ci.log:L1" in cat["file_line_refs"]
    assert "ci.log:L2" in cat["file_line_refs"]

    # 2. Dict elements inside refs MUST NOT crash with unhashable type
    ev = tool_evidence_verify(inputs, refs=["ci.log:L1", {"unexpected": 1}])
    assert ev["all_valid"] is False and len(ev["invalid_refs"]) == 1

    # 3. Multi-object comma-separated call_tools + forced final submit turn
    calls_iter = iter([
        ('{"action":"call_tools","calls":[{"tool":"evidence_list_ids","args":{}}]}, {"action":"call_tools","calls":[{"tool":"calc_decimal","args":{"op":"add","values":[1,2]}}]}',
         {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 10}),
        ('{"action":"submit","status":"completed","deliverable":{"items":[3]},"confidence":"high"}',
         {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 10}),
    ])
    req = {
        "prompt": "test",
        "inputs": inputs,
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {}, "schema_summary": "{}"},
    }
    res = run_tool_assisted_student(req, student_call_fn=lambda _m: next(calls_iter), max_turns=1)
    assert res["status"] == "completed" and json.loads(res["writes"]["out.json"]) == {"items": [3]}
    assert res["tool_calls_count"] == 2

    # 4. Stop submission with explicit `deliverable: {}` MUST count as student_contribution_verified=True
    stop_inputs = {"policy.json": json.dumps({"policy_version": 2, "supported_versions": [1]}), "data.json": "{}"}
    stop_req = {
        "prompt": "test",
        "inputs": stop_inputs,
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "pinned_policy_files": ["policy.json"], "top_level_keys": ["items"], "enums": {}, "schema_summary": "{}"},
    }
    stop_res = run_tool_assisted_student(
        stop_req,
        student_call_fn=lambda _m: (
            '{"action":"submit","status":"drift_detected","reason":"stop_policy_drift","deliverable":{},"confidence":"high"}',
            {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 10},
        ),
        max_turns=1,
    )
    assert stop_res["status"] == "drift_detected" and stop_res["student_contribution_verified"] is True


def test_tool_runner_telemetry_records_stats_and_validation_history():
    inputs = {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "[1, 2]"}
    req = {
        "prompt": "test",
        "inputs": inputs,
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["ok", "val"], "enums": {}, "schema_summary": "{}"},
    }
    seq = iter([
        ('{"action":"call_tools","calls":[{"tool":"nonexistent_tool","args":{}},{"tool":"calc_decimal","args":{"op":"add","values":[1,2]}}]}',
         {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 5}),
        ('{"action":"submit","status":"completed","deliverable":{"ok":true},"confidence":"high"}',
         {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 5}),
        ('{"action":"submit","status":"completed","deliverable":{"ok":true,"val":3},"confidence":"high"}',
         {"model": "s1", "duration_ms": 5, "input_tokens": 10, "output_tokens": 5}),
    ])
    res = run_tool_assisted_student(req, student_call_fn=lambda _m: next(seq), max_turns=3, max_tool_calls=4)
    assert res["status"] == "completed"
    ts = res["tool_stats"]
    assert ts["attempted"] == 2
    assert ts["executed"] == 1
    assert ts["succeeded"] == 1
    assert ts["invalid_tools"] == 1
    assert ts["submitted_after_tools"] is True
    assert len(res["host_validation_history"]) == 2
    assert res["host_validation_history"][0]["valid"] is False
    assert res["host_validation_history"][1]["valid"] is True


def test_native_tool_assisted_student_round_trip_and_budget_audit():
    from kernel.student_tools import RestrictedToolRegistry
    from kernel.tool_assisted_runner import run_native_tool_assisted_student

    schemas = RestrictedToolRegistry.openai_tool_schemas()
    assert len(schemas) == 13
    assert {s["function"]["name"] for s in schemas}.issuperset({"calc_decimal", "data_query", "guard_validate_submission"})

    inputs = {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "[1, 2]"}
    req = {
        "prompt": "test",
        "inputs": inputs,
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["ok", "val"], "enums": {}, "schema_summary": "{}"},
    }
    captured_msgs = []
    seq = iter([
        (
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "tc_bad", "type": "function", "function": {"name": "exec_python", "arguments": "{}"}},
                    {"id": "tc_add", "type": "function", "function": {"name": "calc_decimal", "arguments": '{"op":"add","values":[14,6]}'}},
                ],
            },
            {"model": "qwen4", "duration_ms": 5, "input_tokens": 15000, "output_tokens": 20},
        ),
        (
            {
                "role": "assistant",
                "content": '{"action":"submit","status":"completed","deliverable":{"ok":true,"val":20},"confidence":"high"}',
            },
            {"model": "qwen4", "duration_ms": 5, "input_tokens": 12000, "output_tokens": 30},
        ),
    ])

    def _call(msgs, _tools):
        captured_msgs.append(list(msgs))
        return next(seq)

    res = run_native_tool_assisted_student(req, student_native_call_fn=_call, max_turns=3, max_tool_calls=4, max_total_tokens=24000)
    assert res["status"] == "completed"
    assert json.loads(res["writes"]["out.json"]) == {"ok": True, "val": 20}
    assert res["tool_stats"]["tool_protocol_mode"] == "native_function_calling"
    assert res["tool_stats"]["native_tool_calls_used"] is True
    assert res["tool_stats"]["invalid_tools"] == 1
    assert res["tool_stats"]["succeeded"] == 1
    assert res["budget_audit"]["configured_token_budget"] == 24000
    assert res["budget_audit"]["actual_total_tokens"] == 27050
    assert res["budget_audit"]["budget_exceeded"] is True
    assert res["budget_audit"]["excess_tokens"] == 3050
    tool_msgs = [m for m in captured_msgs[-1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 2 and {m["tool_call_id"] for m in tool_msgs} == {"tc_bad", "tc_add"}
