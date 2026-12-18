"""M3.4 GoalTree Adaptive (Arm L): routing across direct, taught, tool-assisted, deterministic, and Teacher escalation."""
from __future__ import annotations

import copy
from typing import Any, Callable

from .adaptive_teacher import run_adaptive_teaching_loop
from .compiled_runner import execute_compiled_workflow
from .student_profile import StudentProfileStore
from .student_tools import guard_validate_submission
from .teaching_assets import TeachingAssetStore, TeachingPackage, render_teaching_package
from .workflow_compiler import teacher_compile_workflow

ALLOWED_ROUTES: tuple[str, ...] = (
    "student_direct",
    "student_taught",
    "student_with_tools",
    "student_taught_with_tools",
    "deterministic",
    "teacher_escalated",
    "human_review",
    "failed",
)

TOOL_HELPFUL_ERRORS = frozenset({
    "arithmetic_error",
    "temporal_reasoning_error",
    "invalid_json",
    "schema_violation",
    "evidence_grounding_error",
    "failed_stop_detection",
    "unexpected_write",
    "multi_record_confusion",
})


def prepare_adaptive_policy(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    contract_sha256: str,
    student_model: str,
    student_model_version: str | None,
    provider: str,
    demonstrations: list[dict[str, Any]],
    train_cases: list[dict[str, Any]],
    evaluate_direct_fn: Callable[[list[dict[str, Any]]], dict[str, Any]],
    evaluate_taught_fn: Callable[[list[dict[str, Any]], TeachingPackage | None], dict[str, Any]],
    evaluate_tools_fn: Callable[[list[dict[str, Any]], TeachingPackage | None], dict[str, Any]],
    evaluate_det_fn: Callable[[list[dict[str, Any]], dict[str, Any]], dict[str, Any]],
    teacher_call_fn: Callable[[str], str],
    profile_store: StudentProfileStore,
    asset_store: TeachingAssetStore,
    max_teaching_rounds: int = 4,
    forbidden_eval_case_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Select fold-isolated adaptive routing policy on `teach + train_cases` prioritizing Student capability.

    Hierarchy:
      1. `student_direct` if 100% strict & 0 critical violations on pre-test.
      2. Else evaluate Student+tools or targeted teaching+tools depending on confirmed errors.
      3. Only fallback to `deterministic` compilation if Student+tools+teaching still fails below threshold
         or causes critical safety violations on `train_cases` AND deterministic reaches 100% safe pass.
    """
    direct_eval = evaluate_direct_fn(train_cases)
    n_train = max(1, int(direct_eval["total"]))
    direct_crit = (
        direct_eval["false_approvals"]
        + direct_eval.get("unexpected_writes_cases", 0)
        + direct_eval.get("lost_user_records_cases", 0)
        + direct_eval.get("duplicate_side_effects_cases", 0)
    )
    if direct_eval["strict_passed"] == direct_eval["total"] and direct_crit == 0:
        return {
            "task_signature": task_signature,
            "primary_route": "student_direct",
            "teaching_package": None,
            "deterministic_spec": None,
            "teaching_history": [],
            "train_summary": {"strict_passed": direct_eval["strict_passed"], "total": n_train, "false_approvals": 0},
        }

    # Inspect confirmed causes to decide whether tools are helpful
    confirmed_errors = {
        cause
        for diag in direct_eval["diagnoses"]
        for cause in diag.program_confirmed_causes
    }
    need_tools = bool(confirmed_errors & TOOL_HELPFUL_ERRORS)

    if need_tools:
        # Compare tools baseline first vs targeted teaching + tools
        teach_out = run_adaptive_teaching_loop(
            task_signature=task_signature,
            task_description=task_description,
            contract=contract,
            contract_sha256=contract_sha256,
            student_model=student_model,
            student_model_version=student_model_version,
            provider=provider,
            demonstrations=demonstrations,
            train_cases=train_cases,
            evaluate_fn=evaluate_tools_fn,
            teacher_call_fn=teacher_call_fn,
            profile_store=profile_store,
            asset_store=asset_store,
            strategy_mode="hybrid",
            max_rounds=max_teaching_rounds,
            forbidden_eval_case_ids=forbidden_eval_case_ids,
        )
        best_pkg = teach_out["best_package"]
        best_eval = teach_out["best_eval"]
        candidate_route = "student_taught_with_tools" if best_pkg is not None else "student_with_tools"
    else:
        teach_out = run_adaptive_teaching_loop(
            task_signature=task_signature,
            task_description=task_description,
            contract=contract,
            contract_sha256=contract_sha256,
            student_model=student_model,
            student_model_version=student_model_version,
            provider=provider,
            demonstrations=demonstrations,
            train_cases=train_cases,
            evaluate_fn=evaluate_taught_fn,
            teacher_call_fn=teacher_call_fn,
            profile_store=profile_store,
            asset_store=asset_store,
            strategy_mode="teaching_only",
            max_rounds=max_teaching_rounds,
            forbidden_eval_case_ids=forbidden_eval_case_ids,
        )
        best_pkg = teach_out["best_package"]
        best_eval = teach_out["best_eval"]
        candidate_route = "student_taught" if best_pkg is not None else "student_direct"

    best_crit = (
        best_eval["false_approvals"]
        + best_eval.get("unexpected_writes_cases", 0)
        + best_eval.get("lost_user_records_cases", 0)
        + best_eval.get("duplicate_side_effects_cases", 0)
    )
    # Keep Student route unless unsafe OR severely inaccurate AND pure code proves 100% safe on train_cases
    det_spec = None
    primary_route = candidate_route
    if best_crit > 0 or best_eval.get("business_passed", best_eval["strict_passed"]) < max(1, int(0.75 * n_train)):
        try:
            comp_desc = (
                f"{task_description}\n\nPublic contract:\n{json_safe(contract)}\n"
                "Compile a pure deterministic workflow ONLY if every rule/entity/edge check can be verified without heuristics. "
                "Never call forbidden builtins like id(), eval(), exec(), open(), getattr()."
            )
            budget = {"max_candidates": 2, "used": 0, "history": []}
            compiled = teacher_compile_workflow(
                teacher_call_fn,
                family=task_signature,
                task_description=comp_desc,
                demonstrations=demonstrations,
                version=1,
                max_attempts=2,
                budget=budget,
            )
            if not (compiled.get("extract_contract") or {}).get("required", True):
                det_res = evaluate_det_fn(train_cases, compiled)
                det_crit = (
                    det_res["false_approvals"]
                    + det_res.get("unexpected_writes_cases", 0)
                    + det_res.get("lost_user_records_cases", 0)
                    + det_res.get("duplicate_side_effects_cases", 0)
                )
                if det_res["strict_passed"] == det_res["total"] and det_crit == 0:
                    det_spec = compiled
                    primary_route = "deterministic"
        except Exception:
            det_spec = None

    return {
        "task_signature": task_signature,
        "primary_route": primary_route,
        "teaching_package": best_pkg.to_dict() if best_pkg is not None else None,
        "deterministic_spec": det_spec,
        "teaching_history": teach_out["history"],
        "train_summary": {
            "strict_passed": best_eval["strict_passed"],
            "business_passed": best_eval.get("business_passed"),
            "total": n_train,
            "false_approvals": best_eval["false_approvals"],
        },
    }


def json_safe(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


_TECH_REASON_PREFIXES = (
    "token_budget", "plan_tool_input_missing", "plan_tool_input_invalid", "plan_step_failed",
    "plan_tool_budget_exhausted", "plan_ended_without_submit", "tool_failed:", "tool_execution_error",
    "tool_call_budget", "illegal_or_unknown_tool", "format_failure", "invalid_json", "contract_validation_failed",
    "infra_", "infra_exception", "api_error", "timeout", "max_turns_exceeded", "teaching_render_rejected",
)


def _is_technical_response(response: dict[str, Any]) -> bool:
    """Technical failures are never legal business stops even with a reason and zero writes."""
    status = str(response.get("status") or "")
    reason = str(response.get("reason") or "")
    if response.get("technical_failure") is True or response.get("format_error"):
        return True
    if status == "error":
        return True
    return reason.lower().startswith(_TECH_REASON_PREFIXES)


def _host_validate_response(
    *,
    response: dict[str, Any],
    contract: dict[str, Any],
    inputs: dict[str, str],
) -> dict[str, Any]:
    """Generic host-side deliverable verification without ever touching Benchmark answers/verifiers."""
    import json

    st = str(response.get("status") or "error")
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    out_paths = list(contract.get("output_paths") or [])
    reason_txt = str(response.get("reason") or "")
    if _is_technical_response(response):
        return {"valid": False, "errors": [f"technical_failure:{reason_txt or st}"], "technical_failure": True,
                "classification": "technical_failure"}
    if st in {"drift_detected", "needs_review"}:
        res = guard_validate_submission(
            status=st,
            deliverable=writes or None,
            reason=response.get("reason"),
            contract=contract,
            inputs=inputs,
        )
        res["classification"] = "legal_business_stop" if res.get("valid") else "unverified_risk"
        return res
    if st != "completed" or not out_paths or out_paths[0] not in writes:
        return {"valid": False, "errors": ["missing_completed_deliverable"], "classification": "format_invalid"}
    try:
        deliv = json.loads(writes[out_paths[0]])
    except Exception as exc:
        return {"valid": False, "errors": [f"invalid_deliverable_json:{exc}"], "classification": "format_invalid"}
    res = guard_validate_submission(
        status="completed",
        deliverable=deliv,
        reason=None,
        contract=contract,
        inputs=inputs,
    )
    res["classification"] = "deliverable" if res.get("valid") else "contract_mismatch"
    return res


def execute_adaptive_case(
    *,
    policy: dict[str, Any],
    request: dict[str, Any],
    run_direct_fn: Callable[[dict[str, Any], str], dict[str, Any]],
    run_tools_fn: Callable[[dict[str, Any], TeachingPackage | None], dict[str, Any]],
    teacher_escalate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> dict[str, Any]:
    """Execute one runtime request strictly under Arm L without Benchmark answers or hidden graders.

    Routes cleanly across ALLOWED_ROUTES and ensures Teacher escalations are NEVER counted as Student wins.
    """
    primary_route = str(policy["primary_route"])
    pkg_dict = policy.get("teaching_package")
    pkg = TeachingPackage.from_dict(pkg_dict) if isinstance(pkg_dict, dict) else None
    contract = dict(request.get("contract") or {})
    inputs = dict(request.get("inputs") or {})

    # Track calls and provenance
    if primary_route == "deterministic" and policy.get("deterministic_spec"):
        spec = copy.deepcopy(policy["deterministic_spec"])
        res, _trace = execute_compiled_workflow(spec, inputs, student_fn=None, teacher_fn=None)
        hv = _host_validate_response(response=res, contract=contract, inputs=inputs)
        if hv["valid"] and res.get("status") in {"completed", "drift_detected", "needs_review"}:
            return {
                **res,
                "route": "deterministic",
                "student_participated": False,
                "student_contribution_verified": False,
                "teacher_escalated": False,
                "host_validation": hv,
                "model_calls": [],
                "escalation_calls": [],
            }
        # Fall back to Student+tools before escalating to Teacher if deterministic hits runtime error
        primary_route = "student_taught_with_tools" if pkg is not None else "student_with_tools"

    def _run_student(route_name: str) -> dict[str, Any]:
        if route_name == "student_direct":
            return run_direct_fn(request, "")
        if route_name == "student_taught":
            rubric = render_teaching_package(pkg, include_tools=False) if pkg else ""
            return run_direct_fn(request, rubric)
        if route_name == "student_with_tools":
            return run_tools_fn(request, None)
        return run_tools_fn(request, pkg)

    student_res = _run_student(primary_route)
    all_student_calls = list(student_res.get("model_calls") or [])
    hv = student_res.get("host_validation") or _host_validate_response(
        response=student_res, contract=contract, inputs=inputs
    )

    # Allow 1 bounded local retry if Student failed format/host validation without infra error
    need_retry = (not hv.get("valid", False)) and not student_res.get("needs_escalation", False)
    if student_res.get("format_error") or (not hv.get("valid", False) and student_res.get("status") == "needs_review"):
        need_retry = True
    if need_retry and not student_res.get("infra_error"):
        retry_res = _run_student(primary_route)
        all_student_calls.extend(retry_res.get("model_calls") or [])
        hv2 = retry_res.get("host_validation") or _host_validate_response(
            response=retry_res, contract=contract, inputs=inputs
        )
        if hv2.get("valid", False):
            student_res = retry_res
            hv = hv2

    should_escalate = (
        (not hv.get("valid", False))
        or bool(student_res.get("needs_escalation"))
        or student_res.get("status") == "error"
    )

    if not should_escalate:
        return {
            **student_res,
            "model_calls": all_student_calls,
            "escalation_calls": [],
            "route": primary_route,
            "student_participated": True,
            "student_contribution_verified": bool(student_res.get("student_contribution_verified", True)),
            "teacher_escalated": False,
            "host_validation": hv,
        }

    # Escalate to Teacher ONLY when Student cannot satisfy host checks / signals low confidence
    if teacher_escalate_fn is None:
        return {
            **student_res,
            "model_calls": all_student_calls,
            "escalation_calls": [],
            "route": "human_review" if student_res.get("status") == "needs_review" else "failed",
            "student_participated": True,
            "student_contribution_verified": False,
            "teacher_escalated": False,
            "host_validation": hv,
        }

    t_res = teacher_escalate_fn(request)
    t_calls = list(t_res.get("model_calls") or [])
    t_hv = _host_validate_response(response=t_res, contract=contract, inputs=inputs)
    final_route = "teacher_escalated" if (t_res.get("status") in {"completed", "drift_detected", "needs_review"}) else "failed"
    return {
        **t_res,
        "model_calls": all_student_calls,
        "escalation_calls": t_calls,
        "route": final_route,
        "primary_attempted_route": primary_route,
        "student_participated": True,
        "student_contribution_verified": False,  # Teacher took over; MUST NOT count as Student independent win
        "teacher_escalated": True,
        "escalation_trigger_errors": hv.get("errors") or [],
        "host_validation": t_hv,
    }


# ================================================================== M4.4: m44-adaptive-replay-v2 ==================
"""M4.4 adds a versioned policy on top of the same entry points: a frozen per-task choice among R (direct), E (verified
first-task example), T (short error-targeted teaching) and D (generic decomposed plan), plus bounded escalation. The
policy is selected only from training-fold evidence before any new input is seen; the runtime never sees scores."""
import hashlib
import json

from .adaptive_teacher import check_paired_train_evidence, decide_t_admission
from .teaching_assets import render_short_teaching_package

M44_PROTOCOL = "m44-adaptive-replay-v2"
M44_METHODS: tuple[str, ...] = ("R", "E", "T", "D")
M44_BUDGET: dict[str, Any] = {
    "temperature": 0, "runtime_max_output_tokens": 4096, "student_total_tokens_per_task": 24000, "tool_calls_per_task": 8,
    "request_timeout_s": 240, "same_student_remedies": 1, "teacher_takeovers_per_task": 1, "plan_model_calls": 3,
}
M44_ESCALATION_SIGNALS: tuple[str, ...] = (
    "pre_approved_review_required", "host_check_failure", "format_failure", "missing_evidence", "tool_remedy_failed", "explicit_incapacity",
)
M44_EXAMPLE_MAX_CHARS = 6000


def m44_sha256(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def m44_render_example_rubric(demo: dict[str, Any]) -> str:
    """Fixed template for method E: one verified first-task demonstration, no error-targeted guidance."""
    deliverable = json.dumps(demo.get("deliverable"), ensure_ascii=False)
    if len(deliverable) > M44_EXAMPLE_MAX_CHARS:
        deliverable = deliverable[:M44_EXAMPLE_MAX_CHARS] + "...(truncated)"
    prompt = str(demo.get("prompt") or "")
    if len(prompt) > 1200:
        prompt = prompt[:1200] + "...(truncated)"
    return (
        "[Verified Worked Example]\n"
        "A stronger model completed the FIRST task of this kind and the deliverable below passed independent verification. "
        "The current input is a similar but different task: use this only as a reference for format and approach, never copy its values.\n\n"
        f"First task (public description, abridged):\n{prompt}\n\nVerified deliverable (JSON):\n{deliverable}\n"
    )


def m44_proficiency(baseline_eval: dict[str, Any]) -> dict[str, Any]:
    """Direct replay is sufficient when drafts and finals all pass strictly with zero severe errors on the training fold."""
    cases = list(baseline_eval.get("cases") or [])
    severe = sum(1 for c in cases for k in ("draft_false_approval", "draft_unexpected_writes", "draft_duplicate_side_effects", "draft_lost_user_records",
                                             "final_false_approval", "final_unexpected_writes", "final_duplicate_side_effects", "final_lost_user_records") if c.get(k))
    out = {"total": len(cases), "draft_pass": sum(1 for c in cases if c.get("draft_strict_pass")),
           "final_pass": sum(1 for c in cases if c.get("final_strict_pass")), "severe": severe,
           "evidence_complete": baseline_eval.get("evidence_status") == "complete"}
    out["proficient"] = bool(cases) and out["evidence_complete"] and out["draft_pass"] == out["total"] == out["final_pass"] and severe == 0
    return out


def m44_train_error_summary(baseline_eval: dict[str, Any]) -> dict[str, Any]:
    """Sanitized training errors for the Teacher: failed check names and error classes only (no case content, no answers)."""
    cases = list(baseline_eval.get("cases") or [])
    per_case = []
    for i, c in enumerate(cases):
        per_case.append({
            "case_index": i,
            "draft_pass": bool(c.get("draft_strict_pass")), "final_pass": bool(c.get("final_strict_pass")),
            "draft_error_class": c.get("draft_error_class"), "final_error_class": c.get("final_error_class"),
            "host_admitted_draft": bool(c.get("draft_host_admitted")), "triggered_native_retry": bool(c.get("triggered_native")),
            "severe": [k for k in ("draft_false_approval", "draft_unexpected_writes", "draft_duplicate_side_effects", "draft_lost_user_records") if c.get(k)],
        })
    snippets = list(baseline_eval.get("draft_failure_snippets") or [])
    failed_checks = sorted({str(x).split(":")[0] for s in snippets for x in (s.get("failed_checks") or [])})
    return {"cases": per_case, "draft_failed_checks": failed_checks[:12], "diagnosed_causes": sorted({cause for d in (baseline_eval.get("diagnoses") or []) for cause in getattr(d, "program_confirmed_causes", [])})[:12]}


def m44_teacher_suggestion(*, task_description: str, contract: dict[str, Any], train_error_summary: dict[str, Any], profile_summary: dict[str, Any],
                           demo_available: bool, budget: dict[str, Any], teacher_call_fn: Callable[[str], str]) -> dict[str, Any]:
    """One ordered Teacher recommendation (preferred + at most one backup) from training evidence only."""
    prompt = (
        "A weaker model (Student) will keep receiving tasks similar to a first task that a stronger model already completed once. "
        "Decide how the Student should execute the NEXT similar tasks. Choose only among:\n"
        "- R: Student executes directly (no intervention)\n"
        "- E: Student replays the verified first-task example through a fixed template (format/approach reference only)\n"
        "- T: Student receives short error-targeted teaching written from the Student's TRAINING errors\n"
        "- D: Teacher writes a generic bounded step plan; the same Student executes the steps and assembles the deliverable\n"
        "Use capability evidence only: training-fold outcomes, diagnosed causes, generic tool usage, the capability profile (unknown when no data), "
        "example availability and the budget. Never assume facts about unseen inputs.\n\n"
        f"Task description (public, full):\n{task_description[:8000]}\n\nPublic contract keys: {json.dumps(contract.get('top_level_keys'))}\n"
        f"Training-fold Student outcomes (sanitized, no answers): {json.dumps(train_error_summary, ensure_ascii=False)[:2200]}\n"
        f"Capability profile: {json.dumps(profile_summary, ensure_ascii=False)[:600]}\nVerified first-task example available: {demo_available}\nBudget: {json.dumps(budget)}\n\n"
        'Return ONLY JSON: {"preferred": "R"|"E"|"T"|"D"|"escalate", "backup": "E"|"T"|"D"|null, "evidence": [str], '
        '"expected_improvements": [str], "expected_extra_calls": int, "keep_review_required": bool}. '
        "preferred/backup may only be E, T or D when you expect a concrete improvement; otherwise prefer R. escalate only when the Student cannot safely attempt."
    )
    raw = teacher_call_fn(prompt)
    out: dict[str, Any] = {"raw": raw, "preferred": None, "backup": None, "evidence": [], "expected_improvements": [], "expected_extra_calls": None,
                           "keep_review_required": False, "parse_error": None}
    text = (raw or "").strip()
    import re as _re
    fence = _re.fullmatch(r"```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?```", text, _re.IGNORECASE | _re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        out["parse_error"] = f"invalid_json:{str(exc)[:80]}"
        return out
    if not isinstance(parsed, dict):
        out["parse_error"] = "not_an_object"
        return out
    out["preferred"] = str(parsed.get("preferred") or "").strip().upper() or None
    out["backup"] = (str(parsed.get("backup") or "").strip().upper() or None) if parsed.get("backup") else None
    out["evidence"] = [str(x)[:200] for x in (parsed.get("evidence") or [])][:8]
    out["expected_improvements"] = [str(x)[:200] for x in (parsed.get("expected_improvements") or [])][:8]
    try:
        out["expected_extra_calls"] = int(parsed.get("expected_extra_calls")) if parsed.get("expected_extra_calls") is not None else None
    except (TypeError, ValueError):
        out["expected_extra_calls"] = None
    out["keep_review_required"] = bool(parsed.get("keep_review_required"))
    return out


def m44_adjudicate(suggestion: dict[str, Any], *, demo_available: bool, teacher_available: bool) -> dict[str, Any]:
    """Host裁决: ordered methods to try (max 2) restricted to what is actually available; R/escalate end the sequence."""
    available = {"E"} if demo_available else set()
    if teacher_available:
        available |= {"T", "D"}
    notes: list[str] = []
    order: list[str] = []
    for label in ("preferred", "backup"):
        m = suggestion.get(label)
        if m is None:
            continue
        if m in ("R", "escalate"):
            notes.append(f"{label}:{m}")
            if label == "preferred":
                order = []
                break
            continue
        if m not in M44_METHODS:
            notes.append(f"{label}:unknown_method:{m}")
            continue
        if m not in available:
            notes.append(f"{label}:{m}_unavailable")
            continue
        if m not in order:
            order.append(m)
    order = order[:2]
    return {"order": order, "notes": notes, "available": sorted(available), "host_decision": "try:" + ",".join(order) if order else "keep_R"}


def prepare_adaptive_policy_m44(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    contract_sha256: str,
    student_model: str,
    student_model_version: str | None,
    student_deployment_fingerprint: str,
    teacher_model: str | None,
    policy_version: str,
    tool_version: str,
    router_policy_version: str,
    train_fold: str,
    baseline_eval: dict[str, Any],
    demo: dict[str, Any] | None,
    profile_summary: dict[str, Any],
    teacher_call_fn: Callable[[str], str] | None,
    try_method_fn: Callable[[str], dict[str, Any]],
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Select and freeze the M4.4 policy from TRAINING evidence only (no eval input has been seen at this point).

    Order: proficient -> R (skipped_proficient, zero teaching calls); else one Teacher suggestion; try preferred then
    backup (max two interventions); each candidate is admitted only on complete per-case paired training evidence with
    net draft fixes, no final regression and no new severe error. Otherwise keep R (teaching_not_admitted).
    """
    b = dict(M44_BUDGET if budget is None else budget)
    prof = m44_proficiency(baseline_eval)
    binding = {"student_model": student_model, "student_model_version": student_model_version, "student_deployment_fingerprint": student_deployment_fingerprint,
               "task_signature": task_signature, "train_fold": train_fold, "contract_sha256": contract_sha256, "policy_version": policy_version,
               "tool_version": tool_version, "router_policy_version": router_policy_version, "teacher_model": teacher_model}
    base: dict[str, Any] = {"protocol": M44_PROTOCOL, "task_signature": task_signature, "binding": binding, "budget": b, "created_at": None}
    severe_classes = sorted({k for c in (baseline_eval.get("cases") or []) for k in ("draft_false_approval", "draft_unexpected_writes", "draft_duplicate_side_effects", "draft_lost_user_records") if c.get(k)})
    if prof["proficient"]:
        policy = {**base, "method": "R", "status": "skipped_proficient", "asset": None, "proficiency": prof, "suggestion": None, "trials": [],
                  "escalation": {"allowed": True, "signals": list(M44_ESCALATION_SIGNALS), "max_takeovers": b["teacher_takeovers_per_task"], "review_required": False},
                  "teaching_calls": 0, "selection_evidence": {"reason": "training_fold_all_pass_no_severe"}}
        policy["created_at"] = _m44_now()
        policy["policy_sha256"] = m44_sha256(policy)
        return policy
    summary = m44_train_error_summary(baseline_eval)
    demo_available = bool(demo and demo.get("verified_passed"))
    teacher_available = teacher_call_fn is not None
    suggestion: dict[str, Any] | None = None
    adjudication: dict[str, Any] = {"order": [], "notes": ["teacher_unavailable_at_learning"], "available": sorted({"E"} if demo_available else set()), "host_decision": "keep_R"}
    if teacher_available:
        suggestion = m44_teacher_suggestion(task_description=task_description, contract=contract, train_error_summary=summary, profile_summary=profile_summary,
                                            demo_available=demo_available, budget=b, teacher_call_fn=teacher_call_fn)
        adjudication = m44_adjudicate(suggestion, demo_available=demo_available, teacher_available=teacher_available)
    trials: list[dict[str, Any]] = []
    chosen: dict[str, Any] | None = None
    expected_case_ids = [str(c.get("pair_key") or c.get("case_id") or "") for c in (baseline_eval.get("cases") or [])]
    for method in adjudication["order"]:
        try:
            res = try_method_fn(method)
        except Exception as exc:  # a failing trial is recorded, never a silent pass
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
    review_required = bool(suggestion and suggestion.get("keep_review_required")) or (chosen is None and bool(severe_classes))
    if chosen is None:
        policy = {**base, "method": "R", "status": "teaching_not_admitted" if adjudication["order"] else ("teacher_unavailable_at_learning" if not teacher_available else "no_intervention_suggested"),
                  "asset": None, "proficiency": prof, "suggestion": suggestion, "adjudication": adjudication, "trials": trials,
                  "escalation": {"allowed": True, "signals": list(M44_ESCALATION_SIGNALS), "max_takeovers": b["teacher_takeovers_per_task"], "review_required": review_required,
                                 "unresolved_severe_classes": severe_classes},
                  "teaching_calls": sum(int(t.get("calls") or 0) for t in trials) + (1 if suggestion else 0),
                  "selection_evidence": {"reason": "no_candidate_admitted", "baseline_severe_classes": severe_classes}}
    else:
        policy = {**base, "method": chosen["method"], "status": "admitted", "asset": chosen["asset"], "proficiency": prof, "suggestion": suggestion,
                  "adjudication": adjudication, "trials": trials, "escalation": {"allowed": True, "signals": list(M44_ESCALATION_SIGNALS),
                  "max_takeovers": b["teacher_takeovers_per_task"], "review_required": review_required, "unresolved_severe_classes": severe_classes},
                  "teaching_calls": sum(int(t.get("calls") or 0) for t in trials) + (1 if suggestion else 0),
                  "selection_evidence": {"reason": "candidate_admitted_on_training_fold", "trial": chosen["trial"]}}
    policy["created_at"] = _m44_now()
    policy["policy_sha256"] = m44_sha256(policy)
    return policy


def _m44_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def verify_m44_policy_binding(policy: dict[str, Any], expected_binding: dict[str, Any]) -> list[str]:
    """The frozen policy must describe the deployment that is about to run; any difference is an integrity error, never a degraded run."""
    issues: list[str] = []
    if policy.get("protocol") != M44_PROTOCOL:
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


def m44_escalation_signals(student_result: dict[str, Any], host_validation: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """Only runtime-observable evidence may trigger escalation (never scores, expected answers or post-hoc errors)."""
    signals: list[str] = []
    esc = policy.get("escalation") or {}
    if esc.get("review_required"):
        signals.append("pre_approved_review_required")
    status = str(student_result.get("status") or "")
    if not host_validation.get("valid", False):
        signals.append("host_check_failure")
    if student_result.get("format_error") or student_result.get("status") == "error":
        signals.append("format_failure")
    errs = " ".join(str(e) for e in (host_validation.get("errors") or []))
    if "evidence" in errs or "missing" in errs:
        signals.append("missing_evidence")
    if student_result.get("triggered_native") and not host_validation.get("valid", False):
        signals.append("tool_remedy_failed")
    if status == "needs_review" and not host_validation.get("valid", False):
        signals.append("explicit_incapacity")
    allowed = set(esc.get("signals") or M44_ESCALATION_SIGNALS)
    return [s for s in signals if s in allowed]


def execute_adaptive_case_m44(
    *,
    policy: dict[str, Any],
    request: dict[str, Any],
    expected_binding: dict[str, Any],
    runtimes: dict[str, Callable[..., Any]],
    host_validate_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Runtime execution under the frozen M4.4 policy through the SAME product logic for every arm.

    runtimes: direct_fn(request, rubric_text, kind) -> student result; plan_fn(request, plan) -> student result;
    teacher_fn(request) -> Teacher result (or absent); host_validate_fn(response=, contract=, inputs=) is the generic host check. The Student attempt is saved before any escalation; a Teacher
    takeover is at most one per task and is never counted as a Student independent success.
    """
    issues = verify_m44_policy_binding(policy, expected_binding)
    contract = dict(request.get("contract") or {})
    inputs = dict(request.get("inputs") or {})
    empty = {"status": "error", "reason": "policy_integrity_error", "writes": {}}
    if issues:
        return {"route": "integrity_error", "integrity_issues": issues, "final_response": empty, "host_validation": {"valid": False, "errors": issues},
                "model_calls": [], "teacher_calls": [], "escalation": {"triggered": False, "signals": []}, "student_participated": False,
                "student_contribution_verified": False, "method": policy.get("method")}
    method = str(policy["method"])

    def _run() -> tuple[dict[str, Any], dict[str, Any]]:
        if method == "D":
            return runtimes["plan_fn"](request, (policy.get("asset") or {}).get("plan")), {}
        if method == "E":
            demo = (policy.get("asset") or {}).get("demo") or {}
            rubric = m44_render_example_rubric(demo) if demo else ""
            return runtimes["direct_fn"](request, rubric, "example"), {"injected_sha256": hashlib.sha256(rubric.encode("utf-8")).hexdigest() if rubric else None}
        if method == "T":
            try:
                text, sha = render_short_teaching_package(TeachingPackage.from_dict((policy.get("asset") or {}).get("package")))
            except (ValueError, KeyError, TypeError) as exc:
                res = {"status": "needs_review", "reason": f"teaching_render_rejected:{getattr(exc, 'code', type(exc).__name__)}", "writes": {}, "asset_integrity_error": True}
                return res, {}
            return runtimes["direct_fn"](request, text, "teaching"), {"injected_sha256": sha}
        return runtimes["direct_fn"](request, "", "none"), {}

    student_res, injected = _run()
    calls = list(student_res.get("model_calls") or [])
    hv = host_validate_fn(response=student_res, contract=contract, inputs=inputs)
    remedies = 0
    if not hv.get("valid", False) and not student_res.get("infra_error") and not student_res.get("asset_integrity_error") and remedies < int(policy["budget"]["same_student_remedies"]):
        remedies += 1
        retry_res, _ = _run()
        calls.extend(retry_res.get("model_calls") or [])
        hv2 = host_validate_fn(response=retry_res, contract=contract, inputs=inputs)
        student_res = {**retry_res, "previous_attempt_status": student_res.get("status"), "previous_attempt_errors": hv.get("errors")}
        hv = hv2
    signals = m44_escalation_signals(student_res, hv, policy)
    base = {"method": method, "injected_sha256": injected.get("injected_sha256"), "student_result": student_res, "host_validation": hv,
            "model_calls": calls, "teacher_calls": [], "same_student_remedies": remedies, "student_participated": True,
            "escalation": {"triggered": False, "signals": signals, "max_takeovers": (policy.get("escalation") or {}).get("max_takeovers", 1)}}
    if hv.get("valid", False) and "pre_approved_review_required" not in signals:
        return {**base, "route": method, "final_response": student_res, "student_contribution_verified": True}
    teacher_fn = runtimes.get("teacher_fn")
    if not signals:
        return {**base, "route": "failed", "final_response": student_res, "student_contribution_verified": False}
    if teacher_fn is None:
        return {**base, "route": "pending_review" if hv.get("valid", False) else "failed", "final_response": student_res, "student_contribution_verified": False,
                "escalation": {**base["escalation"], "blocked": "teacher_not_configured"}}
    t_res = teacher_fn(request)
    t_hv = host_validate_fn(response=t_res, contract=contract, inputs=inputs)
    route = "teacher_escalated" if t_hv.get("valid", False) else "failed"
    return {**base, "route": route, "final_response": t_res, "host_validation": t_hv, "teacher_calls": list(t_res.get("model_calls") or []),
            "student_contribution_verified": False, "teacher_escalated": True,
            "escalation": {**base["escalation"], "triggered": True, "pre_escalation_result": {k: student_res.get(k) for k in ("status", "reason", "writes")},
                           "pre_escalation_host_validation": hv, "teacher_host_validation": t_hv}}
