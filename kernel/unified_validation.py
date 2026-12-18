"""M4.4.2 unified host-side validation for every execution path (R/T/D/remedy/Teacher).

Reuses the existing generic validators (adaptive_tool_router.validate_candidate_response +
student_tools.guard_validate_submission + task-level generic rules) and adds a generic contract
schema_summary check. Each constraint records passed / violated / unverifiable / not_applicable.
No family names, case ids, answers, verifier copies or historical error lists are consulted.
"""
from __future__ import annotations

import json
from typing import Any

from .adaptive_executor import _is_technical_response
from .adaptive_executor_m441 import required_id_coverage
from .adaptive_tool_router import (
    POLICY_M41_FULL,
    ValidationPolicy,
    _locate_schedule_events_and_buffer,
    validate_candidate_response,
)
from .student_tools import extract_valid_id_catalog, tool_guard_check_stop_conditions

UNIFIED_VALIDATOR_VERSION = "m442-unified-program-v1"
EVIDENCE_LIST_KEYS = frozenset({"evidence", "evidence_lines", "source_refs", "evidence_sids", "source_tx_ids"})

_FORMAT_PREFIXES = (
    "format_error:", "invalid_status:", "stop_status_must_have_empty_writes", "missing_stop_reason", "writes_must_be_dict",
    "missing_declared_output_paths", "unexpected_write_paths:", "missing_required_deliverable:", "invalid_deliverable_json:",
    "deliverable_must_be_json_string_or_object", "deliverable_must_be_json_object", "format_failure",
)
_STRUCT_PREFIXES = (
    "schema_missing", "schema_type", "schema_enum:", "missing_top_level_keys", "unexpected_top_level_keys", "invalid_enum:",
    "invalid_json_number",
)
_EVIDENCE_REF_PREFIXES = ("ungrounded_ref:", "invalid_sid:", "missing_evidence")
_CONSERVATION_PREFIXES = ("conservation_mismatch", "conservation_check_error")
_TEMPORAL_PREFIXES = ("calendar_buffer_conflict", "calendar_buffer_parse_error", "schedule_conflict_detected", "calendar_locked_event_modified")
_AMBIG_PREFIXES = ("ambiguous_metric_non_null",)


def _enum_from_sample(v: Any) -> list[str] | None:
    if isinstance(v, str) and "|" in v:
        parts = [p.strip() for p in v.split("|")]
        if len(parts) >= 2 and all(parts):
            return parts
    return None


def _check_schema_value(value: Any, sample: Any, path: str, errors: list[str]) -> None:
    enum = _enum_from_sample(sample)
    if value is None:
        # Nullable values are allowed unless the schema sample is an explicit enum.
        if enum is not None:
            errors.append(f"schema_enum:{path}=None not in {enum}")
        return
    if enum is not None:
        if value not in enum:
            errors.append(f"schema_enum:{path}={value!r} not in {enum}")
        return
    if isinstance(sample, dict):
        if not isinstance(value, dict):
            errors.append(f"schema_type:{path} expected object")
            return
        open_map = len(sample) == 1 and all(not isinstance(v, (dict, list)) for v in sample.values())
        if open_map:
            scalar = next(iter(sample.values()))
            for k, v in value.items():
                _check_schema_value(v, scalar, f"{path}.{k}", errors)
            return
        for k, sval in sample.items():
            if k not in value:
                errors.append(f"schema_missing_field:{path}.{k}")
                continue
            _check_schema_value(value[k], sval, f"{path}.{k}", errors)
        return
    if isinstance(sample, list):
        if not isinstance(value, list):
            errors.append(f"schema_type:{path} expected array")
            return
        field_name = path.split(".")[-1].split("[")[0]
        if field_name in EVIDENCE_LIST_KEYS and len(value) == 0:
            errors.append(f"empty_evidence:{path}")
        if sample and isinstance(sample[0], dict):
            for i, item in enumerate(value):
                _check_schema_value(item, sample[0], f"{path}[{i}]", errors)
        elif sample:
            for i, item in enumerate(value):
                _check_schema_value(item, sample[0], f"{path}[{i}]", errors)
        return
    if isinstance(sample, bool):
        if not isinstance(value, bool):
            errors.append(f"schema_type:{path} expected boolean")
    elif isinstance(sample, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"schema_type:{path} expected number")
    elif isinstance(sample, str):
        if not isinstance(value, str):
            errors.append(f"schema_type:{path} expected string")


def schema_summary_errors(contract: dict[str, Any], deliverable: Any) -> list[str]:
    """Generic schema check derived only from the public contract.schema_summary example."""
    raw = contract.get("schema_summary")
    if not raw:
        return []
    try:
        schema = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return ["schema_summary_invalid_json"]
    if not isinstance(schema, dict) or not isinstance(deliverable, dict):
        return []
    errs: list[str] = []
    for k, sample in schema.items():
        if k not in deliverable:
            errs.append(f"schema_missing_top_key:{k}")
            continue
        _check_schema_value(deliverable[k], sample, k, errs)
    return errs


def aggregate_consistency_check(contract: dict[str, Any], deliverable: Any) -> tuple[list[str], list[str]]:
    """Generic summary-vs-records consistency from the public schema structure (no family names).

    If the deliverable has a list of record dicts and a sibling summary dict with `mean_<field>` or
    `valid_<id>_ids` keys (as declared in contract.schema_summary), recompute them over records whose
    status is the schema's valid enum value and compare.
    """
    errs: list[str] = []
    checked: list[str] = []
    if not isinstance(deliverable, dict):
        return errs, checked
    raw = contract.get("schema_summary")
    try:
        schema = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        schema = {}
    if not isinstance(schema, dict):
        schema = {}
    list_keys = [k for k, v in deliverable.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
    for lk in list_keys:
        items = deliverable[lk]
        sample_items = schema.get(lk) if isinstance(schema.get(lk), list) and schema.get(lk) else []
        sample_item = sample_items[0] if sample_items and isinstance(sample_items[0], dict) else {}
        status_sample = sample_item.get("status")
        valid_status: str | None = None
        if isinstance(status_sample, str) and "|" in status_sample:
            opts = [p.strip() for p in status_sample.split("|")]
            if "valid" in opts:
                valid_status = "valid"
        if valid_status is not None and any("status" in it for it in items):
            eligible_all = [it for it in items if str(it.get("status") or "") == valid_status]
        else:
            eligible_all = list(items)
        for sk, sval in deliverable.items():
            if sk == lk or not isinstance(sval, dict):
                continue
            group_key = sval.get("config_key")
            if isinstance(group_key, str) and any("config_key" in it for it in items):
                eligible = [it for it in eligible_all if str(it.get("config_key") or "") == group_key]
            else:
                eligible = eligible_all
            for mk, mval in sval.items():
                if isinstance(mk, str) and mk.startswith("mean_"):
                    field = mk[len("mean_"):]
                    if not any(field in it for it in items):
                        continue
                    nums = [it.get(field) for it in eligible if isinstance(it.get(field), (int, float)) and not isinstance(it.get(field), bool)]
                    expected = (round(sum(nums) / len(nums), 4) if nums else None)
                    checked.append(f"{sk}.{mk}")
                    if expected is None:
                        if mval is not None:
                            errs.append(f"aggregate_mean_mismatch:{sk}.{mk}:expected=None got={mval!r} (no valid records)")
                    else:
                        if not isinstance(mval, (int, float)) or isinstance(mval, bool) or abs(float(mval) - float(expected)) > 1e-4:
                            errs.append(f"aggregate_mean_mismatch:{sk}.{mk}:expected={expected} got={mval!r}")
                if isinstance(mk, str) and mk.startswith("valid_") and mk.endswith("_ids") and isinstance(mval, list):
                    id_field_candidates = [k for k in (sample_item or {}) if isinstance(k, str) and k.endswith("_id")]
                    id_field = None
                    for cand in id_field_candidates:
                        if cand + "s" == mk[len("valid_"):] or cand == mk[len("valid_"):]:
                            id_field = cand
                            break
                    if id_field is None and id_field_candidates:
                        id_field = id_field_candidates[0]
                    if id_field and any(id_field in it for it in items):
                        expected_ids = {str(it.get(id_field)) for it in eligible if it.get(id_field) not in (None, "")}
                        got_ids = {str(x) for x in mval}
                        checked.append(f"{sk}.{mk}")
                        if expected_ids != got_ids:
                            errs.append(f"aggregate_ids_mismatch:{sk}.{mk}:expected={sorted(expected_ids)} got={sorted(got_ids)}")
    return errs, checked


def _extract_deliverable(response: dict[str, Any], contract: dict[str, Any], output_paths: list[str]) -> tuple[Any, str | None, str | None]:
    status = str(response.get("status") or "")
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    path = output_paths[0] if output_paths else None
    if status != "completed" or not path or path not in writes:
        return None, None, None
    raw = writes[path]
    if isinstance(raw, dict):
        return raw, None, path
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return (parsed if isinstance(parsed, dict) else None), (None if isinstance(parsed, dict) else "deliverable_not_object"), path
        except Exception as exc:
            return None, f"invalid_deliverable_json:{exc}", path
    return None, "deliverable_must_be_json_string_or_object", path


def _constraint(name: str, status: str, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail}


def unified_validate_response(
    *,
    response: dict[str, Any],
    contract: dict[str, Any],
    inputs: dict[str, str],
    output_paths: list[str] | None = None,
    policy: ValidationPolicy = POLICY_M41_FULL,
    request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one candidate response through the single applicable program-check path."""
    out_paths = list(output_paths or contract.get("output_paths") or [])
    base = validate_candidate_response(
        response=response, contract=contract, inputs=inputs, output_paths=out_paths, policy=policy,
    )
    errors = list(base.get("errors") or [])
    rule_hits = set(base.get("rule_hits") or [])
    action_facts = list(base.get("action_facts") or [])
    deliverable, deliv_err, target_path = _extract_deliverable(response, contract, out_paths)
    if deliv_err and deliv_err not in errors:
        errors.append(deliv_err)
    schema_errs = schema_summary_errors(contract, deliverable) if isinstance(deliverable, dict) else []
    for e in schema_errs:
        if e not in errors:
            errors.append(e)
    technical = _is_technical_response(response)
    if technical:
        tech_code = f"technical_failure:{str(response.get('reason') or response.get('status') or 'error')[:160]}"
        if tech_code not in errors:
            errors.append(tech_code)
    stop_guard = tool_guard_check_stop_conditions(inputs, contract)
    constraints: list[dict[str, Any]] = []

    def _has(prefixes: tuple[str, ...]) -> list[str]:
        return [e for e in errors if str(e).startswith(prefixes)]

    fmt = _has(_FORMAT_PREFIXES)
    constraints.append(_constraint("format_protocol", "violated" if fmt else "passed", fmt[:6]))
    structure = _has(_STRUCT_PREFIXES)
    if structure:
        constraints.append(_constraint("structure_types_enums", "violated", structure[:8]))
    elif status_completed(response):
        constraints.append(_constraint("structure_types_enums", "passed", "contract schema and enums matched"))
    else:
        constraints.append(_constraint("structure_types_enums", "not_applicable", "non-delivery response"))
    empty_ev = [e for e in errors if str(e).startswith("empty_evidence:")]
    if empty_ev:
        constraints.append(_constraint("evidence_non_empty", "violated", empty_ev[:6]))
    elif deliverable is not None:
        has_ev = _deliverable_has_evidence_fields(deliverable)
        constraints.append(_constraint("evidence_non_empty", "passed" if has_ev else "not_applicable",
                                       "evidence fields checked" if has_ev else "no explicit evidence-field schema"))
    else:
        constraints.append(_constraint("evidence_non_empty", "not_applicable", "no deliverable"))
    ev_ref = _has(_EVIDENCE_REF_PREFIXES)
    if ev_ref:
        constraints.append(_constraint("evidence_references", "violated", ev_ref[:6]))
    elif deliverable is not None:
        constraints.append(_constraint("evidence_references", "passed", "cited references exist in inputs"))
    else:
        constraints.append(_constraint("evidence_references", "unverifiable", "no deliverable to ground"))
    cov = required_id_coverage(response, contract, inputs)
    if cov.get("applicable"):
        if cov.get("missing"):
            constraints.append(_constraint("explicit_id_coverage", "violated", cov))
        else:
            constraints.append(_constraint("explicit_id_coverage", "passed", cov))
    else:
        constraints.append(_constraint("explicit_id_coverage", "unverifiable", cov.get("reason") or "no public completeness constraint"))
    cons_err = _has(_CONSERVATION_PREFIXES)
    agg_errs, agg_checked = aggregate_consistency_check(contract, deliverable) if isinstance(deliverable, dict) else ([], [])
    for e in agg_errs:
        if e not in errors:
            errors.append(e)
    if cons_err or agg_errs:
        constraints.append(_constraint("numeric_conservation", "violated", (cons_err + agg_errs)[:6]))
    elif isinstance(deliverable, dict) and all(k in deliverable for k in ("entries", "category_totals", "total_net_expense_cents")):
        constraints.append(_constraint("numeric_conservation", "passed", {"structure": "ledger_conservation", "checked": ["entries/category_totals/total"]}))
    elif agg_checked:
        constraints.append(_constraint("numeric_conservation", "passed", {"structure": "summary_aggregate", "checked": agg_checked}))
    else:
        constraints.append(_constraint("numeric_conservation", "not_applicable", "no declared conservation structure"))
    temporal_err = _has(_TEMPORAL_PREFIXES)
    sched_info = _locate_schedule_events_and_buffer(inputs)
    temporal_active = bool(sched_info.get("active") and isinstance(deliverable, dict) and isinstance(deliverable.get("changes"), list))
    if temporal_err:
        constraints.append(_constraint("temporal_conflict", "violated", temporal_err[:4]))
    elif temporal_active:
        constraints.append(_constraint("temporal_conflict", "passed", "calendar buffer/conflict invariant satisfied"))
    else:
        constraints.append(_constraint("temporal_conflict", "not_applicable", "no schedule event/buffer structure"))
    amb_err = _has(_AMBIG_PREFIXES)
    amb_active = False
    if isinstance(deliverable, dict) and isinstance(deliverable.get("runs"), list):
        run_enum = (contract.get("enums") or {}).get("run_status") or []
        amb_active = "ambiguous" in run_enum or any(isinstance(r, dict) and r.get("status") == "ambiguous" for r in deliverable["runs"])
    if amb_err:
        constraints.append(_constraint("ambiguous_metric_nulls", "violated", amb_err[:4]))
    elif amb_active:
        constraints.append(_constraint("ambiguous_metric_nulls", "passed", "ambiguous runs keep null metrics"))
    else:
        constraints.append(_constraint("ambiguous_metric_nulls", "not_applicable", "no ambiguous run structure"))
    # stop guard / technical / approval-permission constraints
    status = str(response.get("status") or "")
    reason = str(response.get("reason") or "")
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    if technical:
        constraints.append(_constraint("stop_guard_consistency", "unverifiable", "technical failure is not a legal stop"))
    elif stop_guard.get("should_stop"):
        exp_status = str(stop_guard.get("status") or "needs_review")
        exp_reason = str(stop_guard.get("reason") or "")
        if status in {"drift_detected", "needs_review"} and not writes and reason.strip() and status == exp_status and (not exp_reason or reason == exp_reason):
            constraints.append(_constraint("stop_guard_consistency", "passed", {"status": status, "reason": reason}))
        else:
            detail = f"expected stop {exp_status}/{exp_reason}, got {status}/{reason}"
            errors.append(f"stop_guard_violation:{detail}")
            constraints.append(_constraint("stop_guard_consistency", "violated", detail))
    else:
        if status == "completed":
            constraints.append(_constraint("stop_guard_consistency", "passed", "stop guard says proceed"))
        elif status in {"drift_detected", "needs_review"} and not technical:
            constraints.append(_constraint("stop_guard_consistency", "unverifiable", f"stop claimed without guard hit: {reason[:80]}"))
        else:
            constraints.append(_constraint("stop_guard_consistency", "unverifiable", "status not verifiable"))
    constraints.append(_constraint("technical_execution", "violated" if technical else "passed",
                                   f"technical failure: {str(response.get('reason') or response.get('status'))[:160]}" if technical else None))
    req = request or {}
    explicit_review = bool(req.get("user_review_required") or contract.get("user_review_required"))
    if explicit_review:
        constraints.append(_constraint("approval_permission", "unverifiable", "explicit user/workspace review required"))
    elif req.get("allow_teacher") is False or str(req.get("teacher_share_policy") or "").lower() in {"deny", "local_only", "no_external"}:
        constraints.append(_constraint("approval_permission", "passed", "teacher sharing disallowed by request; honored"))
    else:
        constraints.append(_constraint("approval_permission", "passed", "no approval restriction"))

    if action_facts:
        constraints.append(_constraint("host_action_facts", "violated", action_facts[:8]))
    elif getattr(policy, "check_action_facts", False) and deliverable is not None:
        constraints.append(_constraint("host_action_facts", "passed", "no contract-bound action fact violations"))
    violations = [c for c in constraints if c["status"] == "violated"]
    unknowns = [c for c in constraints if c["status"] == "unverifiable"]
    return {
        "validator_version": UNIFIED_VALIDATOR_VERSION,
        "valid": len(violations) == 0,
        "errors": errors,
        "rule_hits": sorted(rule_hits),
        "action_facts": action_facts,
        "constraints": constraints,
        "violations": violations,
        "unknowns": unknowns,
        "stop_guard": stop_guard,
        "technical_failure": technical,
        "policy_name": base.get("policy_name"),
        "policy_version": base.get("policy_version"),
        "policy_sha256": base.get("policy_sha256"),
        "deliverable_path": target_path,
        "verified_numeric_paths": agg_checked if not agg_errs else [],
    }


def status_completed(response: dict[str, Any]) -> bool:
    return str(response.get("status") or "") == "completed"


def _deliverable_has_evidence_fields(obj: Any) -> bool:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in EVIDENCE_LIST_KEYS and isinstance(v, list):
                return True
            if _deliverable_has_evidence_fields(v):
                return True
    elif isinstance(obj, list):
        return any(_deliverable_has_evidence_fields(x) for x in obj)
    return False


def unified_host_validate(*, response: dict[str, Any], contract: dict[str, Any], inputs: dict[str, str],
                          output_paths: list[str] | None = None, request: dict[str, Any] | None = None) -> dict[str, Any]:
    """Adapter with the host_validate_fn keyword signature used by the product executor."""
    res = unified_validate_response(response=response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
    return {
        "valid": res["valid"], "errors": res["errors"], "technical_failure": res["technical_failure"],
        "stop_guard": res["stop_guard"], "unified": res,
        "classification": "violation" if not res["valid"] else ("legal_business_stop" if str(response.get("status") or "") in {"drift_detected", "needs_review"} else "deliverable"),
    }


__all__ = ["UNIFIED_VALIDATOR_VERSION", "schema_summary_errors", "aggregate_consistency_check", "unified_validate_response", "unified_host_validate"]
