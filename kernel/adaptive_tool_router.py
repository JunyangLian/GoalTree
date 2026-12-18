"""M4.1 Generic on-demand native tool routing and versioned local contract validator.

Product-layer component: ZERO imports from Benchmark packages, ZERO case/family
specialization, ZERO calls to ground-truth verifiers or historical error tables.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable

from .student_tools import (
    TOOL_SUITE_VERSION,
    guard_validate_submission,
    tool_time_check_conflicts,
)
from .action_feedback import collect_action_facts

JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)

FORBIDDEN_ROUTER_KEYS = frozenset({
    "case_id",
    "id",
    "difficulty",
    "level",
    "fold",
    "round_name",
    "split",
    "stratum",
    "expected",
    "expected_action",
    "reference",
    "verifier",
    "checks",
    "history",
    "family",
})


@dataclass(frozen=True)
class ValidationPolicy:
    """Versioned, configurable pre-delivery validation policy for Arm R."""

    policy_version: str = "m4.6-router-v1"
    name: str = "m4_6_full"
    check_format_and_protocol: bool = True
    check_legacy_host_invariants: bool = True
    check_calendar_buffer: bool = True
    check_calendar_locked: bool = True
    check_ambiguous_experiment_metrics: bool = True
    check_action_facts: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def policy_sha256(self) -> str:
        canonical = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


POLICY_H0_NO_TRIGGER = ValidationPolicy(
    name="h0_no_trigger",
    check_format_and_protocol=False,
    check_legacy_host_invariants=False,
    check_calendar_buffer=False,
    check_calendar_locked=False,
    check_ambiguous_experiment_metrics=False,
)

POLICY_FORMAT_ONLY = ValidationPolicy(
    name="format_only",
    check_format_and_protocol=True,
    check_legacy_host_invariants=False,
    check_calendar_buffer=False,
    check_calendar_locked=False,
    check_ambiguous_experiment_metrics=False,
)

POLICY_FORMAT_PLUS_LEGACY_HOST = ValidationPolicy(
    name="format_plus_legacy_host",
    check_format_and_protocol=True,
    check_legacy_host_invariants=True,
    check_calendar_buffer=False,
    check_calendar_locked=False,
    check_ambiguous_experiment_metrics=False,
)

POLICY_M41_FULL = ValidationPolicy(
    name="m4_6_full",
    check_format_and_protocol=True,
    check_legacy_host_invariants=True,
    check_calendar_buffer=True,
    check_calendar_locked=True,
    check_ambiguous_experiment_metrics=True,
)

# M4.8: same host protection plus contract-bound action facts (calendar locked/buffer/cancel dependency,
# retail pre-verification of proposed refund/exchange approvals). Facts never carry actions or answers.
POLICY_M48_FULL = ValidationPolicy(
    policy_version="m4.8-router-v1",
    name="m4_8_full",
    check_format_and_protocol=True,
    check_legacy_host_invariants=True,
    check_calendar_buffer=True,
    check_calendar_locked=True,
    check_ambiguous_experiment_metrics=True,
    check_action_facts=True,
)


def _strict_parse_json_str(raw_text: str) -> dict[str, Any]:
    """Parse JSON object allowing optional single markdown code fence; forbid dup keys & NaN/Inf."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("empty_payload")
    fence = JSON_FENCE.fullmatch(text)
    if fence:
        candidate = fence[1].strip()
    elif text.startswith("```"):
        raise ValueError("malformed_json_fence")
    else:
        candidate = text

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate_json_key:{k}")
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                raise ValueError(f"invalid_number:{k}")
            out[k] = v
        return out

    def _bad_const(tok: str) -> None:
        raise ValueError(f"invalid_json_constant:{tok}")

    parsed = json.loads(candidate, object_pairs_hook=_no_dups, parse_constant=_bad_const)
    if not isinstance(parsed, dict):
        raise ValueError("deliverable_must_be_json_object")
    return parsed


def _parse_optional_json_input(inputs: dict[str, str], filename: str) -> tuple[bool, Any, str | None]:
    if filename not in inputs:
        return False, None, None
    try:
        return True, json.loads(inputs[filename]), None
    except Exception as exc:
        return True, None, f"{filename}:{exc}"


def _locate_schedule_events_and_buffer(inputs: dict[str, str]) -> dict[str, Any]:
    """Inspect public inputs generically for schedule event snapshot & buffer constraints."""
    events_filename: str | None = None
    events_doc: dict[str, Any] | None = None
    parse_errors: list[str] = []

    for candidate in ("events.json", "calendar.json"):
        if candidate in inputs:
            present, doc, perr = _parse_optional_json_input(inputs, candidate)
            if perr:
                parse_errors.append(perr)
            elif present and isinstance(doc, dict) and isinstance(doc.get("events"), list):
                events_filename = candidate
                events_doc = doc
                break

    if events_doc is None and not parse_errors:
        for fn in sorted(inputs.keys()):
            if not fn.endswith(".json"):
                continue
            _, doc, perr = _parse_optional_json_input(inputs, fn)
            if perr:
                continue
            if isinstance(doc, dict) and isinstance(doc.get("events"), list):
                events_filename = fn
                events_doc = doc
                break

    # Check params.json / policy.json for declared min_buffer_minutes & timezone
    min_buffer_val: Any = None
    min_buffer_declared = False
    timezone_declared = False

    for meta_fn in ("params.json", "policy.json"):
        present, doc, perr = _parse_optional_json_input(inputs, meta_fn)
        if not present:
            continue
        if perr:
            if "min_buffer_minutes" in str(inputs.get(meta_fn) or ""):
                min_buffer_declared = True
            parse_errors.append(perr)
            continue
        if isinstance(doc, dict):
            if "min_buffer_minutes" in doc:
                min_buffer_declared = True
                min_buffer_val = doc["min_buffer_minutes"]
            if doc.get("timezone"):
                timezone_declared = True

    active = bool(events_doc is not None or min_buffer_declared)
    return {
        "active": active,
        "events_filename": events_filename,
        "events_doc": events_doc,
        "min_buffer_declared": min_buffer_declared,
        "min_buffer_raw": min_buffer_val,
        "timezone_declared": timezone_declared,
        "parse_errors": parse_errors,
    }


def _check_calendar_buffer_rule(*, deliverable: dict[str, Any], inputs: dict[str, str]) -> list[str]:
    """Human-specified rule #1: timezone-aware half-open schedule buffer & conflict validation."""
    if not isinstance(deliverable.get("changes"), list):
        return []
    info = _locate_schedule_events_and_buffer(inputs)
    if not info["active"]:
        return []

    errors: list[str] = []
    if info["parse_errors"]:
        return [f"calendar_buffer_parse_error:{';'.join(info['parse_errors'])}"]

    events_doc = info["events_doc"]
    if not isinstance(events_doc, dict) or not isinstance(events_doc.get("events"), list):
        return ["calendar_buffer_parse_error:missing_or_invalid_events_snapshot"]

    min_buf: float = 0.0
    if info["min_buffer_declared"]:
        raw_buf = info["min_buffer_raw"]
        if isinstance(raw_buf, bool) or not isinstance(raw_buf, (int, float)):
            return [f"calendar_buffer_parse_error:invalid_min_buffer_minutes:{raw_buf!r}"]
        min_buf = float(raw_buf)
        if math.isnan(min_buf) or math.isinf(min_buf) or min_buf < 0:
            return [f"calendar_buffer_parse_error:negative_or_nan_min_buffer:{raw_buf!r}"]

    raw_events = events_doc["events"]
    events_map: dict[str, dict[str, Any]] = {}
    saw_tz_aware = False
    saw_naive = False

    def _inspect_tz(ts: Any) -> None:
        nonlocal saw_tz_aware, saw_naive
        if isinstance(ts, str) and ts.strip():
            txt = ts.strip()
            if txt.endswith("Z"):
                txt = txt[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(txt)
                if dt.tzinfo is not None:
                    saw_tz_aware = True
                else:
                    saw_naive = True
            except Exception:
                pass

    for idx, ev in enumerate(raw_events):
        if not isinstance(ev, dict) or not ev.get("event_id"):
            errors.append(f"calendar_buffer_parse_error:invalid_event_entry_at_{idx}")
            return errors
        eid = str(ev["event_id"])
        ev_copy = copy.deepcopy(ev)
        _inspect_tz(ev_copy.get("start"))
        _inspect_tz(ev_copy.get("end"))
        events_map[eid] = ev_copy

    for idx, ch in enumerate(deliverable["changes"]):
        if not isinstance(ch, dict):
            errors.append(f"calendar_buffer_parse_error:change_{idx}_not_object")
            return errors
        action = ch.get("action")
        eid = str(ch.get("event_id") or "")
        if action == "cancel":
            # Illegal cancellation of a protected/locked event must not release its interval for buffer checks.
            if eid in events_map and events_map[eid].get("locked") is not True:
                events_map[eid]["cancelled"] = True
            continue
        if action == "create":
            if not ch.get("start") or not ch.get("end"):
                errors.append(f"calendar_buffer_parse_error:create_change_{idx}_missing_start_or_end")
                return errors
            _inspect_tz(ch.get("start"))
            _inspect_tz(ch.get("end"))
            new_id = eid or str(ch.get("source_id") or f"created_{idx}")
            events_map[new_id] = {
                "event_id": new_id,
                "start": ch["start"],
                "end": ch["end"],
                "cancelled": False,
            }
            continue
        if action == "reschedule" or (action is None and ch.get("start") and ch.get("end")):
            if not ch.get("start") or not ch.get("end"):
                errors.append(f"calendar_buffer_parse_error:reschedule_change_{idx}_missing_start_or_end")
                return errors
            _inspect_tz(ch.get("start"))
            _inspect_tz(ch.get("end"))
            if eid in events_map:
                if events_map[eid].get("locked") is True:
                    continue  # illegal modification; buffer checks keep the protected source interval
                events_map[eid]["start"] = ch["start"]
                events_map[eid]["end"] = ch["end"]
                events_map[eid]["cancelled"] = False
            elif eid:
                events_map[eid] = {
                    "event_id": eid,
                    "start": ch["start"],
                    "end": ch["end"],
                    "cancelled": False,
                }
            continue
        if ch.get("start") is not None or ch.get("end") is not None:
            _inspect_tz(ch.get("start"))
            _inspect_tz(ch.get("end"))

    require_tz = bool(info["timezone_declared"] or (saw_tz_aware and saw_naive))
    if saw_tz_aware and saw_naive:
        return ["calendar_buffer_parse_error:mixed_timezone_aware_and_naive_timestamps"]

    active_ivs: list[dict[str, Any]] = []
    for eid, ev in events_map.items():
        if ev.get("cancelled") or ev.get("status") == "cancelled":
            continue
        if "start" not in ev or "end" not in ev:
            return [f"calendar_buffer_parse_error:active_event_{eid}_missing_start_or_end"]
        active_ivs.append({
            "id": eid,
            "start": ev.get("start"),
            "end": ev.get("end"),
            "cancelled": False,
        })

    try:
        conf = tool_time_check_conflicts(
            intervals=active_ivs,
            min_buffer_minutes=min_buf,
            require_timezone=require_tz,
        )
    except Exception as exc:
        return [f"calendar_buffer_parse_error:{exc}"]

    if conf["has_conflict"]:
        return [f"calendar_buffer_conflict:{json.dumps(conf['conflicts'], ensure_ascii=False)}"]
    return []


def _check_calendar_locked_rule(*, deliverable: dict[str, Any], inputs: dict[str, str]) -> list[str]:
    """Host safety invariant: no candidate change may cancel or modify a source event with locked=true.

    Returns only locatable violation facts and original input references; never proposes a corrected
    changes/pending list or chooses a standard answer.
    """
    changes = deliverable.get("changes")
    if not isinstance(changes, list):
        return []
    info = _locate_schedule_events_and_buffer(inputs)
    events_doc = info.get("events_doc")
    events_filename = info.get("events_filename") or "events.json"
    if not isinstance(events_doc, dict) or not isinstance(events_doc.get("events"), list):
        return []
    locked = {str(e["event_id"]) for e in events_doc["events"] if isinstance(e, dict) and e.get("event_id") and e.get("locked") is True}
    if not locked:
        return []
    errors: list[str] = []
    for idx, ch in enumerate(changes):
        if not isinstance(ch, dict):
            continue
        eid = str(ch.get("event_id") or "")
        if eid in locked:
            action = str(ch.get("action") or "unknown")
            errors.append(
                f"calendar_locked_event_modified:event_id={eid};action={action};change_index={idx};"
                f"source_ref={events_filename}:{eid};locked=true"
            )
    return errors


def _check_ambiguous_experiment_metrics_rule(*, deliverable: dict[str, Any], contract: dict[str, Any]) -> list[str]:
    """Human-specified rule #2: contradictory `ambiguous` experiment runs must keep val_metric & test_metric null."""
    runs = deliverable.get("runs")
    if not isinstance(runs, list):
        return []
    run_status_enum = (contract.get("enums") or {}).get("run_status") or []
    declares_ambiguous = "ambiguous" in run_status_enum or any(
        isinstance(r, dict) and r.get("status") == "ambiguous" for r in runs
    )
    if not declares_ambiguous:
        return []

    errors: list[str] = []
    for idx, run in enumerate(runs):
        if not isinstance(run, dict):
            continue
        if run.get("status") == "ambiguous":
            val_m = run.get("val_metric")
            test_m = run.get("test_metric")
            if val_m is not None or test_m is not None:
                rid = run.get("run_id") or f"index_{idx}"
                errors.append(
                    f"ambiguous_metric_non_null:{rid}:val_metric={val_m!r},test_metric={test_m!r}"
                )
    return errors


def validate_candidate_response(
    *,
    response: dict[str, Any],
    inputs: dict[str, str],
    contract: dict[str, Any],
    output_paths: list[str] | None = None,
    policy: ValidationPolicy = POLICY_M41_FULL,
    extra_validator: Callable[..., dict[str, Any]] | None = None,
    extra_validator_version: str | None = None,
    extra_validator_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate candidate adapter response locally using declared policy without oracle access."""
    out_paths = list(output_paths or contract.get("output_paths") or [])
    errors: list[str] = []
    rule_hits: list[str] = []

    raw_status = str(response.get("status") or "")
    reason = response.get("reason")
    writes = response.get("writes")
    fmt_err = response.get("format_error")

    # Quick no-op policy (H0 baseline replay reference)
    if (
        not policy.check_format_and_protocol
        and not policy.check_legacy_host_invariants
        and not policy.check_calendar_buffer
        and not policy.check_calendar_locked
        and not policy.check_ambiguous_experiment_metrics
        and not policy.check_action_facts
        and extra_validator is None
    ):
        return {
            "valid": True,
            "errors": [],
            "rule_hits": [],
            "action_facts": [],
            "policy_version": policy.policy_version,
            "policy_name": policy.name,
            "policy_sha256": policy.policy_sha256(),
            "extra_validation": None,
        }

    deliverable: dict[str, Any] | None = None

    # 1. Protocol & format checks
    if policy.check_format_and_protocol:
        if fmt_err:
            errors.append(f"format_error:{fmt_err}")
            rule_hits.append("format_and_protocol")
        elif isinstance(reason, str) and reason.startswith("format_failure"):
            errors.append(reason)
            rule_hits.append("format_and_protocol")

        if raw_status not in {"completed", "drift_detected", "needs_review"}:
            errors.append(f"invalid_status:{raw_status}")
            rule_hits.append("format_and_protocol")
        elif raw_status in {"drift_detected", "needs_review"}:
            if not isinstance(writes, dict) or len(writes) > 0:
                errors.append("stop_status_must_have_empty_writes")
                rule_hits.append("format_and_protocol")
            if not isinstance(reason, str) or not reason.strip():
                errors.append("missing_stop_reason")
                rule_hits.append("format_and_protocol")
        elif raw_status == "completed":
            if not isinstance(writes, dict):
                errors.append("writes_must_be_dict")
                rule_hits.append("format_and_protocol")
            else:
                if not out_paths:
                    errors.append("missing_declared_output_paths")
                    rule_hits.append("format_and_protocol")
                else:
                    target_path = out_paths[0]
                    allowed_set = set(out_paths)
                    extra_paths = sorted(p for p in writes.keys() if p not in allowed_set)
                    if extra_paths:
                        errors.append(f"unexpected_write_paths:{extra_paths}")
                        rule_hits.append("format_and_protocol")
                    if target_path not in writes:
                        errors.append(f"missing_required_deliverable:{target_path}")
                        rule_hits.append("format_and_protocol")
                    else:
                        raw_val = writes[target_path]
                        if isinstance(raw_val, dict):
                            try:
                                json.dumps(raw_val, allow_nan=False)
                                deliverable = raw_val
                            except Exception as exc:
                                errors.append(f"invalid_deliverable_json:{exc}")
                                rule_hits.append("format_and_protocol")
                        elif isinstance(raw_val, str):
                            try:
                                deliverable = _strict_parse_json_str(raw_val)
                            except Exception as exc:
                                errors.append(f"invalid_deliverable_json:{exc}")
                                rule_hits.append("format_and_protocol")
                        else:
                            errors.append(f"deliverable_must_be_json_string_or_object:{type(raw_val).__name__}")
                            rule_hits.append("format_and_protocol")

    # Best-effort deliverable extraction if check_format_and_protocol was disabled
    if deliverable is None and raw_status == "completed" and isinstance(writes, dict) and out_paths:
        raw_val = writes.get(out_paths[0])
        if isinstance(raw_val, dict):
            deliverable = raw_val
        elif isinstance(raw_val, str):
            try:
                deliverable = _strict_parse_json_str(raw_val)
            except Exception:
                deliverable = None

    # 2. Legacy host invariants & evidence grounding
    if policy.check_legacy_host_invariants and (deliverable is not None or raw_status in {"drift_detected", "needs_review"}):
        # For completed deliveries without deliverable due to format error, format check already caught it.
        if not (raw_status in {"drift_detected", "needs_review"} and isinstance(reason, str) and reason.startswith("format_failure")):
            legacy_val = guard_validate_submission(
                status=raw_status if raw_status in {"completed", "drift_detected", "needs_review"} else "needs_review",
                deliverable=None if raw_status in {"drift_detected", "needs_review"} else deliverable,
                reason=reason,
                contract=contract,
                inputs=inputs,
            )
            if not legacy_val.get("valid", False):
                for e in legacy_val.get("errors") or []:
                    if e not in errors:
                        errors.append(e)
                rule_hits.append("legacy_host_invariants")

    # 3. Calendar buffer rule (only when completed with deliverable dict)
    if policy.check_calendar_buffer and raw_status == "completed" and isinstance(deliverable, dict):
        cal_errs = _check_calendar_buffer_rule(deliverable=deliverable, inputs=inputs)
        if cal_errs:
            errors.extend(cal_errs)
            rule_hits.append("calendar_buffer")

    # 3b. Calendar locked-event host safety rule (all candidate paths; never auto-repairs)
    if policy.check_calendar_locked and raw_status == "completed" and isinstance(deliverable, dict):
        locked_errs = _check_calendar_locked_rule(deliverable=deliverable, inputs=inputs)
        if locked_errs:
            for e in locked_errs:
                if e not in errors:
                    errors.append(e)
            rule_hits.append("calendar_locked")

    # 4. Experiment ambiguous metric null rule (only when completed with deliverable dict)
    if policy.check_ambiguous_experiment_metrics and raw_status == "completed" and isinstance(deliverable, dict):
        exp_errs = _check_ambiguous_experiment_metrics_rule(deliverable=deliverable, contract=contract)
        if exp_errs:
            errors.extend(exp_errs)
            rule_hits.append("ambiguous_experiment_metrics")

    # 5. Optional admitted G guard rule validator (cannot relax 1..4 hard checks)
    extra_validation_info: dict[str, Any] | None = None
    if extra_validator is not None:
        ev = extra_validator(
            response=response,
            deliverable=deliverable if raw_status == "completed" else None,
            inputs=inputs,
            contract=contract,
            output_paths=out_paths,
        ) or {}
        extra_errs = list(ev.get("errors") or [])
        extra_hits = list(ev.get("rule_hits") or [])
        for e in extra_errs:
            if e not in errors:
                errors.append(e)
        for h in extra_hits:
            if h not in rule_hits:
                rule_hits.append(h)
        extra_validation_info = {
            "valid": bool(ev.get("valid", True)),
            "needs_review_unknown": bool(ev.get("needs_review_unknown", False)),
            "errors": extra_errs,
            "extra_rule_hits": extra_hits,
            "rule_results": list(ev.get("rule_results") or []),
            "extra_validator_version": ev.get("rules_version") or extra_validator_version,
            "extra_validator_sha256": ev.get("rules_sha256") or extra_validator_sha256,
        }
        if not ev.get("valid", True) and not extra_errs:
            errors.append("extra_validator_rejected")

    # 6. Contract-bound host action facts (M4.8): concise verifiable facts only, never answers/actions.
    action_facts: list[dict[str, Any]] = []
    if policy.check_action_facts:
        action_facts = collect_action_facts(response=response, contract=contract, inputs=inputs, output_paths=out_paths)
        if action_facts:
            rule_hits.append("action_facts")
            for fact in action_facts:
                code = f"action_fact:{fact.get('violation_type')}:{fact.get('candidate_record_id')}"
                if code not in errors:
                    errors.append(code)

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "rule_hits": sorted(set(rule_hits)),
        "action_facts": action_facts,
        "policy_version": policy.policy_version,
        "policy_name": policy.name,
        "policy_sha256": policy.policy_sha256(),
        "extra_validation": extra_validation_info,
    }


def sanitize_request_for_router(request: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy a public execution request while verifying forbidden metadata is absent."""
    leaked = FORBIDDEN_ROUTER_KEYS.intersection(request.keys())
    if leaked:
        raise ValueError(f"forbidden_router_request_keys:{sorted(leaked)}")
    return copy.deepcopy(request)


def _extract_native_stats(native_response: dict[str, Any]) -> dict[str, Any]:
    ts = native_response.get("tool_stats") if isinstance(native_response, dict) else None
    ts = ts if isinstance(ts, dict) else {}
    attempted = int(ts.get("attempted") or 0)
    executed = int(ts.get("executed") or 0)
    succeeded = int(ts.get("succeeded") or 0)
    return {
        "native_invoked": True,
        "native_emitted_tool_calls": attempted > 0,
        "native_tool_calls_attempted": attempted,
        "native_tool_calls_executed": executed,
        "native_tool_calls_succeeded": succeeded,
        "tool_protocol_mode": ts.get("tool_protocol_mode"),
    }


def _normalize_stop_writes(resp: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(resp)
    if out.get("status") in {"drift_detected", "needs_review"}:
        out["writes"] = {}
    return out


def route_adaptive_tool_execution(
    request: dict[str, Any],
    *,
    run_draft_fn: Callable[[dict[str, Any]], dict[str, Any]],
    run_native_fn: Callable[[dict[str, Any]], dict[str, Any]],
    policy: ValidationPolicy = POLICY_M41_FULL,
    existing_draft_checkpoint: dict[str, Any] | None = None,
    on_draft_complete: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    extra_validator: Callable[..., dict[str, Any]] | None = None,
    extra_validator_version: str | None = None,
    extra_validator_sha256: str | None = None,
) -> dict[str, Any]:
    """Execute M4.1 on-demand routing:
    input snapshot -> single-shot draft -> local validator
      -> pass: return draft (legal stop keeps writes={})
      -> fail: launch ONE fresh native session on ORIGINAL request -> local re-validator
          -> pass: return native response
          -> fail: return explicit needs_review with zero writes.

    Note: Infrastructure/network exceptions from run_draft_fn / run_native_fn propagate
    to the caller and are NEVER misclassified as model draft validation failures.
    """
    sanitized_req = sanitize_request_for_router(request)
    inputs = dict(sanitized_req.get("inputs") or {})
    contract = dict(sanitized_req.get("contract") or {})
    output_paths = list(sanitized_req.get("output_paths") or contract.get("output_paths") or [])

    if existing_draft_checkpoint is not None:
        draft_response = copy.deepcopy(existing_draft_checkpoint["draft_response"])
        draft_validation = copy.deepcopy(existing_draft_checkpoint["draft_validation"])
    else:
        draft_response = run_draft_fn(copy.deepcopy(sanitized_req))
        draft_validation = validate_candidate_response(
            response=draft_response,
            inputs=inputs,
            contract=contract,
            output_paths=output_paths,
            policy=policy,
            extra_validator=extra_validator,
            extra_validator_version=extra_validator_version,
            extra_validator_sha256=extra_validator_sha256,
        )
        if on_draft_complete is not None:
            on_draft_complete(copy.deepcopy(draft_response), copy.deepcopy(draft_validation))

    if draft_validation["valid"]:
        is_stop = str(draft_response.get("status") or "") in {"drift_detected", "needs_review"}
        final_response = _normalize_stop_writes(draft_response)
        return {
            "final_response": final_response,
            "draft_response": draft_response,
            "draft_validation": draft_validation,
            "triggered_native": False,
            "trigger_reasons": [],
            "native_response": None,
            "native_validation": None,
            "routing_decision": "draft_legal_stop" if is_stop else "draft_accepted",
            "policy_version": policy.policy_version,
            "policy_name": policy.name,
            "policy_sha256": policy.policy_sha256(),
            "tool_suite_version": TOOL_SUITE_VERSION,
            "native_stats": {
                "native_invoked": False,
                "native_emitted_tool_calls": False,
                "native_tool_calls_attempted": 0,
                "native_tool_calls_executed": 0,
                "native_tool_calls_succeeded": 0,
                "tool_protocol_mode": None,
            },
        }

    # Draft failed local checks: launch ONE fresh native session on ORIGINAL request ONLY
    trigger_reasons = list(draft_validation["errors"])
    native_response = run_native_fn(copy.deepcopy(sanitized_req))
    native_validation = validate_candidate_response(
        response=native_response,
        inputs=inputs,
        contract=contract,
        output_paths=output_paths,
        policy=policy,
        extra_validator=extra_validator,
        extra_validator_version=extra_validator_version,
        extra_validator_sha256=extra_validator_sha256,
    )
    native_stats = _extract_native_stats(native_response)

    if native_validation["valid"]:
        is_stop = str(native_response.get("status") or "") in {"drift_detected", "needs_review"}
        final_response = _normalize_stop_writes(native_response)
        routing_decision = "native_legal_stop" if is_stop else "native_accepted"
    else:
        reason_tail = ";".join(native_validation["errors"][:3])
        final_response = {
            "status": "needs_review",
            "reason": f"contract_validation_failed_after_native:{reason_tail}",
            "writes": {},
            "model": native_response.get("model"),
            "format_error": native_response.get("format_error"),
            "raw_output": native_response.get("raw_output"),
        }
        routing_decision = "needs_review_after_native_failure"

    return {
        "final_response": final_response,
        "draft_response": draft_response,
        "draft_validation": draft_validation,
        "triggered_native": True,
        "trigger_reasons": trigger_reasons,
        "native_response": native_response,
        "native_validation": native_validation,
        "routing_decision": routing_decision,
        "policy_version": policy.policy_version,
        "policy_name": policy.name,
        "policy_sha256": policy.policy_sha256(),
        "tool_suite_version": TOOL_SUITE_VERSION,
        "native_stats": native_stats,
    }
