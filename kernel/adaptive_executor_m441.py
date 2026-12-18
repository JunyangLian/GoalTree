"""M4.4.1 product logic: frozen method + request-level dynamic review/escalation + one targeted same-Student remedy.

Keeps user/workspace-required review and permission restrictions separate from the Teacher's risk hint. All review
signals are computed from runtime-observable evidence before independent scoring (never case ids, family names,
answers, scores or historical error lists).
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Callable

from .adaptive_executor import (
    M44_BUDGET,
    M44_METHODS,
    M44_PROTOCOL,
    _host_validate_response,
    _is_technical_response,
    m44_adjudicate,
    m44_proficiency,
    m44_render_example_rubric,
    m44_sha256,
    m44_teacher_suggestion,
    m44_train_error_summary,
)
from .adaptive_teacher import check_paired_train_evidence, decide_t_admission
from .teaching_assets import TeachingPackage, render_short_teaching_package

M441_PROTOCOL = "m44.1-adaptive-replay-v1"
M441_SIGNALS: tuple[str, ...] = (
    "user_review_required", "host_check_failure", "mandatory_stop_missed", "evidence_untraceable",
    "required_id_coverage_incomplete", "conservation_mismatch", "unverified_stop_reason",
    "format_failure", "technical_failure", "explicit_incapacity", "budget_exhausted",
)


def _iter_record_lists(inputs: dict[str, str]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Extract parsed record lists from JSON/JSONL inputs without any family-specific rules."""
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for fn, content in sorted(inputs.items()):
        txt = str(content or "")
        if fn.endswith(".jsonl"):
            rows: list[dict[str, Any]] = []
            try:
                for line in txt.splitlines():
                    if line.strip():
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            rows.append(obj)
            except Exception:
                rows = []
            if rows:
                out.append((fn, rows))
        elif fn.endswith(".json"):
            try:
                doc = json.loads(txt)
            except Exception:
                continue
            if isinstance(doc, list) and doc and all(isinstance(x, dict) for x in doc):
                out.append((fn, doc))
            elif isinstance(doc, dict):
                for val in doc.values():
                    if isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
                        out.append((fn, val))
    return out


def required_id_coverage(response: dict[str, Any], contract: dict[str, Any], inputs: dict[str, str]) -> dict[str, Any]:
    """Generic ID coverage ONLY when a public constraint proves completeness (contract declares required coverage /
    required ID fields). A mere single input list is not proof: correct deliverables may filter records. Never uses
    family names or answers."""
    declared_fields = [str(x) for x in (contract.get("required_id_fields") or [])]
    declared = bool(contract.get("required_id_coverage") or declared_fields)
    if not declared:
        return {"applicable": False, "reason": "no_public_completeness_constraint", "missing": []}
    lists = _iter_record_lists(inputs)
    if len(lists) != 1:
        return {"applicable": False, "reason": "multiple_or_no_record_lists", "missing": []}
    fn, records = lists[0]
    id_fields = sorted({k for k in records[0] if isinstance(k, str) and (k.endswith("_id") or k == "id") and all(r.get(k) not in (None, "") for r in records)})
    if declared_fields:
        id_fields = [f for f in id_fields if f in set(declared_fields)] or declared_fields
        if not all(all(r.get(f) not in (None, "") for r in records) for f in id_fields):
            return {"applicable": False, "reason": "declared_id_field_missing_in_input", "missing": []}
    if not id_fields:
        return {"applicable": False, "reason": "no_primary_id_field", "missing": []}
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    out_paths = list(contract.get("output_paths") or [])
    if not out_paths or out_paths[0] not in writes:
        return {"applicable": False, "reason": "no_deliverable", "missing": []}
    try:
        deliverable = json.loads(writes[out_paths[0]])
    except Exception:
        return {"applicable": False, "reason": "deliverable_not_json", "missing": []}
    if not isinstance(deliverable, dict):
        return {"applicable": False, "reason": "deliverable_not_object", "missing": []}
    for field in id_fields:
        for val in deliverable.values():
            if isinstance(val, list) and val and all(isinstance(x, dict) and x.get(field) not in (None, "") for x in val):
                required = {str(r.get(field)) for r in records}
                got = {str(x.get(field)) for x in val}
                missing = sorted(required - got)
                return {"applicable": True, "source_file": fn, "id_field": field, "required": len(required),
                        "covered": len(required & got), "missing": missing[:20], "extra": sorted(got - required)[:20]}
    return {"applicable": False, "reason": "no_matching_deliverable_id_list", "missing": []}


def m441_request_signals(*, response: dict[str, Any], host_validation: dict[str, Any], policy: dict[str, Any],
                         request: dict[str, Any], contract: dict[str, Any], inputs: dict[str, str]) -> dict[str, Any]:
    """Request-level observable signals only (no case ids, family names, answers, scores or history error lists)."""
    from .student_tools import tool_guard_check_stop_conditions

    status = str(response.get("status") or "")
    reason = str(response.get("reason") or "")
    low_reason = reason.lower()
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    errors = [str(e) for e in (host_validation.get("errors") or [])]
    technical = _is_technical_response(response) or bool(host_validation.get("technical_failure"))
    stop_guard = host_validation.get("stop_guard") or tool_guard_check_stop_conditions(inputs, contract)
    should_stop = bool(stop_guard.get("should_stop"))
    esc = policy.get("escalation") or {}
    user_review = bool(esc.get("user_required_review")) or bool(request.get("user_review_required")) or bool(contract.get("user_review_required"))
    perms = list(esc.get("permission_restrictions") or []) + list(request.get("permission_restrictions") or [])
    signals: list[str] = []

    def _add(sig: str) -> None:
        if sig not in signals:
            signals.append(sig)

    if user_review:
        _add("user_review_required")
    if technical:
        _add("technical_failure")
        if low_reason.startswith("token_budget") or bool(response.get("budget_exhausted")):
            _add("budget_exhausted")
    legal_stop = False
    if status in {"drift_detected", "needs_review"} and isinstance(response.get("writes"), dict) and not writes and reason.strip() and not technical:
        if should_stop:
            legal_stop = True
        else:
            _add("unverified_stop_reason")
            if status == "needs_review":
                _add("explicit_incapacity")
    if should_stop and status == "completed":
        _add("mandatory_stop_missed")
    host_valid = bool(host_validation.get("valid"))
    if not host_valid and not technical:
        _add("host_check_failure")
    if any(("ungrounded_ref" in e or "invalid_sid" in e or "evidence" in e) for e in errors):
        _add("evidence_untraceable")
    if any(("conservation" in e or "schedule_conflict" in e) for e in errors):
        _add("conservation_mismatch")
    if response.get("format_error") or any(
        e.startswith(("invalid_deliverable_json", "missing_completed_deliverable", "invalid_status", "stop_status_must_have_empty"))
        for e in errors
    ):
        _add("format_failure")
    coverage = {"applicable": False, "missing": [], "reason": "not_checked"}
    if status == "completed" and not technical:
        coverage = required_id_coverage(response, contract, inputs)
        if coverage.get("applicable") and coverage.get("missing"):
            _add("required_id_coverage_incomplete")
    if status not in {"completed", "needs_review", "drift_detected"} and not technical:
        _add("format_failure")
    quality_signals = [s for s in signals if s not in {"user_review_required", "explicit_incapacity"}]
    if technical:
        classification = "technical_failure"
    elif legal_stop and not any(s in signals for s in ("host_check_failure", "evidence_untraceable", "conservation_mismatch")):
        classification = "legal_business_stop"
    elif status == "completed" and host_valid and not quality_signals:
        classification = "deliverable"
    elif status == "completed" and not host_valid:
        classification = "contract_mismatch"
    elif status == "completed":
        classification = "deliverable"
    else:
        classification = "unverified_risk"
    format_valid = bool(
        not technical and status in {"completed", "needs_review", "drift_detected"} and isinstance(response.get("writes"), dict)
        and "format_failure" not in signals
    )
    return {
        "classification": classification, "format_valid": format_valid, "technical_failure": technical,
        "legal_business_stop": bool(legal_stop and not technical), "deliverable": classification == "deliverable",
        "signals": signals, "host_valid": host_valid, "host_errors": errors,
        "stop_guard": stop_guard, "mandatory_stop": should_stop,
        "coverage": coverage,
        "hard_constraints": {
            "user_required_review": user_review,
            "user_required_review_source": "policy" if esc.get("user_required_review") else ("request" if request.get("user_review_required") else ("contract" if contract.get("user_review_required") else None)),
            "permission_restrictions": perms,
        },
        "teacher_risk_hint": bool(esc.get("teacher_risk_hint")),
        "teacher_risk_hint_source": esc.get("teacher_risk_hint_source"),
        "budget_state": {"reason": reason if low_reason.startswith("token_budget") else None,
                         "exhausted": bool(response.get("budget_exhausted") or low_reason.startswith("token_budget"))},
    }


def decide_same_student_remedy(*, info: dict[str, Any], student_result: dict[str, Any], policy: dict[str, Any],
                               remedies_used: int, attempted_signatures: list[str] | None = None) -> dict[str, Any]:
    """One targeted same-Student retry only when locatable and useful; never on exhausted budget / duplicate / prior remedy."""
    budget = policy.get("budget") or {}
    max_remedies = int(budget.get("same_student_remedies", M44_BUDGET["same_student_remedies"]))
    attempted = list(attempted_signatures or [])
    out: dict[str, Any] = {"allowed": False, "reason_code": None, "target_errors": [], "missing_items": [],
                           "signature": None, "attempted_signatures": attempted, "max_remedies": max_remedies,
                           "pre_classification": info.get("classification")}
    if info["classification"] in {"deliverable", "legal_business_stop"}:
        out["reason_code"] = "already_deliverable_or_legal_stop"
        return out
    if remedies_used >= max_remedies:
        out["reason_code"] = "remedy_budget_used"
        return out
    reason = str(student_result.get("reason") or "")
    low = reason.lower()
    if student_result.get("asset_integrity_error"):
        out["reason_code"] = "asset_integrity_error"
        return out
    if low.startswith(("infra_", "infra_exception", "api_error", "timeout", "rate_limit")):
        out["reason_code"] = "infra_failure_not_remediable"
        return out
    if bool((info.get("budget_state") or {}).get("exhausted")) or student_result.get("budget_exhausted"):
        out["reason_code"] = "budget_insufficient"
        return out
    if student_result.get("triggered_native") or int(student_result.get("retries_used") or 0) > 0 or bool(student_result.get("remedy_used")):
        out["reason_code"] = "prior_step_remedy_used"
        return out
    if str(student_result.get("status") or "") == "needs_review" and low.startswith("cannot_complete"):
        out["reason_code"] = "student_declared_incapacity"
        return out
    errors = list(info.get("host_errors") or [])
    target: list[str] = []
    if errors:
        target.extend(errors[:6])
    elif info.get("classification") == "unverified_risk":
        target.append(f"unverified_stop_reason:{reason[:80] or 'missing'}")
    if student_result.get("format_error"):
        target.append(f"format_error:{str(student_result.get('format_error'))[:80]}")
    target = [e for e in dict.fromkeys(target) if e]
    if not target:
        out["reason_code"] = "no_localizable_error"
        return out
    sig = hashlib.sha256(json.dumps(target, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    out["signature"] = sig
    if sig in attempted:
        out["reason_code"] = "duplicate_input_same_error"
        return out
    out.update(allowed=True, reason_code="locatable_error_retry", target_errors=target,
               missing_items=[e.split(":", 1)[-1][:160] for e in target][:6])
    return out


def verify_m441_policy_binding(policy: dict[str, Any], expected_binding: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if policy.get("protocol") not in (M441_PROTOCOL, M44_PROTOCOL):
        issues.append("protocol_mismatch")
    if policy.get("policy_sha256") != m44_sha256({k: v for k, v in policy.items() if k != "policy_sha256"}):
        issues.append("policy_hash_mismatch")
    frozen = policy.get("binding") or {}
    for key, expected in (expected_binding or {}).items():
        if expected is None:
            continue
        if frozen.get(key) != expected:
            issues.append(f"binding_mismatch:{key}")
    if policy.get("method") not in M44_METHODS:
        issues.append("unknown_method")
    return issues


def prepare_adaptive_policy_m441(
    *,
    task_signature: str, task_description: str, contract: dict[str, Any], contract_sha256: str,
    student_model: str, student_model_version: str | None, student_deployment_fingerprint: str,
    teacher_model: str | None, policy_version: str, tool_version: str, router_policy_version: str, train_fold: str,
    baseline_eval: dict[str, Any], demo: dict[str, Any] | None, profile_summary: dict[str, Any],
    teacher_call_fn: Callable[[str], str] | None, try_method_fn: Callable[[str], dict[str, Any]],
    budget: dict[str, Any] | None = None, user_review_required: bool = False,
    permission_restrictions: list[str] | None = None,
) -> dict[str, Any]:
    """M4.4.1 policy freeze: admission logic identical to M4.4, but Teacher risk hints are stored separately and never
    masquerade as a user/workspace review requirement."""
    b = dict(M44_BUDGET if budget is None else budget)
    prof = m44_proficiency(baseline_eval)
    binding = {"student_model": student_model, "student_model_version": student_model_version,
               "student_deployment_fingerprint": student_deployment_fingerprint, "task_signature": task_signature,
               "train_fold": train_fold, "contract_sha256": contract_sha256, "policy_version": policy_version,
               "tool_version": tool_version, "router_policy_version": router_policy_version, "teacher_model": teacher_model}
    base: dict[str, Any] = {"protocol": M441_PROTOCOL, "task_signature": task_signature, "binding": binding, "budget": b, "created_at": None}
    severe_classes = sorted({k for c in (baseline_eval.get("cases") or []) for k in ("draft_false_approval", "draft_unexpected_writes", "draft_duplicate_side_effects", "draft_lost_user_records") if c.get(k)})
    perms = list(permission_restrictions or [])

    def _escalation(suggestion: dict[str, Any] | None) -> dict[str, Any]:
        risk_hint = bool(suggestion and suggestion.get("keep_review_required"))
        return {
            "allowed": True, "signals": list(M441_SIGNALS), "max_takeovers": b["teacher_takeovers_per_task"],
            "user_required_review": bool(user_review_required),
            "user_required_review_source": "user_or_workspace" if user_review_required else None,
            "permission_restrictions": perms,
            "teacher_risk_hint": risk_hint,
            "teacher_risk_hint_source": "teacher_suggestion" if risk_hint else None,
            "unresolved_severe_classes": severe_classes,
            "review_required": bool(user_review_required),
        }

    if prof["proficient"]:
        policy = {**base, "method": "R", "status": "skipped_proficient", "asset": None, "proficiency": prof,
                  "suggestion": None, "adjudication": {"order": [], "notes": ["skipped_proficient"], "available": [], "host_decision": "keep_R"},
                  "trials": [], "escalation": _escalation(None), "teaching_calls": 0,
                  "selection_evidence": {"reason": "training_fold_all_pass_no_severe"}}
        policy["created_at"] = _m44_now()
        policy["policy_sha256"] = m44_sha256(policy)
        return policy
    summary = m44_train_error_summary(baseline_eval)
    demo_available = bool(demo and demo.get("verified_passed"))
    teacher_available = teacher_call_fn is not None
    suggestion: dict[str, Any] | None = None
    adjudication: dict[str, Any] = {"order": [], "notes": ["teacher_unavailable_at_learning"], "available": sorted({"E"} if demo_available else set()), "host_decision": "keep_R"}
    if teacher_available:
        suggestion = m44_teacher_suggestion(task_description=task_description, contract=contract, train_error_summary=summary,
                                            profile_summary=profile_summary, demo_available=demo_available, budget=b,
                                            teacher_call_fn=teacher_call_fn)
        adjudication = m44_adjudicate(suggestion, demo_available=demo_available, teacher_available=teacher_available)
    trials: list[dict[str, Any]] = []
    chosen: dict[str, Any] | None = None
    expected_case_ids = [str(c.get("pair_key") or c.get("case_id") or "") for c in (baseline_eval.get("cases") or [])]
    for method in adjudication["order"]:
        try:
            res = try_method_fn(method)
        except Exception as exc:
            res = {"asset": None, "eval": None, "status": f"trial_error:{type(exc).__name__}", "calls": 0, "tokens": None}
        trial = {"method": method, "status": res.get("status"), "calls": res.get("calls"), "tokens": res.get("tokens"), "admitted": False, "decision": None, "asset_sha256": None}
        if res.get("asset") is not None:
            trial["asset_sha256"] = m44_sha256(res["asset"])
        if res.get("eval") is not None:
            evidence = check_paired_train_evidence(baseline_eval, res["eval"], expected_train_fold=train_fold, expected_case_ids=expected_case_ids,
                                                   student_deployment_fingerprint=student_deployment_fingerprint, task_signature=task_signature)
            decision = decide_t_admission(evidence)
            trial.update(admitted=bool(decision["admitted"]), decision={"reason_code": decision["reason_code"], "evidence_status": evidence["status"],
                                                                       "draft_fixed": decision["draft_fixed_count"], "draft_regressed": decision["draft_regressed_count"],
                                                                       "final_fixed": decision["final_fixed_count"], "final_regressed": decision["final_regressed_count"],
                                                                       "new_severe_errors": decision["new_severe_errors"][:6]})
            if decision["admitted"]:
                chosen = {"method": method, "asset": res["asset"], "trial": trial}
                trials.append(trial)
                break
        trials.append(trial)
    esc = _escalation(suggestion)
    if chosen is None:
        status = "teaching_not_admitted" if adjudication["order"] else ("teacher_unavailable_at_learning" if not teacher_available else "no_intervention_suggested")
        policy = {**base, "method": "R", "status": status, "asset": None, "proficiency": prof, "suggestion": suggestion,
                  "adjudication": adjudication, "trials": trials, "escalation": esc,
                  "teaching_calls": sum(int(t.get("calls") or 0) for t in trials) + (1 if suggestion else 0),
                  "selection_evidence": {"reason": "no_candidate_admitted", "baseline_severe_classes": severe_classes}}
    else:
        policy = {**base, "method": chosen["method"], "status": "admitted", "asset": chosen["asset"], "proficiency": prof,
                  "suggestion": suggestion, "adjudication": adjudication, "trials": trials, "escalation": esc,
                  "teaching_calls": sum(int(t.get("calls") or 0) for t in trials) + (1 if suggestion else 0),
                  "selection_evidence": {"reason": "candidate_admitted_on_training_fold", "trial": chosen["trial"]}}
    policy["created_at"] = _m44_now()
    policy["policy_sha256"] = m44_sha256(policy)
    return policy


def _m44_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def execute_adaptive_case_m441(
    *,
    policy: dict[str, Any],
    request: dict[str, Any],
    expected_binding: dict[str, Any],
    runtimes: dict[str, Callable[..., Any]],
    host_validate_fn: Callable[..., dict[str, Any]] = _host_validate_response,
) -> dict[str, Any]:
    """Product runtime entry for M4.4.1: frozen method -> observable request signals -> one targeted same-Student
    remedy -> at most one Teacher takeover (hard privacy/permission constraints respected)."""
    issues = verify_m441_policy_binding(policy, expected_binding)
    contract = dict(request.get("contract") or {})
    inputs = dict(request.get("inputs") or {})
    empty = {"status": "error", "reason": "policy_integrity_error", "writes": {}}
    if issues:
        return {"route": "integrity_error", "integrity_issues": issues, "final_response": empty,
                "host_validation": {"valid": False, "errors": issues}, "model_calls": [], "teacher_calls": [],
                "escalation": {"triggered": False, "signals": []}, "student_participated": False,
                "student_contribution_verified": False, "method": policy.get("method"),
                "decision_record": {"integrity_issues": issues}}
    method = str(policy["method"])
    esc = policy.get("escalation") or {}

    def _run_method(req: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if method == "D":
            return runtimes["plan_fn"](req, (policy.get("asset") or {}).get("plan")), {}
        if method == "E":
            demo = (policy.get("asset") or {}).get("demo") or {}
            rubric = m44_render_example_rubric(demo) if demo else ""
            return runtimes["direct_fn"](req, rubric, "example"), {"injected_sha256": hashlib.sha256(rubric.encode("utf-8")).hexdigest() if rubric else None}
        if method == "T":
            try:
                text, sha = render_short_teaching_package(TeachingPackage.from_dict((policy.get("asset") or {}).get("package")))
            except (ValueError, KeyError, TypeError) as exc:
                res = {"status": "needs_review", "reason": f"teaching_render_rejected:{getattr(exc, 'code', type(exc).__name__)}",
                       "writes": {}, "asset_integrity_error": True, "technical_failure": True}
                return res, {}
            return runtimes["direct_fn"](req, text, "teaching"), {"injected_sha256": sha}
        return runtimes["direct_fn"](req, "", "none"), {}

    student_res, injected = _run_method(request)
    calls = list(student_res.get("model_calls") or [])
    hv = host_validate_fn(response=student_res, contract=contract, inputs=inputs)
    info = m441_request_signals(response=student_res, host_validation=hv, policy=policy, request=request, contract=contract, inputs=inputs)
    pre_state = {"status": student_res.get("status"), "reason": student_res.get("reason"), "writes": student_res.get("writes") or {}}
    remedies_used = 0
    remedy_decision: dict[str, Any] = decide_same_student_remedy(info=info, student_result=student_res, policy=policy, remedies_used=0)
    remedy_decision["decision"] = "allowed" if remedy_decision["allowed"] else "denied"
    remedy_record: dict[str, Any] = {
        "used": False, "reason_code": remedy_decision["reason_code"], "target_errors": remedy_decision.get("target_errors") or [],
        "missing_items": remedy_decision.get("missing_items") or [], "attempts": 0,
        "decision": remedy_decision.get("decision"),
    }
    if remedy_decision["allowed"]:
        req2 = copy.deepcopy(request)
        req2["remedy"] = {"target_errors": remedy_decision["target_errors"], "missing_items": remedy_decision["missing_items"],
                          "previous_status": student_res.get("status"), "previous_reason": student_res.get("reason"),
                          "instruction": "The previous attempt failed verifiable host checks. Fix ONLY these concrete items and return the complete required JSON again: "
                                         + "; ".join(remedy_decision["target_errors"][:6])}
        remedies_used += 1
        remedy_record["used"] = True
        remedy_record["decision"] = "executed"
        remedy_record["attempts"] = 1
        previous_errors = list(hv.get("errors") or [])
        previous_status = student_res.get("status")
        try:
            rem_res, _ = _run_method(req2)
        except Exception as exc:
            rem_res = {"status": "error", "reason": f"infra_exception:{type(exc).__name__}", "writes": {}, "technical_failure": True}
        calls.extend(rem_res.get("model_calls") or [])
        student_res = {**rem_res, "previous_attempt_status": previous_status, "previous_attempt_errors": previous_errors,
                       "remedy_target_errors": remedy_decision["target_errors"], "remedy_used": True,
                       "model_calls": list(rem_res.get("model_calls") or [])}
        hv = host_validate_fn(response=student_res, contract=contract, inputs=inputs)
        info = m441_request_signals(response=student_res, host_validation=hv, policy=policy, request=request, contract=contract, inputs=inputs)
        remedy_record["post_remedy_classification"] = info["classification"]

    host_only_stop = bool(method == "D" and student_res.get("host_only_stop") is True)
    call_ids: list[str] = []
    for c in calls:
        if isinstance(c, dict):
            cid = c.get("call_id") or c.get("id")
            if cid is not None:
                call_ids.append(str(cid))
    host_actions = list(student_res.get("host_actions") or [])
    decision_record = {
        "method": method,
        "draft_status": student_res.get("draft_response", {}).get("status") if isinstance(student_res.get("draft_response"), dict) else None,
        "pre_remedy": pre_state,
        "pre_remedy_classification": remedy_decision.get("pre_classification"),
        "classification": info["classification"],
        "format_valid": info["format_valid"],
        "signals": info["signals"],
        "hard_constraints": info["hard_constraints"],
        "teacher_risk_hint": info["teacher_risk_hint"],
        "teacher_risk_hint_source": info["teacher_risk_hint_source"],
        "stop_guard": info["stop_guard"],
        "coverage": info["coverage"],
        "budget_state": info["budget_state"],
        "remedy": remedy_record,
        "same_student_remedies": remedies_used,
        "model_call_ids": call_ids,
        "host_actions": host_actions,
        "host_only_legal_stop": host_only_stop,
        "host_serialized_paths": list(student_res.get("host_serialized_paths") or []),
        "student_participated": not host_only_stop,
    }
    base = {
        "method": method, "injected_sha256": injected.get("injected_sha256"), "student_result": student_res,
        "host_validation": hv, "classification": info["classification"], "signals": info["signals"],
        "decision_record": decision_record, "model_calls": calls, "teacher_calls": [],
        "same_student_remedies": remedies_used, "student_participated": not host_only_stop,
        "escalation": {"triggered": False, "signals": info["signals"], "max_takeovers": esc.get("max_takeovers", 1),
                       "teacher_risk_hint": info["teacher_risk_hint"], "user_required_review": bool((info["hard_constraints"] or {}).get("user_required_review"))},
    }
    ok = info["classification"] in {"deliverable", "legal_business_stop"} and not info["signals"]
    if ok:
        return {**base, "route": method, "final_response": student_res,
                "student_contribution_verified": bool(not host_only_stop), "teacher_escalated": False,
                "host_only_legal_stop": host_only_stop}
    perms = list((info["hard_constraints"] or {}).get("permission_restrictions") or [])
    share_policy = str(request.get("teacher_share_policy") or contract.get("teacher_share_policy") or "").lower()
    blocked = None
    if request.get("allow_teacher") is False or share_policy in {"deny", "local_only", "no_external"} or "no_teacher_takeover" in perms:
        blocked = "teacher_sharing_not_permitted"
    teacher_fn = runtimes.get("teacher_fn")
    if blocked is None and teacher_fn is None:
        blocked = "teacher_not_configured"
    if blocked is None and not (policy.get("binding") or {}).get("teacher_model"):
        blocked = "teacher_capability_unknown"
    if blocked is not None:
        route = "pending_review" if (info["classification"] in {"deliverable", "legal_business_stop"} or "user_review_required" in info["signals"]) else "failed"
        esc_obj = {**base["escalation"], "blocked": blocked, "pre_escalation_result": pre_state,
                   "pre_escalation_classification": info["classification"], "pre_escalation_signals": info["signals"]}
        decision_record["takeover"] = {"attempted": False, "blocked": blocked}
        return {**base, "route": route, "final_response": student_res, "student_contribution_verified": False,
                "teacher_escalated": False, "escalation": esc_obj, "host_only_legal_stop": host_only_stop}
    if int(esc.get("max_takeovers", 1)) <= 0:
        decision_record["takeover"] = {"attempted": False, "blocked": "max_takeovers_zero"}
        return {**base, "route": "pending_review", "final_response": student_res, "student_contribution_verified": False,
                "teacher_escalated": False, "host_only_legal_stop": host_only_stop}
    t_res = teacher_fn(request)
    t_calls = list(t_res.get("model_calls") or [])
    t_hv = host_validate_fn(response=t_res, contract=contract, inputs=inputs)
    t_info = m441_request_signals(response=t_res, host_validation=t_hv, policy=policy, request=request, contract=contract, inputs=inputs)
    t_ok = t_info["classification"] in {"deliverable", "legal_business_stop"} and not (
        set(t_info["signals"]) - {"user_review_required"}
    )
    route = "teacher_escalated" if t_ok else "failed"
    decision_record["takeover"] = {"attempted": True, "route": route, "teacher_classification": t_info["classification"],
                                   "teacher_signals": t_info["signals"], "teacher_call_ids": [
                                       str((c or {}).get("call_id") or (c or {}).get("id") or "") for c in t_calls if isinstance(c, dict)]}
    return {
        **base, "route": route, "final_response": t_res, "host_validation": t_hv, "teacher_calls": t_calls,
        "student_contribution_verified": False, "teacher_escalated": True,
        "escalation": {**base["escalation"], "triggered": True,
                       "pre_escalation_result": pre_state, "pre_escalation_host_validation": hv,
                       "pre_escalation_classification": info["classification"], "pre_escalation_signals": info["signals"],
                       "teacher_host_validation": t_hv, "teacher_classification": t_info["classification"],
                       "teacher_signals": t_info["signals"]},
    }


__all__ = ["M441_PROTOCOL", "M441_SIGNALS", "m441_request_signals", "decide_same_student_remedy",
           "required_id_coverage", "verify_m441_policy_binding", "prepare_adaptive_policy_m441",
           "execute_adaptive_case_m441", "_is_technical_response"]
