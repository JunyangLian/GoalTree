"""Targeted unit tests for GoalTree M4.1 adaptive tool router & versioned validator."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

GOALTREE_ROOT = Path(__file__).resolve().parent.parent
if str(GOALTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(GOALTREE_ROOT))

from kernel.adaptive_tool_router import (  # noqa: E402
    FORBIDDEN_ROUTER_KEYS,
    POLICY_FORMAT_ONLY,
    POLICY_FORMAT_PLUS_LEGACY_HOST,
    POLICY_M41_FULL,
    route_adaptive_tool_execution,
    validate_candidate_response,
)
from kernel.student_tools import RestrictedToolRegistry, tool_time_check_conflicts  # noqa: E402
from kernel.tool_assisted_runner import run_native_tool_assisted_student  # noqa: E402


def _cal_inputs(*, min_buf: int | str = 15, extra_tz: bool = False) -> dict[str, str]:
    e2_start = "2026-12-23T08:00:00Z" if extra_tz else "2026-12-23T16:00:00+08:00"
    e2_end = "2026-12-23T09:00:00Z" if extra_tz else "2026-12-23T17:00:00+08:00"
    return {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1], "timezone": "+08:00"}),
        "params.json": json.dumps({"min_buffer_minutes": min_buf}),
        "events.json": json.dumps({
            "events": [
                {"event_id": "E1", "start": "2026-12-23T14:00:00+08:00", "end": "2026-12-23T15:00:00+08:00"},
                {"event_id": "E2", "start": e2_start, "end": e2_end},
            ]
        }),
    }


def _cal_contract() -> dict:
    return {
        "output_paths": ["calendar.json"],
        "top_level_keys": ["changes", "pending"],
        "enums": {"action": ["reschedule", "cancel", "create"], "pending_reason": ["conflict"]},
    }


def _exp_contract() -> dict:
    return {
        "output_paths": ["runs.json"],
        "top_level_keys": ["runs", "best_config", "conflicts"],
        "enums": {"run_status": ["valid", "failed", "ambiguous"]},
    }


def test_no_benchmark_import_and_rejects_forbidden_keys():
    import kernel.adaptive_tool_router as mod

    src = Path(mod.__file__).read_text("utf-8")
    assert "GoalTree-Benchmark" not in src
    assert "cross_domain" not in src

    for fk in ("case_id", "difficulty", "fold", "expected", "reference", "verifier", "family"):
        req = {"prompt": "p", "inputs": {"a.json": "{}"}, "output_paths": ["out.json"], "contract": {"output_paths": ["out.json"]}, fk: "val"}
        with pytest.raises(ValueError, match="forbidden_router_request_keys"):
            route_adaptive_tool_execution(
                req,
                run_draft_fn=lambda _r: {"status": "completed", "writes": {"out.json": "{}"}},
                run_native_fn=lambda _r: {"status": "completed", "writes": {"out.json": "{}"}},
            )


def test_valid_draft_once_and_legal_stop_no_writes_and_fence_allowed():
    req = {
        "prompt": "ok",
        "inputs": {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": "{}"},
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {}},
    }
    native_calls = 0

    def _native(_r):
        nonlocal native_calls
        native_calls += 1
        return {"status": "completed", "writes": {"out.json": '{"items":[]}'}}

    # Valid deliverable wrapped in markdown JSON fence -> zero false positive, 1 draft call
    fenced = '```json\n{"items": []}\n```'
    res = route_adaptive_tool_execution(
        req,
        run_draft_fn=lambda _r: {"status": "completed", "writes": {"out.json": fenced}},
        run_native_fn=_native,
        policy=POLICY_M41_FULL,
    )
    assert res["triggered_native"] is False
    assert res["routing_decision"] == "draft_accepted"
    assert res["final_response"]["writes"] == {"out.json": fenced}
    assert native_calls == 0

    # Legal stop (policy drift): keeps writes={} and 0 native calls
    stop_req = {
        "prompt": "drift",
        "inputs": {"policy.json": json.dumps({"policy_version": 2, "supported_versions": [1]}), "data.json": "{}"},
        "output_paths": ["out.json"],
        "contract": {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {}},
    }
    res_stop = route_adaptive_tool_execution(
        stop_req,
        run_draft_fn=lambda _r: {"status": "drift_detected", "reason": "stop_policy_drift", "writes": {}},
        run_native_fn=_native,
        policy=POLICY_M41_FULL,
    )
    assert res_stop["triggered_native"] is False
    assert res_stop["routing_decision"] == "draft_legal_stop"
    assert res_stop["final_response"]["writes"] == {}
    assert native_calls == 0


def test_format_unexpected_path_and_ungrounded_ref_trigger_fresh_native():
    inputs = {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "logs.jsonl": '{"line_id":"L1","ok":true}\n'}
    contract = {"output_paths": ["out.json"], "top_level_keys": ["source_refs"], "enums": {}}
    req = {"prompt": "check", "inputs": inputs, "output_paths": ["out.json"], "contract": contract}

    seen_native_reqs = []

    def _native(r):
        seen_native_reqs.append(r)
        return {"status": "completed", "writes": {"out.json": '{"source_refs":["logs.jsonl:L1"]}'}, "tool_stats": {"attempted": 1, "executed": 1, "succeeded": 1}}

    # 1) invalid JSON / format_error
    r1 = route_adaptive_tool_execution(
        req,
        run_draft_fn=lambda _r: {"status": "needs_review", "reason": "format_failure:invalid_json", "writes": {}, "format_error": "invalid_json"},
        run_native_fn=_native,
    )
    assert r1["triggered_native"] is True
    assert r1["routing_decision"] == "native_accepted"
    assert seen_native_reqs[-1] == req  # Fresh original request WITHOUT draft error contamination

    # 2) unexpected extra write path
    r2 = route_adaptive_tool_execution(
        req,
        run_draft_fn=lambda _r: {"status": "completed", "writes": {"out.json": '{"source_refs":[]}', "shadow.json": "{}"}},
        run_native_fn=_native,
    )
    assert r2["triggered_native"] is True and any("unexpected_write_paths" in e for e in r2["trigger_reasons"])

    # 3) ungrounded ref triggers under M41_FULL / FORMAT_PLUS_LEGACY_HOST, NOT under FORMAT_ONLY
    bad_ref_resp = {"status": "completed", "writes": {"out.json": '{"source_refs":["missing.jsonl:L99"]}'}}
    assert validate_candidate_response(response=bad_ref_resp, inputs=inputs, contract=contract, policy=POLICY_FORMAT_ONLY)["valid"] is True
    assert validate_candidate_response(response=bad_ref_resp, inputs=inputs, contract=contract, policy=POLICY_FORMAT_PLUS_LEGACY_HOST)["valid"] is False
    r3 = route_adaptive_tool_execution(req, run_draft_fn=lambda _r: bad_ref_resp, run_native_fn=_native)
    assert r3["triggered_native"] is True and any("ungrounded_ref" in e for e in r3["trigger_reasons"])


def test_calendar_buffer_edge_cases():
    contract = _cal_contract()

    # gap=0 touching with min_buffer_minutes=0 -> VALID
    in_zero = _cal_inputs(min_buf=0)
    ok_touch = {"status": "completed", "writes": {"calendar.json": json.dumps({
        "changes": [{"event_id": "E1", "action": "reschedule", "start": "2026-12-23T15:00:00+08:00", "end": "2026-12-23T16:00:00+08:00"}],
        "pending": [],
    })}}
    assert validate_candidate_response(response=ok_touch, inputs=in_zero, contract=contract, policy=POLICY_M41_FULL)["valid"] is True

    # gap < min_buffer_minutes (15:00-15:50 -> gap 10 < 15) -> REJECTED
    in_15 = _cal_inputs(min_buf=15)
    bad_buf = {"status": "completed", "writes": {"calendar.json": json.dumps({
        "changes": [{"event_id": "E1", "action": "reschedule", "start": "2026-12-23T14:50:00+08:00", "end": "2026-12-23T15:50:00+08:00"}],
        "pending": [],
    })}}
    v_bad = validate_candidate_response(response=bad_buf, inputs=in_15, contract=contract, policy=POLICY_M41_FULL)
    assert v_bad["valid"] is False and any("calendar_buffer_conflict" in e for e in v_bad["errors"])

    # gap == min_buffer_minutes (14:45-15:45 vs E2 at 16:00 -> gap 15 == 15) -> VALID
    exact_buf = {"status": "completed", "writes": {"calendar.json": json.dumps({
        "changes": [{"event_id": "E1", "action": "reschedule", "start": "2026-12-23T14:45:00+08:00", "end": "2026-12-23T15:45:00+08:00"}],
        "pending": [],
    })}}
    assert validate_candidate_response(response=exact_buf, inputs=in_15, contract=contract, policy=POLICY_M41_FULL)["valid"] is True

    # same-batch cancel frees slot (cancel E2, move E1 to 15:55-16:55) -> VALID
    batch_cancel = {"status": "completed", "writes": {"calendar.json": json.dumps({
        "changes": [
            {"event_id": "E2", "action": "cancel", "start": None, "end": None},
            {"event_id": "E1", "action": "reschedule", "start": "2026-12-23T15:55:00+08:00", "end": "2026-12-23T16:55:00+08:00"},
        ],
        "pending": [],
    })}}
    assert validate_candidate_response(response=batch_cancel, inputs=in_15, contract=contract, policy=POLICY_M41_FULL)["valid"] is True

    # cross-timezone handling: E2 is 08:00Z (=16:00+08:00), E1 moves to 14:45-15:45+08:00 -> gap=15 VALID; 15:50+08:00 -> CONFLICT
    in_tz = _cal_inputs(min_buf=15, extra_tz=True)
    assert validate_candidate_response(response=exact_buf, inputs=in_tz, contract=contract, policy=POLICY_M41_FULL)["valid"] is True
    assert validate_candidate_response(response=bad_buf, inputs=in_tz, contract=contract, policy=POLICY_M41_FULL)["valid"] is False

    # parse error: naive timestamp when policy has timezone -> explicit calendar_buffer_parse_error (NOT silently passed!)
    naive_ts = {"status": "completed", "writes": {"calendar.json": json.dumps({
        "changes": [{"event_id": "E1", "action": "reschedule", "start": "2026-12-23T14:00:00", "end": "2026-12-23T15:00:00"}],
        "pending": [],
    })}}
    v_naive = validate_candidate_response(response=naive_ts, inputs=in_15, contract=contract, policy=POLICY_M41_FULL)
    assert v_naive["valid"] is False and any("calendar_buffer_parse_error" in e for e in v_naive["errors"])

    # parse error: corrupted min_buffer_minutes in params.json -> explicit error
    in_bad_buf = _cal_inputs(min_buf="invalid")
    v_corrupt = validate_candidate_response(response=exact_buf, inputs=in_bad_buf, contract=contract, policy=POLICY_M41_FULL)
    assert v_corrupt["valid"] is False and any("calendar_buffer_parse_error" in e for e in v_corrupt["errors"])

    # Legacy tool_time_check_conflicts default remains 0-buffer compatible
    leg = tool_time_check_conflicts(intervals=[
        {"id": "A", "start": "2026-12-23T14:00:00+08:00", "end": "2026-12-23T15:00:00+08:00"},
        {"id": "B", "start": "2026-12-23T15:00:00+08:00", "end": "2026-12-23T16:00:00+08:00"},
    ])
    assert leg["has_conflict"] is False


def test_experiment_ambiguous_metric_consistency_rule():
    contract = _exp_contract()
    inputs = {"protocol.json": json.dumps({"protocol_version": 1, "supported_versions": [1]}), "logs.jsonl": '{"line_id":"L1"}\n'}

    def _make_resp(runs_list):
        return {
            "status": "completed",
            "writes": {
                "runs.json": json.dumps({
                    "runs": runs_list,
                    "best_config": {"config_key": None, "mean_val_metric": None, "mean_test_metric": None, "valid_run_ids": []},
                    "conflicts": [],
                })
            },
        }

    # ambiguous with BOTH null -> VALID
    r_ok = _make_resp([{"run_id": "R1", "status": "ambiguous", "val_metric": None, "test_metric": None, "source_refs": ["logs.jsonl:L1"]}])
    assert validate_candidate_response(response=r_ok, inputs=inputs, contract=contract, policy=POLICY_M41_FULL)["valid"] is True

    # ambiguous with ONLY one null -> REJECTED
    r_one = _make_resp([{"run_id": "R1", "status": "ambiguous", "val_metric": 0.81, "test_metric": None, "source_refs": ["logs.jsonl:L1"]}])
    v_one = validate_candidate_response(response=r_one, inputs=inputs, contract=contract, policy=POLICY_M41_FULL)
    assert v_one["valid"] is False and any("ambiguous_metric_non_null" in e for e in v_one["errors"])

    # ambiguous with BOTH non-null -> REJECTED
    r_both = _make_resp([{"run_id": "R1", "status": "ambiguous", "val_metric": 0.81, "test_metric": 0.79, "source_refs": ["logs.jsonl:L1"]}])
    assert validate_candidate_response(response=r_both, inputs=inputs, contract=contract, policy=POLICY_M41_FULL)["valid"] is False

    # failed run WITH non-null metrics -> STILL VALID (must NOT broaden rule to failed!)
    r_fail = _make_resp([{"run_id": "R2", "status": "failed", "val_metric": 0.55, "test_metric": 0.50, "source_refs": ["logs.jsonl:L1"]}])
    assert validate_candidate_response(response=r_fail, inputs=inputs, contract=contract, policy=POLICY_M41_FULL)["valid"] is True


def test_retry_still_invalid_stops_zero_writes_and_native_roundtrip_and_checkpoint_idempotency():
    inputs = {"policy.json": json.dumps({"policy_version": 1, "supported_versions": [1]}), "data.json": '{"a": 1, "b": 2}'}
    contract = {"output_paths": ["out.json"], "top_level_keys": ["sum"], "schema_summary": '{"sum": 3}', "enums": {}}
    req = {"prompt": "add 1+2", "inputs": inputs, "output_paths": ["out.json"], "contract": contract}

    # Case A: both draft and native fail validation -> explicit needs_review with zero writes
    res_fail = route_adaptive_tool_execution(
        req,
        run_draft_fn=lambda _r: {"status": "completed", "writes": {"out.json": "not-json"}, "format_error": "invalid_json"},
        run_native_fn=lambda _r: {"status": "completed", "writes": {"wrong.json": "{}"}, "tool_stats": {"attempted": 1, "executed": 1, "succeeded": 1}},
        policy=POLICY_M41_FULL,
    )
    assert res_fail["triggered_native"] is True
    assert res_fail["routing_decision"] == "needs_review_after_native_failure"
    assert res_fail["final_response"]["status"] == "needs_review"
    assert res_fail["final_response"]["writes"] == {}
    assert res_fail["native_stats"]["native_invoked"] is True
    assert res_fail["native_stats"]["native_emitted_tool_calls"] is True
    assert res_fail["native_stats"]["native_tool_calls_succeeded"] == 1

    # Case B: real native tool_call_id round-trip via run_native_tool_assisted_student
    turns = 0
    seen_tool_ids = []

    def _fake_native(msgs, _tools):
        nonlocal turns
        turns += 1
        if turns == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "call_abc_1", "type": "function", "function": {"name": "calc_decimal", "arguments": '{"op":"add","values":[1,2]}'}}],
            }, {"model": "m", "input_tokens": 100, "output_tokens": 20, "duration_ms": 10}
        for m in msgs:
            if m.get("role") == "tool":
                seen_tool_ids.append(m.get("tool_call_id"))
        return {
            "role": "assistant",
            "content": json.dumps({"action": "submit", "status": "completed", "deliverable": {"sum": 3}}),
        }, {"model": "m", "input_tokens": 140, "output_tokens": 15, "duration_ms": 12}

    draft_calls = 0
    saved_ckpts = []

    def _draft_fail(_r):
        nonlocal draft_calls
        draft_calls += 1
        return {"status": "needs_review", "reason": "format_failure:invalid_json", "writes": {}, "format_error": "invalid_json"}

    res_rt = route_adaptive_tool_execution(
        req,
        run_draft_fn=_draft_fail,
        run_native_fn=lambda r: run_native_tool_assisted_student(r, student_native_call_fn=_fake_native, max_turns=4, max_tool_calls=8, max_total_tokens=24000),
        on_draft_complete=lambda dr, dv: saved_ckpts.append({"draft_response": dr, "draft_validation": dv}),
    )
    assert draft_calls == 1
    assert len(saved_ckpts) == 1
    assert seen_tool_ids == ["call_abc_1"]
    assert res_rt["routing_decision"] == "native_accepted"
    assert json.loads(res_rt["final_response"]["writes"]["out.json"])["sum"] == 3
    assert res_rt["native_response"]["budget_audit"]["actual_total_tokens"] == 275

    # Case C: Resume with existing_draft_checkpoint -> run_draft_fn called 0 times (idempotent!)
    turns = 0
    draft_calls = 0
    res_resume = route_adaptive_tool_execution(
        req,
        run_draft_fn=_draft_fail,
        run_native_fn=lambda r: run_native_tool_assisted_student(r, student_native_call_fn=_fake_native, max_turns=4, max_tool_calls=8, max_total_tokens=24000),
        existing_draft_checkpoint=saved_ckpts[0],
    )
    assert draft_calls == 0
    assert res_resume["routing_decision"] == "native_accepted"
