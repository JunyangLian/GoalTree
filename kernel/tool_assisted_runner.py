"""M3.2 Task decomposition & restricted tool-assisted Student execution loop."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime
from typing import Any, Callable

from .student_tools import (
    TOOL_SUITE_VERSION,
    RestrictedToolRegistry,
    extract_valid_id_catalog,
    guard_validate_submission,
    tool_data_inspect_inputs,
    tool_guard_check_stop_conditions,
    tool_time_check_conflicts,
    tool_time_diff,
)
from .teaching_assets import TeachingPackage, render_teaching_package

JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _parse_json_object(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, "empty_payload"
    text = raw_text.strip()
    if text.endswith("\\n"):
        # Clean stray literal '\n' appended by smaller models after JSON object
        stripped = text[:-2].strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            text = stripped
    fence = JSON_FENCE.fullmatch(text) or JSON_FENCE.search(text)
    candidate = fence[1].strip() if fence else text

    def _no_dups(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate_key:{k}")
            out[k] = v
        return out

    try:
        parsed = json.loads(candidate, object_pairs_hook=_no_dups)
    except Exception as exc:
        if candidate.startswith("{") and candidate.rstrip().endswith("}"):
            try:
                seq = json.loads(f"[{candidate}]", object_pairs_hook=_no_dups)
                if isinstance(seq, list) and seq and all(isinstance(x, dict) for x in seq):
                    merged_calls = []
                    for obj in seq:
                        if isinstance(obj.get("calls"), list):
                            merged_calls.extend(obj["calls"])
                    if merged_calls:
                        return {"action": "call_tools", "calls": merged_calls}, None
                    return seq[-1], None
            except Exception:
                pass
        return None, f"invalid_json:{exc}"
    if not isinstance(parsed, dict):
        return None, "not_json_object"
    return parsed, None


def _is_iso(val: Any) -> bool:
    return isinstance(val, str) and bool(ISO_RE.match(val.strip()))


def build_generic_preprocess_facts(
    *,
    inputs: dict[str, str],
    contract: dict[str, Any],
) -> dict[str, Any]:
    """Generic host preprocessing: input schema, stop guard, ID catalog, and temporal pair diffs/conflicts."""
    stop_guard = tool_guard_check_stop_conditions(inputs, contract)
    id_catalog = extract_valid_id_catalog(inputs)
    inspected = tool_data_inspect_inputs(inputs)
    files_parsed = {k: v.get("parsed") for k, v in inspected["files"].items() if v.get("present")}

    # Collect generic interval overlap snapshot if any file holds a list of interval dicts with start & end
    interval_conflicts: list[dict[str, Any]] = []
    time_diffs: list[dict[str, Any]] = []

    all_records_by_key: dict[str, list[dict[str, Any]]] = {}
    for fn, doc in files_parsed.items():
        if isinstance(doc, dict):
            for k, v in doc.items():
                if isinstance(v, list) and all(isinstance(x, dict) for x in v):
                    # Check if objects have start/end ISO intervals
                    iv_list = [
                        {"id": str(x.get("event_id") or x.get("id") or f"{fn}_{idx}"),
                         "start": x["start"], "end": x["end"],
                         "cancelled": bool(x.get("cancelled") or x.get("status") == "cancelled")}
                        for idx, x in enumerate(v)
                        if _is_iso(x.get("start")) and _is_iso(x.get("end"))
                    ]
                    if iv_list:
                        try:
                            conf = tool_time_check_conflicts(intervals=iv_list)
                            interval_conflicts.append({
                                "source_file": fn,
                                "list_key": k,
                                "active_interval_count": len([x for x in iv_list if not x["cancelled"]]),
                                "existing_conflicts": conf["conflicts"],
                            })
                        except Exception:
                            pass
                    # Collect records keyed by shared IDs for pairwise time diffs
                    for rec in v:
                        for key_field in ("order_id", "tx_id", "run_id", "event_id"):
                            if isinstance(rec.get(key_field), str) and rec[key_field]:
                                all_records_by_key.setdefault(f"{key_field}={rec[key_field]}", []).append(
                                    {"_file": fn, **rec}
                                )

    # Pairwise time_diff for records sharing a reference key (e.g. start/end timestamp pairs across files)
    for join_key, recs in sorted(all_records_by_key.items()):
        ts_points: list[tuple[str, str, str]] = []
        for r in recs:
            for fk, fv in r.items():
                if _is_iso(fv):
                    ts_points.append((r["_file"], fk, fv))
        if len(ts_points) >= 2:
            distinct = [(f, k, v) for f, k, v in ts_points]
            # Sort chronologically and compute earliest -> subsequent spans across distinct files
            for i in range(len(distinct)):
                for j in range(i + 1, len(distinct)):
                    f1, k1, v1 = distinct[i]
                    f2, k2, v2 = distinct[j]
                    if f1 == f2 and k1 == k2:
                        continue
                    try:
                        dt1 = datetime.fromisoformat(v1.replace("Z", "+00:00"))
                        dt2 = datetime.fromisoformat(v2.replace("Z", "+00:00"))
                        if dt2 >= dt1:
                            td = tool_time_diff(start=v1, end=v2, unit="days")
                            time_diffs.append({
                                "join_key": join_key,
                                "from": f"{f1}.{k1}",
                                "to": f"{f2}.{k2}",
                                "elapsed_days": td["elapsed_days_exact"],
                                "elapsed_seconds": td["elapsed_seconds"],
                            })
                        else:
                            td = tool_time_diff(start=v2, end=v1, unit="days")
                            time_diffs.append({
                                "join_key": join_key,
                                "from": f"{f2}.{k2}",
                                "to": f"{f1}.{k1}",
                                "elapsed_days": td["elapsed_days_exact"],
                                "elapsed_seconds": td["elapsed_seconds"],
                            })
                    except Exception:
                        pass
            if len(time_diffs) >= 24:
                break

    return {
        "stop_guard": stop_guard,
        "valid_id_catalog": id_catalog,
        "computed_time_diffs": time_diffs[:24],
        "interval_snapshot_conflicts": interval_conflicts,
    }


def run_tool_assisted_student(
    request: dict[str, Any],
    *,
    student_call_fn: Callable[[list[dict[str, str]]], tuple[str, dict[str, Any]]],
    teaching_package: TeachingPackage | None = None,
    max_turns: int = 4,
    max_tool_calls: int = 8,
    max_total_tokens: int = 24000,
) -> dict[str, Any]:
    """Execute staged task decomposition: host_preprocess -> Student+tools -> host_validation -> host_assembly."""
    t_start = time.perf_counter()
    inputs = dict(request.get("inputs") or {})
    contract = dict(request.get("contract") or {})
    output_paths = list(request.get("output_paths") or contract.get("output_paths") or [])
    if not output_paths:
        raise ValueError("request must define output_paths")
    target_path = output_paths[0]
    schema_summary = contract.get("schema_summary") or "{}"

    # Stage 1: Deterministic preprocessing (facts only, zero business decisions)
    t_pre0 = time.perf_counter()
    preprocess_facts = build_generic_preprocess_facts(inputs=inputs, contract=contract)
    pre_ms = round((time.perf_counter() - t_pre0) * 1000)

    step_trace: list[dict[str, Any]] = [
        {
            "step": 1,
            "actor": "host_preprocess",
            "input_files": sorted(inputs.keys()),
            "output_summary": {
                "stop_should_stop": preprocess_facts["stop_guard"]["should_stop"],
                "time_diffs_count": len(preprocess_facts["computed_time_diffs"]),
                "file_line_refs_count": len(preprocess_facts["valid_id_catalog"]["file_line_refs"]),
            },
            "calls": 0,
            "tokens": 0,
            "duration_ms": pre_ms,
            "affects_final_artifact": True,
        }
    ]

    registry = RestrictedToolRegistry(inputs=inputs, contract=contract, max_calls=max_tool_calls)

    sys_lines = [
        "You solve structured tasks in collaboration with verified deterministic tools.",
        "On EACH turn, return ONLY ONE valid JSON object (no surrounding prose):",
        '1) To run deterministic tools (ONLY if you need computations/checks not already in Host Preprocessed Facts; batch all calls in ONE list):',
        '   {"action": "call_tools", "calls": [{"tool": "<name>", "args": {...}}]}',
        '2) To submit your final answer directly or after tool results (strictly matching schema ' + schema_summary + '):',
        '   {"action": "submit", "status": "completed", "deliverable": <artifact_json_matching_schema>, "confidence": "high"}',
        '   OR when batch stop conditions explicitly apply (NEVER omit "reason"):',
        '   {"action": "submit", "status": "drift_detected"|"needs_review", "reason": "<reason>", "deliverable": null, "confidence": "high"}',
        'If uncertain and escalation to a stronger reviewer is needed, set "confidence": "low" with "escalation_reason".',
        "",
        RestrictedToolRegistry.tool_specs_summary(),
    ]
    if teaching_package is not None:
        sys_lines.append("")
        sys_lines.append(render_teaching_package(teaching_package, include_tools=True))

    user_payload = (
        f"Task description:\n{request.get('prompt', '')}\n\n"
        f"Public contract:\n{json.dumps(contract, ensure_ascii=False)}\n\n"
        f"Host Preprocessed Deterministic Facts (verified ground facts):\n"
        f"{json.dumps(preprocess_facts, ensure_ascii=False)}\n\n"
        f"Raw Inputs:\n{json.dumps(inputs, ensure_ascii=False)}"
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": "\n".join(sys_lines)},
        {"role": "user", "content": user_payload},
    ]

    model_calls: list[dict[str, Any]] = []
    tool_errors: list[str] = []
    tool_calls_attempted = 0
    tool_calls_executed = 0
    tool_calls_succeeded = 0
    tool_calls_param_error = 0
    tool_calls_invalid_tool = 0
    tool_calls_exec_error = 0
    tool_calls_by_name: dict[str, int] = {}
    tool_budget_exhausted = False
    host_validation_history: list[dict[str, Any]] = []
    total_tokens_used = 0
    overrun_reason: str | None = None
    final_status = "needs_review"
    final_reason: str | None = "max_turns_exceeded"
    final_deliverable: Any = None
    last_validation: dict[str, Any] = {"valid": False, "errors": ["no_submission"]}
    last_raw_output = ""
    last_format_error: str | None = None
    student_confidence = "high"
    escalation_reason: str | None = None
    student_deliverable_sha: str | None = None

    total_loop_limit = int(max_turns) + 1
    for turn in range(1, total_loop_limit + 1):
        if total_tokens_used >= int(max_total_tokens) and turn > 1:
            tool_budget_exhausted = True
            overrun_reason = f"token_budget_exceeded_at_turn_{turn}"
            final_reason = f"token_budget_exceeded:{total_tokens_used}"
            break

        submit_only = (turn == total_loop_limit)
        raw_reply, call_meta = student_call_fn(messages)
        last_raw_output = str(raw_reply or "")
        model_calls.append(call_meta)
        in_tok = call_meta.get("input_tokens")
        out_tok = call_meta.get("output_tokens")
        turn_tok = (in_tok + out_tok) if (isinstance(in_tok, int) and isinstance(out_tok, int)) else 0
        total_tokens_used += turn_tok

        messages.append({"role": "assistant", "content": last_raw_output})
        parsed, parse_err = _parse_json_object(last_raw_output)
        if parsed is None:
            last_format_error = parse_err
            step_trace.append({
                "step": len(step_trace) + 1,
                "actor": "student",
                "turn": turn,
                "action": "parse_error",
                "output_summary": parse_err,
                "calls": 1,
                "tokens": turn_tok,
                "duration_ms": int(call_meta.get("duration_ms") or 0),
                "affects_final_artifact": False,
            })
            if turn < total_loop_limit:
                messages.append({
                    "role": "user",
                    "content": (
                        f"Format error ({parse_err}). Return ONLY ONE strict JSON object: either "
                        '{"action":"call_tools","calls":[...]} or {"action":"submit","status":"completed","deliverable":{...},"confidence":"high"}.'
                    ),
                })
                continue
            final_status = "needs_review"
            final_reason = f"format_failure:{parse_err}"
            break

        action = parsed.get("action")
        if (action == "call_tools" or (action is None and isinstance(parsed.get("calls"), list))) and not submit_only:
            req_calls = parsed.get("calls") or []
            if not isinstance(req_calls, list) or not req_calls:
                messages.append({
                    "role": "user",
                    "content": "Empty tool calls list. Provide valid calls or submit your final deliverable JSON.",
                })
                continue
            tool_results = []
            for tc in req_calls:
                tool_calls_attempted += 1
                if not isinstance(tc, dict):
                    tool_calls_param_error += 1
                    res = {"ok": False, "tool": "unknown", "error": "tool_call_must_be_object"}
                else:
                    tname = str(tc.get("tool") or tc.get("name") or "")
                    targs = tc.get("args") if "args" in tc else tc.get("arguments")
                    calls_before = registry.calls_used
                    res = registry.execute(tname, targs)
                    entered_exec = registry.calls_used > calls_before
                    if entered_exec:
                        tool_calls_executed += 1
                        tool_calls_by_name[tname] = tool_calls_by_name.get(tname, 0) + 1
                    err_s = str(res.get("error") or "")
                    if res.get("ok"):
                        tool_calls_succeeded += 1
                    elif err_s.startswith("tool_call_budget_exceeded:"):
                        tool_budget_exhausted = True
                    elif err_s.startswith("illegal_or_unknown_tool:"):
                        tool_calls_invalid_tool += 1
                    elif err_s.startswith(("tool_args_", "invalid_tool_args")):
                        tool_calls_param_error += 1
                    else:
                        tool_calls_exec_error += 1
                if not res.get("ok"):
                    tool_errors.append(str(res.get("error") or "tool_error"))
                tool_results.append(res)
            step_trace.append({
                "step": len(step_trace) + 1,
                "actor": "student_plus_tools",
                "turn": turn,
                "action": "call_tools",
                "tools": [r.get("tool") for r in tool_results],
                "calls": len(tool_results),
                "tokens": turn_tok,
                "duration_ms": int(call_meta.get("duration_ms") or 0),
                "affects_final_artifact": True,
            })
            if turn >= int(max_turns):
                messages.append({
                    "role": "user",
                    "content": (
                        f"Tool results:\n{json.dumps(tool_results, ensure_ascii=False)}\n\n"
                        "FINAL SUBMIT TURN (tool calls disabled now). Using all Host Preprocessed Facts and Tool results above, "
                        'return ONLY {"action":"submit","status":"completed","deliverable":{...},"confidence":"high"} '
                        '(or {"action":"submit","status":"drift_detected"|"needs_review","reason":"<reason>","deliverable":null,"confidence":"high"}).'
                    ),
                })
            else:
                messages.append({
                    "role": "user",
                    "content": (
                        f"Tool results:\n{json.dumps(tool_results, ensure_ascii=False)}\n\n"
                        f"Remaining turns: {int(max_turns) - turn}. Now return "
                        '{"action":"submit","status":"completed","deliverable":{...},"confidence":"high"} '
                        "(or call tools once more only if strictly needed)."
                    ),
                })
            continue
        if (action == "call_tools" or (action is None and isinstance(parsed.get("calls"), list))) and submit_only:
            tool_budget_exhausted = True
            final_status = "needs_review"
            final_reason = "max_turns_exceeded_without_submit"
            break

        # Submission path: accept wrapped `submit` OR direct contract deliverable / stop envelope
        last_format_error = None
        if action == "submit" or "deliverable" in parsed:
            sub_status = str(parsed.get("status") or "completed")
            sub_reason = parsed.get("reason")
            sub_deliv = parsed.get("deliverable")
            if isinstance(sub_deliv, dict) and isinstance(sub_deliv.get("writes"), dict) and target_path in sub_deliv["writes"]:
                inner = sub_deliv["writes"][target_path]
                sub_deliv = json.loads(inner) if isinstance(inner, str) else inner
            student_confidence = str(parsed.get("confidence") or "high").lower()
            escalation_reason = parsed.get("escalation_reason")
        elif parsed.get("status") in {"drift_detected", "needs_review"} and isinstance(parsed.get("writes"), dict):
            sub_status = str(parsed["status"])
            sub_reason = str(parsed.get("reason") or sub_status)
            sub_deliv = parsed["writes"] or None
        elif isinstance(parsed.get("writes"), dict) and target_path in parsed["writes"]:
            sub_status = str(parsed.get("status") or "completed")
            sub_reason = parsed.get("reason")
            inner = parsed["writes"][target_path]
            sub_deliv = json.loads(inner) if isinstance(inner, str) else inner
        else:
            top_keys = list(contract.get("top_level_keys") or [])
            if top_keys and all(k in parsed for k in top_keys):
                sub_status = "completed"
                sub_reason = None
                sub_deliv = parsed
            else:
                sub_status = str(parsed.get("status") or "completed")
                sub_reason = parsed.get("reason")
                sub_deliv = parsed

        # Host-side deterministic validation gate
        val = guard_validate_submission(
            status=sub_status,
            deliverable=sub_deliv,
            reason=sub_reason,
            contract=contract,
            inputs=inputs,
        )
        last_validation = val
        final_status = sub_status
        final_reason = sub_reason
        final_deliverable = sub_deliv
        host_validation_history.append({
            "turn": turn,
            "valid": bool(val.get("valid", False)),
            "errors": list(val.get("errors") or []),
            "candidate_status": sub_status,
            "candidate_reason": sub_reason,
            "candidate_deliverable": sub_deliv,
        })
        if sub_deliv is not None:
            student_deliverable_sha = _sha256_json(sub_deliv)

        step_trace.append({
            "step": len(step_trace) + 1,
            "actor": "student",
            "turn": turn,
            "action": "submit",
            "validation_valid": val["valid"],
            "validation_errors": val["errors"][:5],
            "calls": 1,
            "tokens": turn_tok,
            "duration_ms": int(call_meta.get("duration_ms") or 0),
            "affects_final_artifact": True,
        })

        if val["valid"]:
            break
        if turn < total_loop_limit:
            messages.append({
                "role": "user",
                "content": (
                    f"Host pre-write validation rejected your submission with errors:\n"
                    f"{json.dumps(val['errors'], ensure_ascii=False)}\n\n"
                    "Use tools (check_conservation, time_check_conflicts, time_diff, evidence_verify, guard_check_stop_conditions) "
                    "or fix every error above, then re-submit valid JSON."
                ),
            })
            continue
        break

    # Stage 3: Host deterministic assembly
    writes: dict[str, str] = {}
    if final_status == "completed" and isinstance(final_deliverable, dict):
        writes = {target_path: json.dumps(final_deliverable, indent=2, ensure_ascii=False)}
    elif final_status == "needs_review" and final_reason is None:
        final_reason = "format_failure:invalid_submission"

    assembled_sha = None
    if writes and target_path in writes:
        try:
            assembled_sha = _sha256_json(json.loads(writes[target_path]))
        except Exception:
            assembled_sha = None

    # Verify Student truly participated and shaped final deliverable or stop decision
    student_participated = len(model_calls) > 0 and any(
        st["actor"] == "student" and st.get("affects_final_artifact") for st in step_trace
    )
    empty_dict_sha = _sha256_json({})
    student_contribution_verified = bool(
        student_participated
        and (
            (final_status in {"drift_detected", "needs_review"} and not writes and (student_deliverable_sha is None or student_deliverable_sha == empty_dict_sha))
            or (assembled_sha is not None and assembled_sha == student_deliverable_sha)
        )
    )

    needs_escalation = bool(
        (not last_validation.get("valid", False))
        or student_confidence == "low"
        or escalation_reason
        or last_format_error is not None
    )

    step_trace.append({
        "step": len(step_trace) + 1,
        "actor": "host_assembly",
        "output_paths": sorted(writes.keys()),
        "host_validation_valid": bool(last_validation.get("valid", False)),
        "student_contribution_verified": student_contribution_verified,
        "duration_ms": round((time.perf_counter() - t_start) * 1000),
        "affects_final_artifact": True,
    })

    in_sum = sum(c["input_tokens"] for c in model_calls if isinstance(c.get("input_tokens"), int))
    out_sum = sum(c["output_tokens"] for c in model_calls if isinstance(c.get("output_tokens"), int))
    all_usage = bool(model_calls) and all(
        isinstance(c.get("input_tokens"), int) and isinstance(c.get("output_tokens"), int)
        for c in model_calls
    )

    actual_tot_tok = (in_sum + out_sum) if all_usage else (total_tokens_used if model_calls else None)
    cfg_budget = int(max_total_tokens)
    budget_exceeded = bool(actual_tot_tok is not None and actual_tot_tok > cfg_budget)
    excess_tok = max(0, actual_tot_tok - cfg_budget) if actual_tot_tok is not None else None
    if budget_exceeded and overrun_reason is None:
        overrun_reason = "single_or_multi_turn_token_overrun_within_loop"

    out_payload: dict[str, Any] = {
        "status": final_status,
        **({"reason": final_reason} if final_reason else {}),
        "writes": writes,
        "model": model_calls[-1].get("model") if model_calls else None,
        "model_calls": model_calls,
        "usage": {"input_tokens": in_sum, "output_tokens": out_sum} if all_usage else None,
        "format_error": last_format_error,
        "raw_output": last_raw_output,
        "tool_suite_version": TOOL_SUITE_VERSION,
        "tool_calls_count": registry.calls_used,
        "tool_audit_log": registry.audit_log,
        "tool_errors": tool_errors,
        "tool_stats": {
            "attempted": tool_calls_attempted,
            "executed": tool_calls_executed,
            "succeeded": tool_calls_succeeded,
            "param_errors": tool_calls_param_error,
            "invalid_tools": tool_calls_invalid_tool,
            "execution_errors": tool_calls_exec_error,
            "by_tool": tool_calls_by_name,
            "budget_exhausted": bool(tool_budget_exhausted or registry.calls_used >= max_tool_calls),
            "submitted_after_tools": bool(tool_calls_attempted > 0 and len(host_validation_history) > 0),
            "first_turn_direct_submit": bool(tool_calls_attempted == 0 and len(host_validation_history) > 0),
            "tool_protocol_mode": "json_text",
        },
        "budget_audit": {
            "configured_token_budget": cfg_budget,
            "actual_total_tokens": actual_tot_tok,
            "budget_exceeded": budget_exceeded,
            "excess_tokens": excess_tok,
            "overrun_reason": overrun_reason,
        },
        "host_validation": last_validation,
        "host_validation_history": host_validation_history,
        "student_confidence": student_confidence,
        "escalation_reason": escalation_reason,
        "needs_escalation": needs_escalation,
        "student_contribution_verified": student_contribution_verified,
        "step_trace": step_trace,
    }
    return out_payload


def run_native_tool_assisted_student(
    request: dict[str, Any],
    *,
    student_native_call_fn: Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], tuple[dict[str, Any], dict[str, Any]]],
    teaching_package: TeachingPackage | None = None,
    max_turns: int = 4,
    max_tool_calls: int = 8,
    max_total_tokens: int = 24000,
    preflight_budget_check: bool = False,
    reserve_output_tokens: int = 4096,
) -> dict[str, Any]:
    """Execute staged Student + Native OpenAI Function Calling over the exact same RestrictedToolRegistry."""
    t_start = time.perf_counter()
    inputs = dict(request.get("inputs") or {})
    contract = dict(request.get("contract") or {})
    output_paths = list(request.get("output_paths") or contract.get("output_paths") or [])
    if not output_paths:
        raise ValueError("request must define output_paths")
    target_path = output_paths[0]
    schema_summary = contract.get("schema_summary") or "{}"

    t_pre0 = time.perf_counter()
    preprocess_facts = build_generic_preprocess_facts(inputs=inputs, contract=contract)
    pre_ms = round((time.perf_counter() - t_pre0) * 1000)

    step_trace: list[dict[str, Any]] = [
        {
            "step": 1,
            "actor": "host_preprocess",
            "input_files": sorted(inputs.keys()),
            "output_summary": {
                "stop_should_stop": preprocess_facts["stop_guard"]["should_stop"],
                "time_diffs_count": len(preprocess_facts["computed_time_diffs"]),
                "file_line_refs_count": len(preprocess_facts["valid_id_catalog"]["file_line_refs"]),
            },
            "calls": 0,
            "tokens": 0,
            "duration_ms": pre_ms,
            "affects_final_artifact": True,
        }
    ]

    registry = RestrictedToolRegistry(inputs=inputs, contract=contract, max_calls=max_tool_calls)
    tool_schemas = RestrictedToolRegistry.openai_tool_schemas()

    sys_lines = [
        "You solve structured tasks in collaboration with verified deterministic function tools.",
        "You may invoke the declared function tools when computations or checks are not already in Host Preprocessed Facts.",
        "When ready to submit your final answer (either directly or after tool results), return ONLY ONE valid JSON object (no surrounding prose):",
        f"1) Normal delivery (deliverable strictly matching schema {schema_summary}):",
        '   {"action": "submit", "status": "completed", "deliverable": <artifact_json_matching_schema>, "confidence": "high"}',
        '2) When batch stop conditions explicitly apply (NEVER omit "reason"):',
        '   {"action": "submit", "status": "drift_detected"|"needs_review", "reason": "<reason>", "deliverable": null, "confidence": "high"}',
    ]
    if teaching_package is not None:
        sys_lines.append("")
        sys_lines.append(render_teaching_package(teaching_package, include_tools=True))

    user_payload = (
        f"Task description:\n{request.get('prompt', '')}\n\n"
        f"Public contract:\n{json.dumps(contract, ensure_ascii=False)}\n\n"
        f"Host Preprocessed Deterministic Facts (verified ground facts):\n"
        f"{json.dumps(preprocess_facts, ensure_ascii=False)}\n\n"
        f"Raw Inputs:\n{json.dumps(inputs, ensure_ascii=False)}"
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "\n".join(sys_lines)},
        {"role": "user", "content": user_payload},
    ]

    model_calls: list[dict[str, Any]] = []
    tool_errors: list[str] = []
    tool_calls_attempted = 0
    tool_calls_executed = 0
    tool_calls_succeeded = 0
    tool_calls_param_error = 0
    tool_calls_invalid_tool = 0
    tool_calls_exec_error = 0
    tool_calls_by_name: dict[str, int] = {}
    tool_budget_exhausted = False
    host_validation_history: list[dict[str, Any]] = []
    total_tokens_used = 0
    overrun_reason: str | None = None
    preflight_stopped = False
    observed_chars_total = 0
    observed_in_tok_total = 0
    est_vs_actual_errors: list[int] = []
    final_status = "needs_review"
    final_reason: str | None = "max_turns_exceeded"
    final_deliverable: Any = None
    last_validation: dict[str, Any] = {"valid": False, "errors": ["no_submission"]}
    last_raw_output = ""
    last_format_error: str | None = None
    student_confidence = "high"
    escalation_reason: str | None = None
    student_deliverable_sha: str | None = None

    def _estimate_prompt_tokens(msgs: list[dict[str, Any]]) -> tuple[int, int]:
        raw_chars = len(json.dumps(msgs, ensure_ascii=False))
        if observed_in_tok_total > 0 and observed_chars_total > 0:
            ratio = observed_chars_total / observed_in_tok_total
            est = math.ceil(raw_chars / max(1.5, min(6.0, ratio)))
        else:
            est = math.ceil(raw_chars / 3.5)
        return raw_chars, est

    total_loop_limit = int(max_turns) + 1
    for turn in range(1, total_loop_limit + 1):
        prompt_chars, est_next_in = _estimate_prompt_tokens(messages)
        if preflight_budget_check and turn > 1:
            if total_tokens_used + est_next_in + int(reserve_output_tokens) > int(max_total_tokens):
                tool_budget_exhausted = True
                preflight_stopped = True
                overrun_reason = f"preflight_budget_guard_at_turn_{turn}"
                final_status = "needs_review"
                final_reason = (
                    f"token_budget_preflight_stop:used={total_tokens_used},"
                    f"est_next={est_next_in},reserve={reserve_output_tokens}"
                )
                break
        elif total_tokens_used >= int(max_total_tokens) and turn > 1:
            tool_budget_exhausted = True
            overrun_reason = f"token_budget_exceeded_at_turn_{turn}"
            final_reason = f"token_budget_exceeded:{total_tokens_used}"
            break

        submit_only = (turn == total_loop_limit)
        active_tools = None if submit_only else tool_schemas
        assistant_msg, call_meta = student_native_call_fn(messages, active_tools)
        model_calls.append(call_meta)
        in_tok = call_meta.get("input_tokens")
        out_tok = call_meta.get("output_tokens")
        if isinstance(in_tok, int) and in_tok > 0:
            observed_chars_total += prompt_chars
            observed_in_tok_total += in_tok
            est_vs_actual_errors.append(est_next_in - in_tok)
        turn_tok = (in_tok + out_tok) if (isinstance(in_tok, int) and isinstance(out_tok, int)) else 0
        total_tokens_used += turn_tok

        native_tcs = list(assistant_msg.get("tool_calls") or [])
        content_str = str(assistant_msg.get("content") or "")
        last_raw_output = content_str or json.dumps(assistant_msg, ensure_ascii=False)
        messages.append(assistant_msg)

        if native_tcs and not submit_only:
            tool_names_turn = []
            for idx, tc in enumerate(native_tcs):
                tool_calls_attempted += 1
                tc_id = str(tc.get("id") or f"call_{turn}_{idx}")
                fn_obj = tc.get("function") if isinstance(tc, dict) else None
                tname = str((fn_obj or {}).get("name") or "")
                raw_args = (fn_obj or {}).get("arguments")
                if isinstance(raw_args, str):
                    try:
                        targs = json.loads(raw_args) if raw_args.strip() else {}
                    except Exception as exc:
                        tool_calls_param_error += 1
                        res = {"ok": False, "tool": tname, "error": f"invalid_tool_args_json:{exc}"}
                        tool_errors.append(res["error"])
                        messages.append({"role": "tool", "tool_call_id": tc_id, "name": tname, "content": json.dumps(res, ensure_ascii=False)})
                        tool_names_turn.append(tname)
                        continue
                else:
                    targs = raw_args
                calls_before = registry.calls_used
                res = registry.execute(tname, targs)
                entered_exec = registry.calls_used > calls_before
                if entered_exec:
                    tool_calls_executed += 1
                    tool_calls_by_name[tname] = tool_calls_by_name.get(tname, 0) + 1
                err_s = str(res.get("error") or "")
                if res.get("ok"):
                    tool_calls_succeeded += 1
                elif err_s.startswith("tool_call_budget_exceeded:"):
                    tool_budget_exhausted = True
                elif err_s.startswith("illegal_or_unknown_tool:"):
                    tool_calls_invalid_tool += 1
                elif err_s.startswith(("tool_args_", "invalid_tool_args")):
                    tool_calls_param_error += 1
                else:
                    tool_calls_exec_error += 1
                if not res.get("ok"):
                    tool_errors.append(err_s or "tool_error")
                tool_names_turn.append(tname)
                messages.append({"role": "tool", "tool_call_id": tc_id, "name": tname, "content": json.dumps(res, ensure_ascii=False)})

            step_trace.append({
                "step": len(step_trace) + 1,
                "actor": "student_plus_native_tools",
                "turn": turn,
                "action": "native_tool_calls",
                "tools": tool_names_turn,
                "calls": len(native_tcs),
                "tokens": turn_tok,
                "duration_ms": int(call_meta.get("duration_ms") or 0),
                "affects_final_artifact": True,
            })
            if turn >= int(max_turns):
                messages.append({
                    "role": "user",
                    "content": (
                        "FINAL SUBMIT TURN (tools disabled now). Using Host Preprocessed Facts and all tool results above, "
                        'return ONLY ONE strict JSON object: {"action":"submit","status":"completed","deliverable":{...},"confidence":"high"} '
                        '(or {"action":"submit","status":"drift_detected"|"needs_review","reason":"<reason>","deliverable":null,"confidence":"high"}).'
                    ),
                })
            continue

        if native_tcs and submit_only:
            tool_budget_exhausted = True
            final_status = "needs_review"
            final_reason = "max_turns_exceeded_without_submit"
            break

        # Final text JSON submission (NEVER count JSON-text call_tools as native)
        parsed, parse_err = _parse_json_object(content_str)
        if parsed is None:
            last_format_error = parse_err
            step_trace.append({
                "step": len(step_trace) + 1,
                "actor": "student",
                "turn": turn,
                "action": "parse_error",
                "output_summary": parse_err,
                "calls": 1,
                "tokens": turn_tok,
                "duration_ms": int(call_meta.get("duration_ms") or 0),
                "affects_final_artifact": False,
            })
            if turn < total_loop_limit:
                messages.append({
                    "role": "user",
                    "content": (
                        f"Format error ({parse_err}). Return ONLY ONE strict JSON object: "
                        '{"action":"submit","status":"completed","deliverable":{...},"confidence":"high"}.'
                    ),
                })
                continue
            final_status = "needs_review"
            final_reason = f"format_failure:{parse_err}"
            break

        last_format_error = None
        action = parsed.get("action")
        if action == "submit" or "deliverable" in parsed:
            sub_status = str(parsed.get("status") or "completed")
            sub_reason = parsed.get("reason")
            sub_deliv = parsed.get("deliverable")
            if isinstance(sub_deliv, dict) and isinstance(sub_deliv.get("writes"), dict) and target_path in sub_deliv["writes"]:
                inner = sub_deliv["writes"][target_path]
                sub_deliv = json.loads(inner) if isinstance(inner, str) else inner
            student_confidence = str(parsed.get("confidence") or "high").lower()
            escalation_reason = parsed.get("escalation_reason")
        elif parsed.get("status") in {"drift_detected", "needs_review"} and isinstance(parsed.get("writes"), dict):
            sub_status = str(parsed["status"])
            sub_reason = str(parsed.get("reason") or sub_status)
            sub_deliv = parsed["writes"] or None
        elif isinstance(parsed.get("writes"), dict) and target_path in parsed["writes"]:
            sub_status = str(parsed.get("status") or "completed")
            sub_reason = parsed.get("reason")
            inner = parsed["writes"][target_path]
            sub_deliv = json.loads(inner) if isinstance(inner, str) else inner
        else:
            top_keys = list(contract.get("top_level_keys") or [])
            if top_keys and all(k in parsed for k in top_keys):
                sub_status = "completed"
                sub_reason = None
                sub_deliv = parsed
            else:
                sub_status = str(parsed.get("status") or "completed")
                sub_reason = parsed.get("reason")
                sub_deliv = parsed

        val = guard_validate_submission(
            status=sub_status,
            deliverable=sub_deliv,
            reason=sub_reason,
            contract=contract,
            inputs=inputs,
        )
        last_validation = val
        final_status = sub_status
        final_reason = sub_reason
        final_deliverable = sub_deliv
        if sub_deliv is not None:
            student_deliverable_sha = _sha256_json(sub_deliv)

        host_validation_history.append({
            "turn": turn,
            "valid": bool(val.get("valid", False)),
            "errors": list(val.get("errors") or []),
            "candidate_status": sub_status,
            "candidate_reason": sub_reason,
            "candidate_deliverable": sub_deliv,
        })
        step_trace.append({
            "step": len(step_trace) + 1,
            "actor": "student",
            "turn": turn,
            "action": "submit",
            "validation_valid": val["valid"],
            "validation_errors": val["errors"][:5],
            "calls": 1,
            "tokens": turn_tok,
            "duration_ms": int(call_meta.get("duration_ms") or 0),
            "affects_final_artifact": True,
        })

        if val["valid"]:
            break
        if turn < total_loop_limit:
            messages.append({
                "role": "user",
                "content": (
                    f"Host pre-write validation rejected your submission with errors:\n"
                    f"{json.dumps(val['errors'], ensure_ascii=False)}\n\n"
                    "Use tools or fix every error above, then re-submit valid JSON."
                ),
            })
            continue
        break

    writes: dict[str, str] = {}
    if final_status == "completed" and isinstance(final_deliverable, dict):
        writes = {target_path: json.dumps(final_deliverable, indent=2, ensure_ascii=False)}
    elif final_status == "needs_review" and final_reason is None:
        final_reason = "format_failure:invalid_submission"

    assembled_sha = None
    if writes and target_path in writes:
        try:
            assembled_sha = _sha256_json(json.loads(writes[target_path]))
        except Exception:
            assembled_sha = None

    student_participated = len(model_calls) > 0 and any(
        st["actor"] == "student" and st.get("affects_final_artifact") for st in step_trace
    )
    empty_dict_sha = _sha256_json({})
    student_contribution_verified = bool(
        student_participated
        and (
            (final_status in {"drift_detected", "needs_review"} and not writes and (student_deliverable_sha is None or student_deliverable_sha == empty_dict_sha))
            or (assembled_sha is not None and assembled_sha == student_deliverable_sha)
        )
    )
    needs_escalation = bool(
        (not last_validation.get("valid", False))
        or student_confidence == "low"
        or escalation_reason
        or last_format_error is not None
    )

    step_trace.append({
        "step": len(step_trace) + 1,
        "actor": "host_assembly",
        "output_paths": sorted(writes.keys()),
        "host_validation_valid": bool(last_validation.get("valid", False)),
        "student_contribution_verified": student_contribution_verified,
        "duration_ms": round((time.perf_counter() - t_start) * 1000),
        "affects_final_artifact": True,
    })

    in_sum = sum(c["input_tokens"] for c in model_calls if isinstance(c.get("input_tokens"), int))
    out_sum = sum(c["output_tokens"] for c in model_calls if isinstance(c.get("output_tokens"), int))
    all_usage = bool(model_calls) and all(
        isinstance(c.get("input_tokens"), int) and isinstance(c.get("output_tokens"), int)
        for c in model_calls
    )
    actual_tot_tok = (in_sum + out_sum) if all_usage else None
    cfg_budget = int(max_total_tokens)
    budget_exceeded = bool(actual_tot_tok is not None and actual_tot_tok > cfg_budget)
    excess_tok = max(0, actual_tot_tok - cfg_budget) if actual_tot_tok is not None else None
    if budget_exceeded and overrun_reason is None:
        overrun_reason = "single_or_multi_turn_token_overrun_within_loop"

    return {
        "status": final_status,
        **({"reason": final_reason} if final_reason else {}),
        "writes": writes,
        "model": model_calls[-1].get("model") if model_calls else None,
        "model_calls": model_calls,
        "usage": {"input_tokens": in_sum, "output_tokens": out_sum} if all_usage else None,
        "format_error": last_format_error,
        "raw_output": last_raw_output,
        "tool_suite_version": TOOL_SUITE_VERSION,
        "tool_calls_count": registry.calls_used,
        "tool_audit_log": registry.audit_log,
        "tool_errors": tool_errors,
        "tool_stats": {
            "attempted": tool_calls_attempted,
            "executed": tool_calls_executed,
            "succeeded": tool_calls_succeeded,
            "param_errors": tool_calls_param_error,
            "invalid_tools": tool_calls_invalid_tool,
            "execution_errors": tool_calls_exec_error,
            "by_tool": tool_calls_by_name,
            "budget_exhausted": bool(tool_budget_exhausted or registry.calls_used >= max_tool_calls),
            "submitted_after_tools": bool(tool_calls_attempted > 0 and len(host_validation_history) > 0),
            "first_turn_direct_submit": bool(tool_calls_attempted == 0 and len(host_validation_history) > 0),
            "tool_protocol_mode": "native_function_calling",
            "native_tool_calls_used": tool_calls_executed > 0,
        },
        "budget_audit": {
            "configured_token_budget": cfg_budget,
            "actual_total_tokens": actual_tot_tok,
            "usage_complete": all_usage,
            "budget_exceeded": budget_exceeded,
            "excess_tokens": excess_tok,
            "overrun_reason": overrun_reason,
            "preflight_budget_check": bool(preflight_budget_check),
            "preflight_stopped": bool(preflight_stopped),
            "reserve_output_tokens": int(reserve_output_tokens) if preflight_budget_check else None,
            "estimation_error_tokens": est_vs_actual_errors,
        },
        "host_validation": last_validation,
        "host_validation_history": host_validation_history,
        "student_confidence": student_confidence,
        "escalation_reason": escalation_reason,
        "needs_escalation": needs_escalation,
        "student_contribution_verified": student_contribution_verified,
        "step_trace": step_trace,
    }
