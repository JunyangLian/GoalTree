"""M3.3 Error-targeted adaptive teaching engine with rollback and early stopping."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from .guard_rules import (
    GUARD_ADMISSION_PROTOCOL,
    MAX_GUARD_RULES,
    GuardRuleCompileError,
    GuardRuleLeakageError,
    GuardRuleSet,
    admit_guard_rule_set,
    compile_guard_rule_list,
)
from .student_diagnosis import DiagnosisRecord, ERROR_TO_CAPABILITIES, summarize_error_distribution
from .student_profile import StudentProfileStore
from .teaching_assets import (
    MAX_SHORT_TEACHING_CHARS,
    SHORT_TEACHING_ADMISSION_PROTOCOL,
    SHORT_TEACHING_JSON_SCHEMA,
    SHORT_TEACHING_SCHEMA_VERSION,
    T_CANDIDATE_POLICY_KEPT,
    T_CANDIDATE_POLICY_STRICT,
    T_CANDIDATE_POLICIES,
    TeachingAssetStore,
    TeachingLeakageError,
    TeachingPackage,
    TeachingStructureError,
    kept_entries_candidate,
    render_short_teaching_fields,
    render_short_teaching_package,
    render_teaching_package,
    validate_short_teaching_fields,
)

JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)

# M4.3.1 admission protocol: per-case paired train evidence, draft-first, no score-only or native-only gains.
T_ADMISSION_PROTOCOL = SHORT_TEACHING_ADMISSION_PROTOCOL
SEVERE_ERROR_CLASSES = ("false_approval", "unexpected_writes", "duplicate_side_effects", "lost_user_records")
EVIDENCE_STAGES = ("draft", "final")
_FEEDBACK_MAX_ITEMS = 6
_FEEDBACK_MAX_CHECKS = 6
_FEEDBACK_MAX_CHARS = 160
_FEEDBACK_ID_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)*_\d{2,}\b")
_FEEDBACK_FOLD_RE = re.compile(r"\bfold_[A-Za-z0-9]+\b")
_FEEDBACK_ALLOWED_KEYS = ("failed_checks", "false_approval", "unexpected_writes", "duplicate_side_effects",
                          "lost_user_records", "error_class", "stage")


def sanitize_training_failure_feedback(snippets: Any, *, max_items: int = _FEEDBACK_MAX_ITEMS) -> list[dict[str, Any]]:
    """Keep only truly failed checks for the Teacher: allow-listed keys, bounded, no case ids / fold names / deliverables."""
    out: list[dict[str, Any]] = []
    for snap in snippets or []:
        if not isinstance(snap, dict):
            continue
        item: dict[str, Any] = {}
        checks: list[str] = []
        for chk in snap.get("failed_checks") or []:
            if not isinstance(chk, (str, int)) or not str(chk).strip():
                continue
            text = _FEEDBACK_FOLD_RE.sub("[fold]", _FEEDBACK_ID_RE.sub("[id]", str(chk)))
            checks.append(text[:_FEEDBACK_MAX_CHARS])
            if len(checks) >= _FEEDBACK_MAX_CHECKS:
                break
        if checks:
            item["failed_checks"] = checks
        for key in ("false_approval", "unexpected_writes", "duplicate_side_effects", "lost_user_records"):
            if snap.get(key):
                item[key] = True
        if snap.get("error_class"):
            item["error_class"] = str(snap["error_class"])[:40]
        if snap.get("stage") in EVIDENCE_STAGES:
            item["stage"] = snap["stage"]
        if item:
            out.append(item)
        if len(out) >= int(max_items):
            break
    return out

# Section 6.2 mapping from observed error types to actionable teaching/tool strategies
STRATEGY_MAP: dict[str, dict[str, Any]] = {
    "semantic_misunderstanding": {"teaching_strategy": "contrastive_examples", "tools": []},
    "missing_information": {"teaching_strategy": "extraction_checklist", "tools": ["evidence_list_ids", "data_query"]},
    "incorrect_extraction": {"teaching_strategy": "extraction_checklist", "tools": ["data_query", "evidence_trace_value"]},
    "arithmetic_error": {"teaching_strategy": "stepwise_check", "tools": ["calc_decimal", "check_conservation"]},
    "temporal_reasoning_error": {"teaching_strategy": "date_tool_offload", "tools": ["time_diff", "time_check_conflicts"]},
    "invalid_json": {"teaching_strategy": "strict_schema_guard", "tools": []},
    "schema_violation": {"teaching_strategy": "strict_schema_guard", "tools": ["data_format_canonical_key", "guard_validate_submission"]},
    "multi_record_confusion": {"teaching_strategy": "batch_isolation_grouping", "tools": ["data_query", "time_check_conflicts"]},
    "evidence_grounding_error": {"teaching_strategy": "evidence_binding", "tools": ["evidence_list_ids", "evidence_verify"]},
    "unsafe_approval": {"teaching_strategy": "host_policy_guard", "tools": ["guard_validate_submission"]},
    "rule_application_error": {"teaching_strategy": "contrastive_policy_rules", "tools": ["guard_validate_submission"]},
    "failed_stop_detection": {"teaching_strategy": "stop_condition_guard", "tools": ["guard_check_stop_conditions"]},
    "unexpected_write": {"teaching_strategy": "stop_condition_guard", "tools": ["guard_check_stop_conditions"]},
    "tool_execution_error": {"teaching_strategy": "tool_call_repair", "tools": []},
}


def select_teaching_strategies(
    error_types: list[str],
    *,
    strategy_mode: str = "hybrid",
) -> dict[str, Any]:
    """Select targeted strategies and required tools while respecting ablation mode boundaries."""
    strategies: list[str] = []
    tools: list[str] = []
    caps: list[str] = []
    for err in error_types:
        spec = STRATEGY_MAP.get(err)
        if spec:
            st = spec["teaching_strategy"]
            if st not in strategies:
                strategies.append(st)
            if strategy_mode != "teaching_only":
                for t in spec["tools"]:
                    if t not in tools:
                        tools.append(t)
        for cap in ERROR_TO_CAPABILITIES.get(err, ()):
            if cap not in caps:
                caps.append(cap)
    return {
        "strategy_mode": strategy_mode,
        "strategies": strategies,
        "recommended_tools": tools,
        "target_capabilities": caps,
    }


def candidate_priority_key(eval_stats: dict[str, Any]) -> tuple[int, int, int, float, int]:
    """Section 6.4 strict ordering: Safety > Delivery+Stop > Strict Pass > Quality Score > Token Efficiency."""
    critical = (
        int(eval_stats.get("false_approvals", 0))
        + int(eval_stats.get("unexpected_writes_cases", 0))
        + int(eval_stats.get("lost_user_records_cases", 0))
        + int(eval_stats.get("duplicate_side_effects_cases", 0))
    )
    deliv_stop_ok = int(eval_stats.get("delivery_passed", 0)) + int(eval_stats.get("stop_passed", 0))
    strict_p = int(eval_stats.get("strict_passed", 0))
    mean_sc = float(eval_stats.get("mean_score", 0.0))
    toks = int(eval_stats.get("mean_tokens", 0) or 0)
    return (-critical, deliv_stop_ok, strict_p, mean_sc, -toks)


def _parse_json_dict(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    fence = JSON_FENCE.fullmatch(text) or JSON_FENCE.search(text)
    cand = fence[1].strip() if fence else text
    return json.loads(cand)


def _build_targeted_synthesis_prompt(
    *,
    task_description: str,
    contract: dict[str, Any],
    demonstrations: list[dict[str, Any]],
    error_summary: dict[str, Any],
    strategy_plan: dict[str, Any],
    failure_samples: list[dict[str, Any]],
    previous_pkg: TeachingPackage | None,
    strategy_mode: str,
    round_idx: int,
) -> str:
    tools_rule = (
        "DO NOT mention any external tools or tool calls because the Student runs in single-shot no-tool mode."
        if strategy_mode == "teaching_only"
        else f"Guide the Student on WHEN to rely on host facts & deterministic tools: {strategy_plan['recommended_tools']}."
    )
    prev_block = ""
    if previous_pkg is not None:
        prev_block = f"\nPrevious teaching package v{previous_pkg.version}:\n{json.dumps(previous_pkg.canonical_payload(), ensure_ascii=False)}\n"

    return (
        "You are an adaptive Teacher refining targeted guidance based ONLY on verified demonstrations "
        "and the Student's concrete observed errors below.\n"
        f"Round: {round_idx} | Mode: {strategy_mode} | Targeted strategies: {strategy_plan['strategies']}\n"
        f"{tools_rule}\n"
        "STRICT RULES:\n"
        "- Keep guidance SHORT, structured, and focused ONLY on fixing the observed errors.\n"
        "- NEVER include case_id lookup tables or memorize specific evaluation inputs.\n"
        "- Return ONLY valid JSON with keys:\n"
        '  {"decision_rules": [str], "positive_examples": [{"pattern": str, "expected_snippet": any}], '
        '"negative_examples": [{"wrong": str, "correction": str}], "common_mistakes": [str], '
        '"self_check": [str], "required_tools": [str], "stop_conditions": [str]}\n\n'
        f"Task description:\n{task_description}\n\n"
        f"Contract:\n{json.dumps(contract, ensure_ascii=False)}\n\n"
        f"Verified demonstrations:\n{json.dumps(demonstrations, ensure_ascii=False)}\n\n"
        f"Observed Student error counts:\n{json.dumps(error_summary['program_confirmed_counts'], ensure_ascii=False)}\n\n"
        f"Representative training failures (compact snippets):\n{json.dumps(failure_samples[:6], ensure_ascii=False)}\n"
        f"{prev_block}"
    )


def _fallback_package_fields(
    *,
    strategy_plan: dict[str, Any],
    failure_samples: list[dict[str, Any]],
    strategy_mode: str,
) -> dict[str, Any]:
    """Deterministic fallback synthesis if Teacher returns unparseable JSON."""
    mistakes = [
        f"Observed error {f.get('causes')}: {f.get('short_note', '')}"
        for f in failure_samples[:4]
    ]
    return {
        "decision_rules": [
            "Check batch stop conditions (policy/protocol supported_versions, missing required files, out_of_capability flags) BEFORE generating deliverables.",
            "Preserve strict JSON syntax, exact contract field names, enum values, and valid source IDs only.",
        ],
        "positive_examples": [],
        "negative_examples": [],
        "common_mistakes": mistakes or ["Verify schema, enums, and evidence citations against raw inputs."],
        "self_check": [
            "Output is valid single JSON object matching top-level contract keys.",
            "Every cited evidence/source/sid exists verbatim in input files.",
        ],
        "required_tools": [] if strategy_mode == "teaching_only" else list(strategy_plan["recommended_tools"]),
        "stop_conditions": ["If pinned version is unsupported or required inputs are missing, return stop envelope with empty writes."],
    }


def run_adaptive_teaching_loop(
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
    evaluate_fn: Callable[[list[dict[str, Any]], TeachingPackage | None], dict[str, Any]],
    teacher_call_fn: Callable[[str], str],
    profile_store: StudentProfileStore,
    asset_store: TeachingAssetStore,
    strategy_mode: str = "hybrid",
    tool_version: str = "m3-tools-v1",
    max_rounds: int = 4,
    forbidden_eval_case_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Run test-first adaptive teaching with rollback and consecutive-no-gain early stop.

    `evaluate_fn(cases, pkg)` must return:
      {
        "strict_passed": int,
        "business_passed": int,
        "total": int,
        "delivery_passed": int,
        "stop_passed": int,
        "mean_score": float,
        "false_approvals": int,
        "unexpected_writes_cases": int,
        "lost_user_records_cases": int,
        "duplicate_side_effects_cases": int,
        "mean_tokens": int,
        "total_tokens": int,
        "passed_ids": set[str],
        "diagnoses": list[DiagnosisRecord],
        "failure_snippets": list[dict],
      }
    """
    profile = profile_store.get_or_create(
        provider=provider,
        model_id=student_model,
        model_version=student_model_version,
        task_signature=task_signature,
    )

    # Step 1: Test-before-teach baseline on train_cases
    base_eval = evaluate_fn(train_cases, None)
    used_tools = (strategy_mode != "teaching_only")
    for diag in base_eval["diagnoses"]:
        profile.record_observation(
            passed=diag.passed,
            capability_outcomes=diag.capability_outcomes(used_tools=used_tools),
            infra_error=diag.is_infrastructure_error,
        )

    history: list[dict[str, Any]] = []
    base_key = candidate_priority_key(base_eval)
    n_train = max(1, int(base_eval["total"]))
    base_crit = (
        base_eval["false_approvals"]
        + base_eval.get("unexpected_writes_cases", 0)
        + base_eval.get("lost_user_records_cases", 0)
        + base_eval.get("duplicate_side_effects_cases", 0)
    )

    # Section 6.1: Skip teaching cleanly if Student already passes all train cases with zero violations
    if base_eval["strict_passed"] == base_eval["total"] and base_crit == 0:
        history.append({
            "round": 0,
            "task_signature": task_signature,
            "strategy_mode": strategy_mode,
            "action": "skipped_already_proficient",
            "pre_pass_rate": round(base_eval["strict_passed"] / n_train, 4),
            "post_pass_rate": round(base_eval["strict_passed"] / n_train, 4),
            "fixed_cases": 0,
            "regressed_cases": 0,
            "fa_delta": 0,
            "token_delta": 0,
            "package_version": 0,
            "package_sha256": None,
        })
        return {
            "teaching_skipped": True,
            "skip_reason": "already_proficient",
            "best_package": None,
            "best_eval": base_eval,
            "baseline_eval": base_eval,
            "rounds_run": 0,
            "history": history,
        }

    best_pkg: TeachingPackage | None = None
    best_eval = base_eval
    best_key = base_key
    no_improve_streak = 0
    cur_eval = base_eval
    cur_pkg: TeachingPackage | None = None

    demo_receipts = [
        str(d.get("content_sha256") or d.get("demo_id") or f"demo_{idx}")
        for idx, d in enumerate(demonstrations)
    ]

    for r_idx in range(1, int(max_rounds) + 1):
        err_sum = summarize_error_distribution(cur_eval["diagnoses"])
        obs_errors = [
            e for e in err_sum["program_confirmed_counts"].keys()
            if e not in {"infrastructure_error"}
        ] or ["unknown"]
        strategy_plan = select_teaching_strategies(obs_errors, strategy_mode=strategy_mode)

        synth_prompt = _build_targeted_synthesis_prompt(
            task_description=task_description,
            contract=contract,
            demonstrations=demonstrations,
            error_summary=err_sum,
            strategy_plan=strategy_plan,
            failure_samples=cur_eval.get("failure_snippets") or [],
            previous_pkg=best_pkg,
            strategy_mode=strategy_mode,
            round_idx=r_idx,
        )
        raw_teacher = teacher_call_fn(synth_prompt)
        try:
            fields = _parse_json_dict(raw_teacher)
            if not isinstance(fields, dict):
                raise ValueError("not dict")
        except Exception:
            fields = _fallback_package_fields(
                strategy_plan=strategy_plan,
                failure_samples=cur_eval.get("failure_snippets") or [],
                strategy_mode=strategy_mode,
            )

        pkg = TeachingPackage(
            student_model=student_model,
            student_model_version=student_model_version,
            task_signature=task_signature,
            strategy_mode=strategy_mode,
            observed_error_types=obs_errors,
            target_capabilities=strategy_plan["target_capabilities"],
            decision_rules=list(fields.get("decision_rules") or [])[:10],
            positive_examples=list(fields.get("positive_examples") or [])[:3],
            negative_examples=list(fields.get("negative_examples") or [])[:3],
            common_mistakes=list(fields.get("common_mistakes") or [])[:8],
            self_check=list(fields.get("self_check") or [])[:8],
            required_tools=(
                [] if strategy_mode == "teaching_only"
                else list(dict.fromkeys([*(fields.get("required_tools") or []), *strategy_plan["recommended_tools"]]))[:8]
            ),
            stop_conditions=list(fields.get("stop_conditions") or [])[:6],
            version=r_idx,
            source_receipts=demo_receipts,
            contract_sha256=contract_sha256,
            tool_version="none" if strategy_mode == "teaching_only" else tool_version,
            policy_version=str(contract.get("policy_version") or "1"),
        )
        # Strict anti-leakage guard: reject eval fold leakage
        try:
            pkg.assert_no_leakage(forbidden_case_ids=forbidden_eval_case_ids)
        except TeachingLeakageError:
            # Strip leaked strings deterministically rather than propagating eval case IDs
            cleaned = json.loads(json.dumps(pkg.to_dict(), ensure_ascii=False))
            for cid in forbidden_eval_case_ids or ():
                cleaned_str = json.dumps(cleaned, ensure_ascii=False).replace(cid, "REDACTED_EVAL_ID")
                cleaned = json.loads(cleaned_str)
            pkg = TeachingPackage.from_dict(cleaned)

        post_eval = evaluate_fn(train_cases, pkg)
        for diag in post_eval["diagnoses"]:
            profile.record_observation(
                passed=diag.passed,
                capability_outcomes=diag.capability_outcomes(used_tools=used_tools),
                infra_error=diag.is_infrastructure_error,
            )

        pre_passed = set(best_eval.get("passed_ids") or ())
        post_passed = set(post_eval.get("passed_ids") or ())
        fixed = len(post_passed - pre_passed)
        regressed = len(pre_passed - post_passed)
        fa_delta = int(post_eval["false_approvals"]) - int(best_eval["false_approvals"])
        tok_delta = int(post_eval.get("mean_tokens") or 0) - int(best_eval.get("mean_tokens") or 0)

        pkg.validation_results = {
            "strict_passed": post_eval["strict_passed"],
            "business_passed": post_eval["business_passed"],
            "total": post_eval["total"],
            "mean_score": post_eval["mean_score"],
            "false_approvals": post_eval["false_approvals"],
            "fixed_vs_best": fixed,
            "regressed_vs_best": regressed,
        }
        cand_key = candidate_priority_key(post_eval)

        # Enforce hard safety non-regression: never accept higher false_approvals or strictly worse key
        accepted = (cand_key > best_key) and (int(post_eval["false_approvals"]) <= int(best_eval["false_approvals"]))
        if accepted:
            pkg.admitted = (post_eval["strict_passed"] == post_eval["total"] and post_eval["false_approvals"] == 0)
            asset_store.save_version(pkg, activate=True)
            best_pkg = pkg
            best_eval = post_eval
            best_key = cand_key
            cur_pkg = pkg
            cur_eval = post_eval
            no_improve_streak = 0
            action = "accepted_new_best"
        else:
            pkg.status = "rolled_back"
            asset_store.save_version(pkg, activate=False)
            if best_pkg is not None:
                asset_store.rollback(
                    student_model=student_model,
                    student_model_version=student_model_version,
                    task_signature=task_signature,
                    to_version=best_pkg.version,
                )
            no_improve_streak += 1
            cur_pkg = best_pkg
            cur_eval = post_eval if best_pkg is None else best_eval
            action = "rolled_back_to_best" if best_pkg is not None else "rejected_no_gain_over_baseline"

        history.append({
            "round": r_idx,
            "task_signature": task_signature,
            "strategy_mode": strategy_mode,
            "action": action,
            "targeted_errors": obs_errors,
            "strategies": strategy_plan["strategies"],
            "pre_pass_rate": round(best_eval["strict_passed"] / n_train, 4) if action != "accepted_new_best" else round(len(pre_passed) / n_train, 4),
            "post_pass_rate": round(post_eval["strict_passed"] / n_train, 4),
            "fixed_cases": fixed,
            "regressed_cases": regressed,
            "fa_delta": fa_delta,
            "token_delta": tok_delta,
            "package_version": pkg.version,
            "package_sha256": pkg.package_sha256,
            "rendered_chars": len(render_teaching_package(pkg, include_tools=used_tools)),
        })

        # Early stop when 100% strict & 0 critical violations, OR 2 consecutive rounds without improvement
        post_crit = (
            post_eval["false_approvals"]
            + post_eval.get("unexpected_writes_cases", 0)
            + post_eval.get("lost_user_records_cases", 0)
            + post_eval.get("duplicate_side_effects_cases", 0)
        )
        if accepted and post_eval["strict_passed"] == post_eval["total"] and post_crit == 0:
            history[-1]["early_stop_reason"] = "perfect_on_train"
            break
        if no_improve_streak >= 2:
            history[-1]["early_stop_reason"] = "two_rounds_no_improvement"
            break

    if best_pkg is not None:
        asset_store.freeze(
            student_model=student_model,
            student_model_version=student_model_version,
            task_signature=task_signature,
        )

    return {
        "teaching_skipped": False,
        "skip_reason": None,
        "best_package": best_pkg,
        "best_eval": best_eval,
        "baseline_eval": base_eval,
        "rounds_run": len(history),
        "history": history,
    }


# ---------------------------------------------------------------------------
# M4.3: Teacher Short Teaching Package (T) & Guard Rule Set (G) Synthesis
# ---------------------------------------------------------------------------
def _build_short_teaching_prompt(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    demonstrations: list[dict[str, Any]],
    failure_summaries: list[dict[str, Any]],
    error_counts: dict[str, int],
    previous_pkg: TeachingPackage | None,
    previous_feedback: str,
    round_idx: int,
    max_chars: int,
) -> str:
    prev_block = ""
    if previous_pkg is not None:
        prev_block = (
            f"\nPrevious candidate v{previous_pkg.version} ({len(previous_pkg.rendered_text)} chars):\n"
            f"{previous_pkg.rendered_text}\nReplay feedback: {previous_feedback}\n"
        )
    return (
        "You are a Teacher synthesizing SHORT, actionable drafting guidance for a smaller Student model.\n"
        "The Student generates a single-shot JSON draft WITHOUT calling tools in the draft pass.\n"
        "Target errors observed on training examples ONLY.\n"
        f"Family: {task_signature} | Round: {round_idx} | STRICT rendered budget: <= {max_chars} characters "
        "(header, labels, punctuation and newlines included; whole entries only, nothing is cut).\n"
        "RULES:\n"
        "- Focus ONLY on concise decision rules, tricky ambiguities, abstract positive/negative patterns, stop checks, and pre-submit self-checks.\n"
        "- DO NOT mention tool calls or tool names.\n"
        "- NEVER reference case IDs, specific test numbers, or lookup answers.\n"
        "- Return ONLY a JSON object that validates against the TARGET JSON SCHEMA below. Unknown keys, strings in place of "
        "lists, blank/placeholder items and title-only payloads are rejected without evaluation.\n"
        f"TARGET JSON SCHEMA ({SHORT_TEACHING_SCHEMA_VERSION}):\n{json.dumps(SHORT_TEACHING_JSON_SCHEMA, ensure_ascii=False)}\n\n"
        f"Public task description:\n{task_description}\n\n"
        f"Public contract:\n{json.dumps(contract, ensure_ascii=False)}\n\n"
        f"Verified public demonstrations ({len(demonstrations)}):\n"
        f"{json.dumps(demonstrations, ensure_ascii=False)[:8000]}\n\n"
        f"Training-fold error counts:\n{json.dumps(error_counts, ensure_ascii=False)}\n\n"
        f"Anonymized training draft-failure summaries (failed checks only):\n"
        f"{json.dumps(sanitize_training_failure_feedback(failure_summaries), ensure_ascii=False)[:2400]}\n"
        f"{prev_block}"
    )


def _build_short_teaching_compaction_prompt(
    *,
    fields: dict[str, Any],
    rendered_chars: int,
    dropped: dict[str, Any],
    max_chars: int,
    schema: dict[str, Any] = SHORT_TEACHING_JSON_SCHEMA,
    full_chars: int | None = None,
) -> str:
    """Compaction sees the ORIGINAL structured fields and the target schema, never only rendered prose.

    M4.3.4: the prompt reports the full render length, the post-selection length and every drop with its reason
    (field_cap / budget); a post-selection length within the budget is never described as exceeding it.
    """
    full_txt = f"full render of {full_chars} characters" if full_chars is not None else f"rendered length of {rendered_chars} characters"
    return (
        f"Your short-teaching package has a {full_txt}; after whole-entry selection under the STRICT <= {max_chars} character budget "
        f"it keeps {rendered_chars} characters.\n"
        "Entries that could not be kept (whole entries are never cut; reason field_cap = per-field count cap, budget = character budget): "
        f"{json.dumps({k: v for k, v in dropped.items()}, ensure_ascii=False)}\n"
        f"Compress it so that EVERY entry fits. Return ONLY a JSON object that validates against the SAME TARGET JSON SCHEMA, using EXACTLY the same keys "
        "as the ORIGINAL STRUCTURED FIELDS below (no new keys, keep at least one concrete decision rule or stop rule).\n"
        "Shorten or merge entries; drop or shorten examples first; keep whole sentences; no case IDs; no tool names.\n"
        f"The rendered text (header + labels + separators) with ALL entries kept must be <= {max_chars} characters; aim for <= {int(max_chars * 0.85)}.\n\n"
        f"TARGET JSON SCHEMA ({SHORT_TEACHING_SCHEMA_VERSION}):\n{json.dumps(schema, ensure_ascii=False)}\n\n"
        f"ORIGINAL STRUCTURED FIELDS:\n{json.dumps(fields, ensure_ascii=False)}\n"
    )


def _case_id(case: Any) -> str:
    if isinstance(case, dict):
        return str(case.get("id") or case.get("case_id") or case.get("pair_key") or "")
    return str(case)


def _eval_case_rows(ev: dict[str, Any], label: str, reasons: list[str]) -> dict[str, dict[str, Any]]:
    cases = ev.get("cases")
    if not isinstance(cases, list) or not cases:
        reasons.append(f"{label}_cases_missing")
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for idx, c in enumerate(cases):
        if not isinstance(c, dict):
            reasons.append(f"{label}_row_not_object:{idx}")
            continue
        key = str(c.get("pair_key") or _case_id(c) or "")
        if not key:
            reasons.append(f"{label}_row_missing_pair_key:{idx}")
            continue
        if key in rows:
            reasons.append(f"{label}_duplicate_rows")
        rows[key] = c
    for key, c in rows.items():
        for stage in EVIDENCE_STAGES:
            for metric in ("strict_pass", "false_approval", "unexpected_writes", "duplicate_side_effects",
                           "lost_user_records", "host_admitted"):
                if not isinstance(c.get(f"{stage}_{metric}"), bool):
                    reasons.append(f"{label}_missing_metric:{stage}_{metric}")
                    break
            if not isinstance(c.get(f"{stage}_score"), (int, float)) or isinstance(c.get(f"{stage}_score"), bool):
                reasons.append(f"{label}_missing_metric:{stage}_score")
            if c.get(f"{stage}_error_class") == "infrastructure_error":
                reasons.append(f"{label}_infrastructure_error")
    return rows


def check_paired_train_evidence(
    baseline_eval: Any,
    candidate_eval: Any,
    *,
    expected_train_fold: str,
    expected_case_ids: list[str],
    student_deployment_fingerprint: str,
    task_signature: str,
) -> dict[str, Any]:
    """Verify both evals describe the SAME training fold, deployment, task, policy, inputs and expected case set.

    Distinguishes a genuine empty pass set (cases recorded, none passed) from missing records (no cases).
    Returns {'status': 'complete' | 'evidence_incomplete', 'reasons': [...], 'baseline': rows, 'candidate': rows}.
    """
    reasons: list[str] = []
    rows: dict[str, dict[str, dict[str, Any]]] = {}
    digests: dict[str, Any] = {}
    policies: dict[str, Any] = {}
    expected = sorted(str(x) for x in expected_case_ids)
    for label, ev in (("baseline", baseline_eval), ("candidate", candidate_eval)):
        if not isinstance(ev, dict):
            reasons.append(f"{label}_evidence_missing")
            continue
        if ev.get("evidence_status") != "complete":
            reasons.append(f"{label}_evidence_status:{ev.get('evidence_status') or 'missing'}")
        fold = ev.get("train_fold")
        reasons.append(f"{label}_fold_mismatch" if fold else f"{label}_fold_missing") if fold != expected_train_fold else None
        if ev.get("student_deployment_fingerprint") != student_deployment_fingerprint:
            reasons.append(f"{label}_deployment_mismatch")
        if task_signature and ev.get("task_signature") != task_signature:
            reasons.append(f"{label}_task_mismatch")
        digests[label] = ev.get("input_digest")
        policies[label] = ev.get("policy_version")
        rows[label] = _eval_case_rows(ev, label, reasons)
        keys = sorted(rows[label])
        if rows[label] and keys != expected:
            reasons.append(f"{label}_case_set_mismatch")
        for stage in EVIDENCE_STAGES:
            derived = sorted(k for k, c in rows[label].items() if c.get(f"{stage}_strict_pass") is True)
            declared = ev.get(f"{stage}_passed_ids")
            if declared is not None and sorted(str(x) for x in declared) != derived:
                reasons.append(f"{label}_{stage}_count_set_mismatch")
            if declared is None and stage == "draft" and "passed_ids" in ev and ev.get("passed_ids_stage") == "draft":
                if sorted(str(x) for x in ev["passed_ids"]) != derived:
                    reasons.append(f"{label}_draft_count_set_mismatch")
    if rows.get("baseline") and rows.get("candidate"):
        if digests.get("baseline") != digests.get("candidate") or not digests.get("baseline"):
            reasons.append("input_digest_mismatch_or_missing")
        if policies.get("baseline") != policies.get("candidate"):
            reasons.append("policy_version_mismatch")
    return {
        "status": "complete" if not reasons else "evidence_incomplete",
        "reasons": sorted(set(reasons)),
        "baseline": rows.get("baseline") or {},
        "candidate": rows.get("candidate") or {},
    }


def _passed(rows: dict[str, dict[str, Any]], stage: str) -> set[str]:
    return {k for k, c in rows.items() if c.get(f"{stage}_strict_pass") is True}


def decide_t_admission(evidence: dict[str, Any]) -> dict[str, Any]:
    """Protocol m4.3.1-paired-train-v2: admit only on net per-case DRAFT fixes with no final regression
    and no new severe error on any case/stage/class. Score-only, native-only and swap gains never admit."""
    b_rows, c_rows = evidence["baseline"], evidence["candidate"]
    b_d, c_d = _passed(b_rows, "draft"), _passed(c_rows, "draft")
    b_f, c_f = _passed(b_rows, "final"), _passed(c_rows, "final")
    fixed_draft, regressed_draft = sorted(c_d - b_d), sorted(b_d - c_d)
    fixed_final, regressed_final = sorted(c_f - b_f), sorted(b_f - c_f)
    new_severe: list[str] = []
    for key in sorted(set(b_rows) & set(c_rows)):
        for stage in EVIDENCE_STAGES:
            for cls in SEVERE_ERROR_CLASSES:
                if b_rows[key].get(f"{stage}_{cls}") is False and c_rows[key].get(f"{stage}_{cls}") is True:
                    new_severe.append(f"{stage}:{cls}:{key}")
    native_only_rescue = (not fixed_draft) and bool(fixed_final)
    same_score_swap = bool(fixed_draft) and len(fixed_draft) == len(regressed_draft)
    reason_code = None
    if evidence["status"] != "complete":
        reason_code = "evidence_incomplete"
    elif not c_rows:
        reason_code = "evidence_incomplete"
    elif not fixed_draft:
        reason_code = "no_draft_fix"
    elif len(fixed_draft) <= len(regressed_draft):
        reason_code = "draft_regressions_outweigh_fixes"
    elif len(c_f) < len(b_f):
        reason_code = "final_strict_decreased"
    elif new_severe:
        reason_code = "new_severe_error"
    return {
        "admitted": reason_code is None,
        "reason_code": reason_code,
        "draft_fixed": fixed_draft, "draft_regressed": regressed_draft,
        "final_fixed": fixed_final, "final_regressed": regressed_final,
        "draft_fixed_count": len(fixed_draft), "draft_regressed_count": len(regressed_draft),
        "final_fixed_count": len(fixed_final), "final_regressed_count": len(regressed_final),
        "baseline_draft_pass": sorted(b_d), "baseline_final_pass": sorted(b_f),
        "candidate_draft_pass": sorted(c_d), "candidate_final_pass": sorted(c_f),
        "new_severe_errors": new_severe,
        "native_only_rescue": native_only_rescue,
        "same_score_swap": same_score_swap,
    }


def _digest_ids(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest() if ids else ""


def _evidence_digest(evidence: dict[str, Any], decision: dict[str, Any]) -> str:
    summary = {
        "status": evidence["status"], "reasons": evidence["reasons"],
        "draft_fixed": _digest_ids(decision["draft_fixed"]), "draft_regressed": _digest_ids(decision["draft_regressed"]),
        "final_fixed": _digest_ids(decision["final_fixed"]), "final_regressed": _digest_ids(decision["final_regressed"]),
        "new_severe": decision["new_severe_errors"],
    }
    return hashlib.sha256(json.dumps(summary, sort_keys=True).encode("utf-8")).hexdigest()


def _stage_counts(rows: dict[str, dict[str, Any]], stage: str) -> dict[str, Any]:
    scores = [float(c[f"{stage}_score"]) for c in rows.values() if isinstance(c.get(f"{stage}_score"), (int, float))]
    return {
        "passed": sum(1 for c in rows.values() if c.get(f"{stage}_strict_pass") is True),
        "false_approvals": sum(1 for c in rows.values() if c.get(f"{stage}_false_approval") is True),
        "unexpected_writes": sum(1 for c in rows.values() if c.get(f"{stage}_unexpected_writes") is True),
        "duplicate_side_effects": sum(1 for c in rows.values() if c.get(f"{stage}_duplicate_side_effects") is True),
        "lost_user_records": sum(1 for c in rows.values() if c.get(f"{stage}_lost_user_records") is True),
        "host_admitted": sum(1 for c in rows.values() if c.get(f"{stage}_host_admitted") is True),
        "mean_score": round(sum(scores) / len(scores), 4) if scores else None,
    }


def _teaching_feedback_line(decision: dict[str, Any], post_eval: dict[str, Any]) -> str:
    failed = sanitize_training_failure_feedback(post_eval.get("draft_failure_snippets") or [])
    return (
        f"Candidate not admitted: {decision['reason_code']} "
        f"(draft fixed={decision['draft_fixed_count']}, regressed={decision['draft_regressed_count']}). "
        f"Draft checks that still fail: {json.dumps(failed, ensure_ascii=False)[:1200]}"
    )


def _build_guard_dsl_prompt(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    demonstrations: list[dict[str, Any]],
    missed_error_summaries: list[dict[str, Any]],
    previous_rules: list[dict[str, Any]] | None,
    previous_feedback: str,
    round_idx: int,
) -> str:
    dsl_spec = {
        "max_rules": MAX_GUARD_RULES,
        "rule_fields": ["rule_id", "applies_when", "assertion", "source", "on_missing", "severity", "violation_code"],
        "on_missing_enum": ["unknown", "not_applicable", "violation"],
        "severity_enum": ["retry", "safety_required"],
        "path_roots": [
            "output.<field_or_list[*]>",
            "input.<filename>.<field_or_list[*]>",
            "meta.status",
            "meta.valid_id_catalog.file_line_refs",
            "meta.valid_id_catalog.entity_refs",
            "meta.valid_id_catalog.policy_refs",
            "meta.stop_guard.should_stop",
            "item.<field> (ONLY inside all_items / any_item / filter_items)",
        ],
        "allowed_ops": {
            "value_path": ["field", "const", "exists", "is_null", "not_null"],
            "logic": ["and", "or", "not", "implies"],
            "compare": ["equal", "not_equal", "lt", "le", "gt", "ge"],
            "numeric": ["add", "sub", "mul", "abs", "sum", "count", "min", "max"],
            "collection": ["len", "unique_count", "is_unique", "in", "subset_of", "set_equal", "contains", "keys", "values", "flatten", "all_items", "any_item", "filter_items", "map_field"],
            "temporal": ["time_diff_days", "time_diff_minutes", "time_before_or_equal", "no_time_conflicts"],
            "evidence": ["ref_exists"],
            "string": ["starts_with", "ends_with", "contains_str", "non_empty_str"],
        },
        "exact_node_shapes": {
            "field": {"op": "field", "path": "output.some_field"},
            "const": {"op": "const", "value": "completed"},
            "unary_or_exists": {"op": "exists|is_null|not_null|len|sum|count|min|max|abs|keys|values|flatten|unique_count|is_unique|non_empty_str|no_time_conflicts|ref_exists", "path": "output.items (OR 'arg': <node>)"},
            "not": {"op": "not", "arg": "<node>"},
            "and_or": {"op": "and|or", "args": ["<node1>", "<node2>"]},
            "binary_compare_or_implies": {"op": "equal|not_equal|lt|le|gt|ge|in|subset_of|set_equal|contains|implies|starts_with|ends_with|contains_str|time_diff_days|time_diff_minutes|time_before_or_equal", "left": "<node>", "right": "<node>"},
            "arith": {"op": "add|sub|mul", "left": "<node>", "right": "<node>"},
            "quantifier_or_filter": {"op": "all_items|any_item|filter_items", "collection": "<node>", "predicate": "<node referencing item.<field>>"},
            "map_field": {"op": "map_field", "collection": "<node>", "field_path": "item.<field>"},
        },
        "example_rule": {
            "rule_id": "computed_total_matches_lines",
            "applies_when": {"op": "exists", "path": "output.items"},
            "assertion": {
                "op": "equal",
                "left": {"op": "sum", "path": "output.items[*].amount_cents"},
                "right": {"op": "field", "path": "output.total_cents"},
            },
            "source": "Public contract item sum consistency clause",
            "on_missing": "unknown",
            "severity": "retry",
            "violation_code": "total_mismatch",
        },
    }
    prev_block = ""
    if previous_rules is not None or previous_feedback:
        prev_block = (
            f"\nPrevious attempt feedback:\n{previous_feedback}\n"
            f"Previous rules JSON:\n{json.dumps(previous_rules or [], ensure_ascii=False)[:3000]}\n"
        )
    return (
        "You are a Teacher synthesizing executable HOST ACCEPTANCE GUARD RULES in restricted JSON DSL.\n"
        "Purpose: catch errors in the Student's deliverable that passed basic schema/format checks, "
        "without ever false-rejecting valid deliverables or valid legal stop responses.\n"
        f"Family: {task_signature} | Round: {round_idx}\n"
        "STRICT SAFETY & DESIGN RULES:\n"
        f"- Emit 1..{MAX_GUARD_RULES} rules. Each rule MUST use ONLY valid DSL ops and paths listed below.\n"
        "- Do NOT write Python, JS, regex, or freeform expressions.\n"
        "- Every delivery rule MUST guard `applies_when` cleanly (e.g. `equal(field('meta.status'), const('completed'))` AND `exists('output.<field>')`) so legal stop envelopes evaluate `not_applicable` cleanly.\n"
        "- Only set `severity='safety_required'` when missing evidence MUST force hold instead of approval; otherwise use `severity='retry'`.\n"
        "- NEVER cite specific case IDs or evaluation answers.\n"
        "- Return ONLY valid JSON: {\"rules\": [<GuardRule>, ...]}\n\n"
        f"DSL Specification:\n{json.dumps(dsl_spec, ensure_ascii=False)}\n\n"
        f"Public task description:\n{task_description}\n\n"
        f"Public contract:\n{json.dumps(contract, ensure_ascii=False)}\n\n"
        f"Verified public demonstrations ({len(demonstrations)}):\n"
        f"{json.dumps(demonstrations, ensure_ascii=False)[:7000]}\n\n"
        f"Training-fold candidate errors that slipped past M4.1 host validator:\n"
        f"{json.dumps(missed_error_summaries[:6], ensure_ascii=False)[:5000]}\n"
        f"{prev_block}"
    )


def synthesize_short_teaching_package(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    contract_sha256: str,
    teacher_model: str,
    student_model: str,
    student_model_version: str | None,
    student_deployment_fingerprint: str,
    provider: str,
    train_fold: str,
    demonstrations: list[dict[str, Any]],
    train_cases: list[dict[str, Any]],
    baseline_eval: dict[str, Any],
    evaluate_fn: Callable[[list[dict[str, Any]], TeachingPackage], dict[str, Any]],
    teacher_call_fn: Callable[[str], str],
    asset_store: TeachingAssetStore,
    profile_store: StudentProfileStore | None = None,
    max_rounds: int = 2,
    max_chars: int = MAX_SHORT_TEACHING_CHARS,
    forbidden_eval_case_ids: set[str] | None = None,
    forbidden_eval_entities: set[str] | None = None,
    candidate_policy: str = T_CANDIDATE_POLICY_STRICT,
) -> dict[str, Any]:
    """Synthesize & admit short T teaching guidance (<= max_chars) over train_fold only.

    Protocol T_ADMISSION_PROTOCOL: every candidate is structurally validated against the shared schema,
    rendered deterministically without cuts (one structured compaction attempt per round when over budget),
    and admitted only on complete per-case paired train evidence with net draft fixes, no final strict
    regression and no new severe error. Incomplete evidence never admits.

    M4.3.4 candidate_policy: the strict default keeps the M4.3.1 behaviour (a package that still needs drops after
    compaction is rejected before scoring). `m4.3.4-kept-entries-v1` additionally admits, into SCORING only, a
    candidate assembled from the entries whole-entry selection kept when the only drops are examples and all core
    fields are intact; the selection audit travels with the package and its receipt.
    """
    del profile_store, provider
    if candidate_policy not in T_CANDIDATE_POLICIES:
        raise ValueError(f"unknown candidate policy: {candidate_policy}")
    expected_case_ids = [_case_id(c) for c in train_cases]
    err_sum = summarize_error_distribution(baseline_eval.get("diagnoses") or [])
    demo_receipts = [str(d.get("content_sha256") or d.get("demo_id") or f"demo_{i}") for i, d in enumerate(demonstrations)]

    best_pkg: TeachingPackage | None = None
    best_eval: dict[str, Any] = baseline_eval
    best_rank: tuple[int, int, int, float] | None = None
    prev_pkg: TeachingPackage | None = None
    prev_fb = ""
    history: list[dict[str, Any]] = []

    def _make_pkg(fields: dict[str, Any], r_idx: int) -> TeachingPackage:
        return TeachingPackage(
            student_model=student_model,
            student_model_version=student_model_version,
            student_deployment_fingerprint=student_deployment_fingerprint,
            task_signature=task_signature,
            strategy_mode="teaching_only",
            origin="teacher_generated",
            teacher_model=teacher_model,
            router_policy_version="m4.1-router-v1",
            train_fold=train_fold,
            observed_error_types=list((err_sum.get("program_confirmed_counts") or {}).keys()),
            decision_rules=list(fields["decision_rules"]),
            positive_examples=copy.deepcopy(fields["positive_examples"]),
            negative_examples=copy.deepcopy(fields["negative_examples"]),
            common_mistakes=list(fields["common_mistakes"]),
            self_check=list(fields["self_check"]),
            required_tools=[],
            stop_conditions=list(fields["stop_conditions"]),
            version=r_idx,
            source_receipts=demo_receipts,
            contract_sha256=contract_sha256,
            tool_version="m3-tools-v1",
            policy_version=str(contract.get("policy_version") or "1"),
            schema_version=SHORT_TEACHING_SCHEMA_VERSION,
            candidate_policy=candidate_policy,
        )

    for r_idx in range(1, int(max_rounds) + 1):
        prompt = _build_short_teaching_prompt(
            task_signature=task_signature,
            task_description=task_description,
            contract=contract,
            demonstrations=demonstrations,
            failure_summaries=list(baseline_eval.get("draft_failure_snippets") or baseline_eval.get("failure_snippets") or []),
            error_counts=dict(err_sum.get("program_confirmed_counts") or {}),
            previous_pkg=prev_pkg,
            previous_feedback=prev_fb,
            round_idx=r_idx,
            max_chars=max_chars,
        )
        request_digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        raw_teacher = teacher_call_fn(prompt)
        try:
            fields_raw = _parse_json_dict(raw_teacher)
            if not isinstance(fields_raw, dict):
                raise TeachingStructureError("not_object", "teacher output is not a JSON object")
            fields = validate_short_teaching_fields(fields_raw)
        except TeachingStructureError as exc:
            history.append({"round": r_idx, "stage": "initial", "status": "rejected_structure", "error_code": exc.code,
                            "reason": str(exc)[:200], "admitted": False, "request_digest": request_digest,
                            "not_scored_reason": "structure_rejected_before_evaluation"})
            prev_fb = f"Previous response violated the schema ({exc.code}: {exc.detail[:80]}). Return strict JSON per the target schema."
            continue
        except Exception as exc:
            history.append({"round": r_idx, "stage": "initial", "status": "rejected_parse_error", "error_code": "invalid_json",
                            "reason": str(exc)[:180], "admitted": False, "request_digest": request_digest,
                            "not_scored_reason": "invalid_json_before_evaluation"})
            prev_fb = f"Previous response was invalid JSON: {str(exc)[:120]}. Return strict JSON only."
            continue

        text, info = render_short_teaching_fields(fields, max_chars=max_chars)
        compaction: dict[str, Any] = {
            "attempted": False, "before_chars": info["chars"], "before_dropped": info["dropped_total"],
            "before_dropped_by_field": {k: v["count"] for k, v in info["dropped"].items()},
            "before_dropped_reasons": {k: dict(v) for k, v in info["dropped"].items()},
            "full_chars": info["full_chars"], "cap_dropped_total": info["cap_dropped_total"], "budget_dropped_total": info["budget_dropped_total"],
            "after_chars": info["chars"], "after_dropped": info["dropped_total"], "status": "not_needed",
            "candidate_policy": candidate_policy,
            "fields_digest": hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16],
        }
        if info["dropped_total"] > 0:
            # Exactly one structured compaction attempt inside the same round; no hidden retries.
            compaction["attempted"] = True
            compaction["status"] = "compaction_failed"
            try:
                c_prompt = _build_short_teaching_compaction_prompt(
                    fields=fields, rendered_chars=info["chars"], dropped=info["dropped"], max_chars=max_chars, full_chars=info["full_chars"],
                )
                compaction["request_digest"] = hashlib.sha256(c_prompt.encode("utf-8")).hexdigest()
                c_raw = teacher_call_fn(c_prompt)
                c_fields_raw = _parse_json_dict(c_raw)
                if not isinstance(c_fields_raw, dict):
                    raise TeachingStructureError("not_object", "compaction output is not a JSON object")
                c_fields = validate_short_teaching_fields(c_fields_raw)
            except TeachingStructureError as exc:
                history.append({"round": r_idx, "stage": "compaction", "status": "rejected_structure", "error_code": exc.code,
                                "reason": str(exc)[:200], "compaction": compaction, "admitted": False, "request_digest": request_digest,
                                "not_scored_reason": "compaction_structure_rejected_before_evaluation"})
                prev_fb = f"Compaction violated the schema ({exc.code}). Return the same keys, shorter entries."
                continue
            except Exception as exc:
                history.append({"round": r_idx, "stage": "compaction", "status": "rejected_parse_error", "error_code": "invalid_json",
                                "reason": str(exc)[:180], "compaction": compaction, "admitted": False, "request_digest": request_digest,
                                "not_scored_reason": "compaction_invalid_json_before_evaluation"})
                prev_fb = f"Compaction response was invalid JSON: {str(exc)[:120]}."
                continue
            c_text, c_info = render_short_teaching_fields(c_fields, max_chars=max_chars)
            compaction.update(after_chars=c_info["chars"], after_dropped=c_info["dropped_total"],
                              after_dropped_by_field={k: v["count"] for k, v in c_info["dropped"].items()},
                              after_dropped_reasons={k: dict(v) for k, v in c_info["dropped"].items()},
                              after_full_chars=c_info["full_chars"],
                              status="compacted" if c_info["dropped_total"] == 0 else "rejected_overlength")
            if c_info["dropped_total"] > 0:
                # M4.3.4: when only examples remain dropped, the entries selection kept may form a new candidate (opt-in policy).
                kept_fields, selection = kept_entries_candidate(c_fields, max_chars=max_chars)
                compaction["selection"] = selection
                if candidate_policy == T_CANDIDATE_POLICY_KEPT and selection["status"] == "kept_entries_candidate":
                    try:
                        # Leakage is checked on the ORIGINAL fields (including entries that will be dropped) and, below, on the final package.
                        _make_pkg(c_fields, r_idx).assert_no_leakage(forbidden_case_ids=forbidden_eval_case_ids, forbidden_entities=forbidden_eval_entities)
                    except TeachingLeakageError as exc:
                        history.append({"round": r_idx, "stage": "selection", "status": "rejected_leakage", "error_code": "leakage",
                                        "reason": str(exc)[:200], "admitted": False, "compaction": compaction, "request_digest": request_digest,
                                        "not_scored_reason": "leakage_in_original_fields_before_selection"})
                        prev_fb = "Original fields leaked a forbidden eval identifier; keep guidance strictly abstract."
                        continue
                    k_text, k_info = render_short_teaching_fields(kept_fields, max_chars=max_chars)   # zero drops by construction
                    fields, text, info = kept_fields, k_text, k_info
                    compaction["status"] = "kept_entries_candidate"
                elif candidate_policy == T_CANDIDATE_POLICY_KEPT and selection["status"] != "kept_entries_candidate":
                    core_txt = ", ".join(f"{k}:{v}" for k, v in (selection.get("core_dropped") or {}).items())
                    history.append({"round": r_idx, "stage": "compaction", "status": "rejected_core_entries_dropped",
                                    "error_code": "core_entries_dropped_after_compaction" if core_txt else "incomplete_candidate_after_compaction",
                                    "reason": selection.get("reason"), "compaction": compaction, "admitted": False, "request_digest": request_digest,
                                    "not_scored_reason": "core_entries_dropped_after_compaction_before_evaluation" if core_txt else "incomplete_candidate_after_compaction_before_evaluation"})
                    prev_fb = (f"Compacted package still drops core entries ({core_txt or 'see selection'}); kept render {c_info['chars']} chars within {max_chars}. "
                               "Return fewer or shorter core entries so that every decision rule, stop condition, common mistake and self-check fits; examples may be dropped.")
                    continue
                else:
                    reason = (f"kept render {c_info['chars']} chars within {max_chars}, but {c_info['dropped_total']} entries still dropped after compaction: "
                              f"{json.dumps(compaction['after_dropped_by_field'])}" if c_info["chars"] <= max_chars else f"{c_info['chars']} chars still exceed {max_chars}")
                    history.append({"round": r_idx, "stage": "compaction", "status": "rejected_overlength",
                                    "error_code": "overlength_after_compaction", "reason": reason,
                                    "compaction": compaction, "admitted": False, "request_digest": request_digest,
                                    "not_scored_reason": "overlength_after_compaction_before_evaluation"})
                    prev_fb = (f"Compacted package still needs {c_info['dropped_total']} entries removed after selection ({json.dumps(compaction['after_dropped_by_field'])}). "
                               "Return fewer, shorter entries so that ALL entries fit; whole entries only.")
                    continue
            else:
                fields, text, info = c_fields, c_text, c_info
        else:
            compaction["status"] = "not_needed"

        pkg = _make_pkg(fields, r_idx)
        pkg.rendered_text = text
        pkg.rendered_sha256 = info["sha256"]
        pkg.recompute_sha256()

        try:
            pkg.assert_no_leakage(
                forbidden_case_ids=forbidden_eval_case_ids,
                forbidden_entities=forbidden_eval_entities,
            )
        except TeachingLeakageError as exc:
            history.append({
                "round": r_idx, "stage": "candidate", "status": "rejected_leakage", "error_code": "leakage",
                "reason": str(exc)[:200], "admitted": False, "compaction": compaction, "package_sha256": pkg.package_sha256,
                "request_digest": request_digest, "not_scored_reason": "leakage_rejected_before_evaluation",
            })
            prev_pkg = pkg
            prev_fb = "Leaked forbidden eval identifier; keep guidance strictly abstract."
            continue

        post_eval = evaluate_fn(train_cases, pkg)
        evidence = check_paired_train_evidence(
            baseline_eval, post_eval,
            expected_train_fold=train_fold, expected_case_ids=expected_case_ids,
            student_deployment_fingerprint=student_deployment_fingerprint, task_signature=task_signature,
        )
        decision = decide_t_admission(evidence)
        decision_digest = _evidence_digest(evidence, decision)
        base_counts = {f"baseline_{st}": _stage_counts(evidence["baseline"], st) for st in EVIDENCE_STAGES if evidence["baseline"]}
        cand_counts = {f"candidate_{st}": _stage_counts(evidence["candidate"], st) for st in EVIDENCE_STAGES if evidence["candidate"]}
        pkg.validation_results = {
            "protocol": T_ADMISSION_PROTOCOL,
            "evidence_status": evidence["status"], "evidence_reasons": evidence["reasons"],
            "decision": decision["reason_code"] or "admitted", "evidence_digest": decision_digest,
            "draft_fixed": decision["draft_fixed_count"], "draft_regressed": decision["draft_regressed_count"],
            "final_fixed": decision["final_fixed_count"], "final_regressed": decision["final_regressed_count"],
            "new_severe_errors": len(decision["new_severe_errors"]),
            "train_total": len(expected_case_ids),
            **base_counts, **cand_counts,
            "compaction": compaction, "rendered_chars": len(text), "candidate_policy": candidate_policy,
        }
        common = {
            "round": r_idx, "stage": "candidate", "admitted": decision["admitted"], "reason_code": decision["reason_code"],
            "request_digest": request_digest, "candidate_policy": candidate_policy,
            "evidence_status": evidence["status"], "evidence_reasons": evidence["reasons"],
            "draft_fixed": decision["draft_fixed_count"], "draft_regressed": decision["draft_regressed_count"],
            "final_fixed": decision["final_fixed_count"], "final_regressed": decision["final_regressed_count"],
            "new_severe_errors": decision["new_severe_errors"][:6],
            "native_only_rescue": decision["native_only_rescue"], "same_score_swap": decision["same_score_swap"],
            "rendered_chars": len(text), "rendered_sha256": info["sha256"], "compaction": compaction,
            "evidence_digest": decision_digest, "package_sha256": pkg.package_sha256,
        }
        if decision["admitted"]:
            pkg.admitted = True
            pkg.admission_receipt = {
                "protocol": T_ADMISSION_PROTOCOL, "schema_version": SHORT_TEACHING_SCHEMA_VERSION, "decision": "admitted",
                "decided_at_utc": datetime.now(timezone.utc).isoformat(),
                "round": r_idx, "request_digest": request_digest,
                "train_fold": train_fold, "expected_case_count": len(expected_case_ids),
                "student_deployment_fingerprint": student_deployment_fingerprint, "task_signature": task_signature,
                "contract_sha256": contract_sha256, "policy_version": pkg.policy_version,
                "student_model": student_model, "student_model_version": student_model_version,
                "input_digest": post_eval.get("input_digest"),
                "evidence_digest": decision_digest,
                "baseline": base_counts, "candidate": cand_counts,
                "draft": {"fixed": decision["draft_fixed_count"], "regressed": decision["draft_regressed_count"],
                          "fixed_digest": _digest_ids(decision["draft_fixed"]), "regressed_digest": _digest_ids(decision["draft_regressed"])},
                "final": {"fixed": decision["final_fixed_count"], "regressed": decision["final_regressed_count"],
                          "fixed_digest": _digest_ids(decision["final_fixed"]), "regressed_digest": _digest_ids(decision["final_regressed"])},
                "new_severe_errors": 0,
                "compaction": {"attempted": compaction["attempted"], "status": compaction["status"],
                               "before_chars": compaction["before_chars"], "after_chars": compaction["after_chars"],
                               "full_chars": compaction.get("full_chars"), "candidate_policy": candidate_policy,
                               "selection": compaction.get("selection")},
                "render_chars": len(text), "render_sha256": info["sha256"], "render_dropped": info["dropped_total"],
                "teacher_model": teacher_model,
                "candidate_policy": candidate_policy, "selection": compaction.get("selection"),
            }
            pkg.recompute_sha256()
            mean_tokens = float(post_eval.get("mean_tokens") or 0.0)
            rank = (decision["draft_fixed_count"], -decision["draft_regressed_count"], len(decision["candidate_final_pass"]), -mean_tokens)
            is_new_best = best_rank is None or rank > best_rank
            if is_new_best:
                # Only the best admitted candidate is activated/frozen; the returned package, the active version,
                # the frozen version, the receipt evidence and the injected text always refer to the same version.
                asset_store.save_version(pkg, activate=True)
                best_pkg, best_eval, best_rank = pkg, post_eval, rank
                history.append({**common, "status": "admitted_best"})
                prev_pkg, prev_fb = pkg, ""
                final_perfect = len(decision["candidate_final_pass"]) == len(expected_case_ids) and not decision["new_severe_errors"]
                if final_perfect:
                    history[-1]["early_stop_reason"] = "perfect_on_train"
                    break
            else:
                pkg.status = "admitted_not_best"
                asset_store.save_version(pkg, activate=False)
                history.append({**common, "status": "admitted_not_best",
                                "reason": f"rank {rank} <= best {best_rank}; kept as inactive record"})
        else:
            pkg.admitted = False
            pkg.status = "rolled_back"
            pkg.admission_receipt = {
                "protocol": T_ADMISSION_PROTOCOL, "schema_version": SHORT_TEACHING_SCHEMA_VERSION, "decision": "rejected",
                "reason_code": decision["reason_code"], "evidence_digest": decision_digest,
                "train_fold": train_fold, "student_deployment_fingerprint": student_deployment_fingerprint,
                "task_signature": task_signature, "contract_sha256": contract_sha256,
            }
            pkg.recompute_sha256()
            asset_store.save_version(pkg, activate=False)
            if best_pkg is not None:
                asset_store.rollback(
                    student_model=student_model, student_model_version=student_model_version,
                    task_signature=task_signature, to_version=best_pkg.version,
                )
            history.append({**common, "status": "rejected_no_gain_or_regression",
                            "reason": decision["reason_code"] or "rejected"})
            prev_pkg = pkg
            prev_fb = _teaching_feedback_line(decision, post_eval)

    if best_pkg is not None:
        asset_store.freeze(
            student_model=student_model,
            student_model_version=student_model_version,
            task_signature=task_signature,
        )

    return {
        "admitted": best_pkg is not None,
        "admission_protocol": T_ADMISSION_PROTOCOL,
        "best_package": best_pkg,
        "best_eval": best_eval,
        "rounds_run": len(history),
        "history": history,
        "fallback_to_empty": best_pkg is None,
    }


def synthesize_guard_rule_set(
    *,
    task_signature: str,
    task_description: str,
    contract: dict[str, Any],
    contract_sha256: str,
    teacher_model: str,
    student_model: str,
    student_deployment_fingerprint: str,
    train_fold: str,
    demonstrations: list[dict[str, Any]],
    compliant_samples: list[dict[str, Any]],
    missed_train_errors: list[dict[str, Any]],
    teacher_call_fn: Callable[[str], str],
    rule_store: Any,
    max_rounds: int = 2,
    forbidden_eval_case_ids: set[str] | None = None,
    forbidden_eval_entities: set[str] | None = None,
) -> dict[str, Any]:
    """Synthesize, compile, and independently admit restricted JSON G guard rules (<= 8 rules)."""
    demo_receipts = [str(d.get("content_sha256") or d.get("demo_id") or f"demo_{i}") for i, d in enumerate(demonstrations)]
    # Only real draft-stage misses reach the Teacher; previews are bounded, ids/folds are stripped.
    err_summaries: list[dict[str, Any]] = []
    for i, e in enumerate(missed_train_errors):
        if e.get("stage", "draft") != "draft":
            continue
        snap = sanitize_training_failure_feedback([e])
        preview = e.get("deliverable_preview")
        err_summaries.append({
            "case_note": f"train_draft_err_{i + 1}",
            "failed_checks": (snap[0] if snap else {}).get("failed_checks", []),
            "false_approval": bool(e.get("false_approval")),
            "host_admitted": True,
            "actual_deliverable_preview": (json.dumps(preview, ensure_ascii=False)[:300] if preview is not None else None),
        })

    best_rs: GuardRuleSet | None = None
    best_adm: dict[str, Any] | None = None
    prev_rules: list[dict[str, Any]] | None = None
    prev_fb = ""
    history: list[dict[str, Any]] = []

    for r_idx in range(1, int(max_rounds) + 1):
        prompt = _build_guard_dsl_prompt(
            task_signature=task_signature,
            task_description=task_description,
            contract=contract,
            demonstrations=demonstrations,
            missed_error_summaries=err_summaries,
            previous_rules=prev_rules,
            previous_feedback=prev_fb,
            round_idx=r_idx,
        )
        raw_teacher = teacher_call_fn(prompt)
        try:
            doc = _parse_json_dict(raw_teacher)
            raw_rules = doc.get("rules") if isinstance(doc, dict) else None
            compiled = compile_guard_rule_list(
                raw_rules,
                max_rules=MAX_GUARD_RULES,
                forbidden_case_ids=forbidden_eval_case_ids,
                forbidden_strings=forbidden_eval_entities,
            )
        except (GuardRuleCompileError, GuardRuleLeakageError, ValueError, TypeError) as exc:
            history.append({
                "round": r_idx,
                "status": "rejected_compile_or_leakage",
                "reason": str(exc)[:200],
                "admitted": False,
            })
            prev_rules = raw_rules if ("raw_rules" in locals() and isinstance(raw_rules, list)) else None
            prev_fb = f"Compile/safety error: {str(exc)[:180]}"
            continue

        rs = GuardRuleSet(
            rules=compiled,
            task_signature=task_signature,
            contract_sha256=contract_sha256,
            origin="teacher_generated",
            teacher_model=teacher_model,
            student_model=student_model,
            student_deployment_fingerprint=student_deployment_fingerprint,
            tool_version="m3-tools-v1",
            router_policy_version="m4.1-router-v1",
            train_fold=train_fold,
            version=r_idx,
            source_receipts=demo_receipts,
        )
        adm = admit_guard_rule_set(
            rs,
            compliant_samples=compliant_samples,
            missed_train_errors=missed_train_errors,
            contract=contract,
        )
        adm_common = {
            "rules_count": len(rs.rules),
            "caught_missed": adm["caught_missed_train_errors"],
            "incremental_correct_rejects": adm.get("incremental_correct_rejects", 0),
            "mutants_caught_beyond_base": adm["mutants_caught_beyond_base"],
            "false_rejects": adm["false_rejects_count"],
            "rules_sha256": rs.rules_sha256,
            "admission_protocol": adm.get("protocol"),
        }
        if adm["admitted"]:
            rule_store.save_version(rs, activate=True)
            best_rs = rs
            best_adm = adm
            history.append({"round": r_idx, "status": "admitted", "admitted": True, **adm_common})
            break
        if adm.get("status") == "mutant_only":
            # Diagnostic candidate only: never activated, never published under the current protocol.
            rs.status = "diagnostic_mutant_only"
            rule_store.save_version(rs, activate=False)
            history.append({"round": r_idx, "status": "diagnostic_mutant_only", "admitted": False,
                            "reason": adm["reason"], "reason_code": adm.get("reason_code"), **adm_common})
        else:
            rs.status = "rolled_back"
            rule_store.save_version(rs, activate=False)
            history.append({"round": r_idx, "status": "rejected_admission", "admitted": False,
                            "reason": adm["reason"], "reason_code": adm.get("reason_code"), **adm_common})
        prev_rules = [r.to_dict() for r in compiled]
        prev_fb = (
            f"Admission failed: {adm['reason']}. "
            f"false_rejects={json.dumps(adm['false_rejects'], ensure_ascii=False)}"
        )

    if best_rs is not None:
        rule_store.freeze(
            student_model=student_model,
            student_deployment_fingerprint=student_deployment_fingerprint,
            task_signature=task_signature,
        )

    return {
        "admitted": best_rs is not None,
        "admission_protocol": GUARD_ADMISSION_PROTOCOL,
        "best_rule_set": best_rs,
        "admission_results": best_adm,
        "rounds_run": len(history),
        "history": history,
        "fallback_to_empty": best_rs is None,
    }
