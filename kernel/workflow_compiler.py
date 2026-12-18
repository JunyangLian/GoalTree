"""Domain-agnostic Teacher-to-Workflow compiler, real small-model admission gate, and drift repair.

Unlike legacy per-family Python engines (*_flow.py), compiled_workflow_v1 holds zero
task-specific business logic in GoalTree itself. Given a brand-new repetitive task
and a verified demonstration, the Teacher Agent synthesizes:
  1. pipeline_code: AST-audited pure Python run(inputs, extracted) for deterministic work.
  2. extract_contract: student_prompt + JSON schema for narrow small-model extraction.
  3. audit_policy: declarative L2/L3/L4 semantic audit rules for high-risk outcomes.

Before freezing, the host runs EVERY replay challenge (positive, edge, negative) using
the REAL small model (never a dummy extractor that ignores student_prompt).
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Callable

from .compiled_runner import (
    ALLOWED_NORMALIZATIONS,
    CompiledWorkflowError,
    execute_compiled_workflow,
)
from .workflow_sandbox import SandboxValidationError, validate_pipeline_code

COMPILED_KIND = "compiled_workflow_v1"
JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)


def _sha256_json(obj: object) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def compile_compiled_workflow(spec: dict) -> dict:
    """Validate and canonicalize a compiled_workflow_v1 executable specification."""
    if not isinstance(spec, dict):
        raise CompiledWorkflowError("compiled workflow spec must be an object")
    if spec.get("kind") != COMPILED_KIND:
        raise CompiledWorkflowError(f"expected kind={COMPILED_KIND}")
    version = spec.get("version")
    if type(version) is not int or version < 1:
        raise CompiledWorkflowError("version must be a positive integer")
    family = spec.get("family")
    if not isinstance(family, str) or not 1 <= len(family.strip()) <= 80:
        raise CompiledWorkflowError("family must be a non-empty string <= 80 chars")

    try:
        pipeline_code = validate_pipeline_code(spec.get("pipeline_code"))
    except SandboxValidationError as exc:
        raise CompiledWorkflowError(str(exc)) from exc

    pinned = spec.get("pinned_digests") or {}
    if not isinstance(pinned, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and len(v) == 64 for k, v in pinned.items()
    ):
        raise CompiledWorkflowError("pinned_digests must map filename -> 64-char sha256 hex")

    contract = spec.get("extract_contract") or {}
    if not isinstance(contract, dict):
        raise CompiledWorkflowError("extract_contract must be an object")
    required = bool(contract.get("required", True))
    student_prompt = contract.get("student_prompt") or ""
    if required and (not isinstance(student_prompt, str) or not student_prompt.strip()):
        raise CompiledWorkflowError("extract_contract.student_prompt is required when extraction is enabled")
    normalization = list(contract.get("normalization") or ALLOWED_NORMALIZATIONS)
    if any(shape not in ALLOWED_NORMALIZATIONS for shape in normalization):
        raise CompiledWorkflowError("extract_contract.normalization contains unsupported shape")
    item_schema = contract.get("item_schema") or {}
    if not isinstance(item_schema, dict):
        raise CompiledWorkflowError("extract_contract.item_schema must be an object")
    input_files = contract.get("input_files")
    if input_files is not None and (
        not isinstance(input_files, list) or not all(isinstance(f, str) and f.strip() for f in input_files)
    ):
        raise CompiledWorkflowError("extract_contract.input_files must be a list of filenames")

    audit_policy = spec.get("audit_policy") or {}
    if not isinstance(audit_policy, dict):
        raise CompiledWorkflowError("audit_policy must be an object")
    sample_rate = float(audit_policy.get("sample_rate", 0.0))
    if not 0.0 <= sample_rate <= 1.0:
        raise CompiledWorkflowError("audit_policy.sample_rate must be within [0.0, 1.0]")
    max_disagreement = float(audit_policy.get("max_silent_disagreement_rate", 0.15))
    if not 0.0 <= max_disagreement <= 1.0:
        raise CompiledWorkflowError("audit_policy.max_silent_disagreement_rate must be within [0.0, 1.0]")
    high_risk = audit_policy.get("high_risk_conditions") or []
    if not isinstance(high_risk, list) or not all(isinstance(c, dict) for c in high_risk):
        raise CompiledWorkflowError("audit_policy.high_risk_conditions must be a list of condition objects")
    context_files = audit_policy.get("context_files")
    if context_files is not None and (
        not isinstance(context_files, list) or not all(isinstance(f, str) and f.strip() for f in context_files)
    ):
        raise CompiledWorkflowError("audit_policy.context_files must be a list of filenames")

    compiled = {
        "kind": COMPILED_KIND,
        "version": version,
        "family": family.strip(),
        "pinned_digests": dict(sorted(pinned.items())),
        "pipeline_code": pipeline_code,
        "extract_contract": {
            "required": required,
            "student_prompt": student_prompt.strip(),
            "item_schema": copy.deepcopy(item_schema),
            "normalization": normalization,
            **({"input_files": list(input_files)} if input_files is not None else {}),
        },
        "audit_policy": {
            "check_invariants": bool(audit_policy.get("check_invariants", True)),
            "high_risk_conditions": copy.deepcopy(high_risk),
            "sample_rate": sample_rate,
            "max_silent_disagreement_rate": max_disagreement,
            **({"context_files": [f.strip() for f in context_files]} if context_files is not None else {}),
            **({"audit_prompt": str(audit_policy["audit_prompt"]).strip()}
               if audit_policy.get("audit_prompt") else {}),
        },
    }
    compiled["spec_sha256"] = _sha256_json(compiled)
    return compiled


def _parse_json_reply(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    fence = JSON_FENCE.fullmatch(text) or JSON_FENCE.search(text)
    candidate = fence[1].strip() if fence else text
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise CompiledWorkflowError("teacher compiler must return a JSON object")
    return parsed


def normalize_demonstrations(
    *,
    demonstrations: list[dict] | None = None,
    demo_inputs: dict[str, str] | None = None,
    demo_expected_writes: dict[str, str] | None = None,
    task_description: str = "",
) -> list[dict]:
    """Validate and canonicalize one or more verified demonstrations for compiler learning."""
    raw_list: list[dict]
    if demonstrations is not None:
        if not isinstance(demonstrations, list) or not demonstrations:
            raise CompiledWorkflowError("demonstrations must be a non-empty list")
        raw_list = demonstrations
    elif demo_inputs is not None and demo_expected_writes is not None:
        raw_list = [{
            "demo_id": "demo_1",
            "inputs": demo_inputs,
            "task_prompt": task_description,
            "delivered_status": "completed",
            "delivered_writes": demo_expected_writes,
            "verification": {"strict_pass": True, "score": 100.0},
            "source": "single_demo_compat",
        }]
    else:
        raise CompiledWorkflowError("either demonstrations or (demo_inputs, demo_expected_writes) is required")

    normalized: list[dict] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            raise CompiledWorkflowError(f"demonstration[{idx}] must be a dict")
        inputs = item.get("inputs")
        writes = item.get("delivered_writes")
        if writes is None:
            writes = item.get("expected_writes")
        if not isinstance(inputs, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in inputs.items()):
            raise CompiledWorkflowError(f"demonstration[{idx}].inputs must map filename -> string")
        if not isinstance(writes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in writes.items()):
            raise CompiledWorkflowError(f"demonstration[{idx}].delivered_writes must map filename -> string")

        demo_id = str(item.get("demo_id") or item.get("id") or f"demo_{idx + 1}")
        task_prompt = str(item.get("task_prompt") or item.get("prompt") or task_description)
        delivered_status = str(item.get("delivered_status") or item.get("status") or "completed")
        verification = item.get("verification") if isinstance(item.get("verification"), dict) else {"strict_pass": True}
        source = str(item.get("source") or "verified_demonstration")

        digest_payload = {
            "inputs": dict(sorted(inputs.items())),
            "task_prompt": task_prompt,
            "delivered_status": delivered_status,
            "delivered_writes": dict(sorted(writes.items())),
            "source": source,
        }
        computed_sha = _sha256_json(digest_payload)
        supplied_sha = item.get("content_sha256")
        if supplied_sha is not None and supplied_sha != computed_sha:
            raise CompiledWorkflowError(f"demonstration[{idx}] content_sha256 mismatch")

        normalized.append({
            "demo_id": demo_id,
            "inputs": copy.deepcopy(inputs),
            "task_prompt": task_prompt,
            "delivered_status": delivered_status,
            "delivered_writes": copy.deepcopy(writes),
            "verification": copy.deepcopy(verification),
            "source": source,
            "content_sha256": computed_sha,
        })
    return normalized


def build_compiler_prompt(
    *,
    family: str,
    task_description: str,
    demo_inputs: dict[str, str] | None = None,
    demo_expected_writes: dict[str, str] | None = None,
    policy_files: tuple[str, ...] = (),
    demonstrations: list[dict] | None = None,
) -> str:
    """Domain-agnostic prompt asking Teacher Agent to compile a reusable workflow package."""
    norm_demos = normalize_demonstrations(
        demonstrations=demonstrations,
        demo_inputs=demo_inputs,
        demo_expected_writes=demo_expected_writes,
        task_description=task_description,
    )
    if len(norm_demos) == 1 and demonstrations is None:
        demo_block = (
            f"Demonstration inputs:\n{json.dumps(norm_demos[0]['inputs'], ensure_ascii=False)}\n\n"
            f"Verified demonstration expected writes:\n{json.dumps(norm_demos[0]['delivered_writes'], ensure_ascii=False)}\n\n"
        )
    else:
        demo_block = (
            f"Verified demonstrations ({len(norm_demos)} cases):\n"
            + json.dumps(norm_demos, ensure_ascii=False)
            + "\n\n"
        )
    return (
        "You are a Teacher Workflow Compiler. From the verified demonstration(s) below, synthesize a reusable "
        f"'{COMPILED_KIND}' JSON specification with ZERO host-side business assumptions.\n"
        "Split work cleanly:\n"
        "1. `pipeline_code`: pure Python defining `def run(inputs, extracted):` using only safe stdlib "
        "(json, csv, re, math, decimal, datetime, collections, itertools, hashlib, io, string, functools, operator, statistics). "
        "It owns all deterministic parsing, arithmetic, policy checks, sorting, invariant checks, and output formatting.\n"
        "   Return `{\"status\":\"completed\"|\"needs_review\"|\"drift_detected\", \"writes\":{path: text}, "
        "\"items\":[{\"item_id\":..., \"extracted_index\":..., \"source_text\":..., \"audit_context\":{...}, ...decision fields...}], "
        "\"invariants\":[{\"item_id\":..., \"rule\":..., \"passed\":bool, \"detail\":...}], \"audit_targets\":[]}`.\n"
        "   When decisions depend on reference records, caps, or omitted-field defaults, populate "
        "`audit_context` on each item with concise structured reference facts (e.g., matched record fields, "
        "record default quantities/limits, policy caps, or source evidence keys) so L3 semantic audit can "
        "distinguish policy-grounded defaults from hallucinations.\n"
        "   IMPORTANT: Set top-level `status='completed'` whenever the deliverable artifact in `writes` is produced "
        "(per-item holds/rejects belong inside the artifact JSON, not top-level `needs_review`).\n"
        "2. `extract_contract`: `{required, student_prompt, item_schema:{required_fields, field_types, field_enums, allow_empty}, "
        "normalization:[\"fenced_json\",\"wrapper_object_array\",\"item_array\"], input_files}` so a small model ONLY extracts "
        "fuzzy unstructured text fields. Set `required=false` when the task can be solved accurately by pure deterministic Python.\n"
        "3. `audit_policy`: `{check_invariants:true, high_risk_conditions:[...], sample_rate:0.1, context_files:[...], audit_prompt:...}` "
        "where `context_files` lists the reference/policy input filenames needed by the Teacher auditor during L3 review.\n\n"
        f"Family: {family}\n"
        f"Pinned policy files: {list(policy_files)}\n"
        f"Task description:\n{task_description}\n\n"
        + demo_block
        + "Return ONLY one valid JSON object with these exact top-level keys:\n"
        '{"kind":"compiled_workflow_v1","pipeline_code":"<python source with def run(inputs, extracted): ...>",'
        '"extract_contract":{"required":true,"student_prompt":"...","input_files":[...],'
        '"item_schema":{"required_fields":[...],"field_types":{...},"field_enums":{...},"allow_empty":true},'
        '"normalization":["fenced_json","wrapper_object_array","item_array"]},'
        '"audit_policy":{"check_invariants":true,"high_risk_conditions":[{"name":"rule_name","field":"decision","eq":"approve"},{"name":"rule2","field":"reason","in":["escalate","conflict"]}],"sample_rate":0.0,"context_files":[...],"audit_prompt":"..."}}'
        '\nNote: every item in `high_risk_conditions` MUST be a JSON object using `field` + (`eq`|`ne`|`in`|`gte`|`gt`|`lte`|`lt`) or `all`/`any`, NEVER a string.'
    )


def teacher_compile_workflow(
    teacher_fn: Callable[[str], str],
    *,
    family: str,
    task_description: str,
    demo_inputs: dict[str, str] | None = None,
    demo_expected_writes: dict[str, str] | None = None,
    demonstrations: list[dict] | None = None,
    policy_files: tuple[str, ...] = (),
    version: int = 1,
    max_attempts: int = 3,
    budget: dict | None = None,
) -> dict:
    """Invoke Teacher to synthesize and statically validate a compiled_workflow_v1 spec."""
    norm_demos = normalize_demonstrations(
        demonstrations=demonstrations,
        demo_inputs=demo_inputs,
        demo_expected_writes=demo_expected_writes,
        task_description=task_description,
    )
    first_inputs = norm_demos[0]["inputs"]
    pinned = {
        name: hashlib.sha256(first_inputs[name].encode("utf-8")).hexdigest()
        for name in policy_files
        if name in first_inputs
    }
    base_prompt = build_compiler_prompt(
        family=family,
        task_description=task_description,
        policy_files=policy_files,
        demonstrations=norm_demos,
    ) if demonstrations is not None else build_compiler_prompt(
        family=family,
        task_description=task_description,
        demo_inputs=demo_inputs,
        demo_expected_writes=demo_expected_writes,
        policy_files=policy_files,
    )
    if budget is not None:
        budget.setdefault("max_candidates", 4)
        budget.setdefault("used", 0)
        budget.setdefault("history", [])

    prompt = base_prompt
    last_error = None
    attempts_done = 0
    for _ in range(max_attempts):
        if budget is not None and int(budget["used"]) >= int(budget["max_candidates"]):
            last_error = last_error or f"candidate budget exhausted ({budget['used']}/{budget['max_candidates']})"
            break
        if budget is not None:
            budget["used"] = int(budget["used"]) + 1
        attempts_done += 1
        raw = teacher_fn(prompt)
        try:
            candidate = _parse_json_reply(raw)
            if "pipeline_code" not in candidate and isinstance(candidate.get("executable"), dict):
                candidate = candidate["executable"]
            candidate.setdefault("kind", COMPILED_KIND)
            candidate["version"] = version
            candidate["family"] = family
            candidate["pinned_digests"] = pinned
            compiled = compile_compiled_workflow(candidate)
            if budget is not None:
                budget["history"].append({
                    "attempt": int(budget["used"]),
                    "ok": True,
                    "spec_sha256": compiled["spec_sha256"],
                })
            return compiled
        except (CompiledWorkflowError, ValueError, TypeError, json.JSONDecodeError) as exc:
            last_error = str(exc)[:300]
            if budget is not None:
                budget["history"].append({
                    "attempt": int(budget["used"]),
                    "ok": False,
                    "error": last_error,
                })
            prompt = (
                base_prompt
                + f"\n\nPrevious candidate failed static validation: {last_error}. "
                + "Fix the specification and return valid JSON only."
            )
    raise CompiledWorkflowError(f"teacher failed to compile valid workflow after {attempts_done} attempt(s): {last_error}")


def _writes_match(actual_writes: dict[str, str], expected_writes: dict[str, str]) -> tuple[bool, list[str]]:
    diffs = []
    if set(actual_writes) != set(expected_writes):
        diffs.append(f"write keys mismatch: got {sorted(actual_writes)} expected {sorted(expected_writes)}")
        return False, diffs
    for path, want in expected_writes.items():
        got = actual_writes[path]
        if got == want:
            continue
        # Compare canonical JSON when both are valid JSON objects/arrays.
        try:
            if json.loads(got) == json.loads(want):
                continue
        except (ValueError, TypeError):
            pass
        diffs.append(f"content mismatch for {path}")
    return not diffs, diffs


def admit_compiled_workflow(
    spec: dict,
    replay_cases: list[dict],
    *,
    student_fn: Callable[[str], str] | None = None,
    teacher_audit_fn: Callable[[str], str] | None = None,
    timeout_seconds: float = 5.0,
    case_verifier: Callable[[dict, dict], dict] | None = None,
) -> dict:
    """Real small-model replay admission gate.

    Every replay case (positive, edge, negative) is executed end-to-end with the
    REAL student_fn receiving the candidate's extract_contract.student_prompt.
    Optional `case_verifier(case, execution_result)` delegates semantic equivalence,
    record-order tolerance, evidence sets, stop reasons, and side-effect boundaries
    to an independent benchmark scorer while preserving host-side replay isolation.
    """
    compiled = compile_compiled_workflow(spec)
    if not replay_cases:
        raise CompiledWorkflowError("admission requires at least one replay case")
    if compiled["extract_contract"]["required"] and student_fn is None:
        raise CompiledWorkflowError("real student_fn is required for admission replay (dummy extractors are forbidden)")

    per_case = []
    passed = 0
    scores: list[float] = []
    for idx, case in enumerate(replay_cases):
        case_id = str(case.get("id") or f"replay_{idx}")
        kind = str(case.get("kind") or "positive")
        expected_status = case.get("expected_status", "completed")
        expected_writes = case.get("expected_writes") or {}
        result, trace = execute_compiled_workflow(
            compiled,
            case["inputs"],
            student_fn=student_fn,
            teacher_fn=teacher_audit_fn,
            rng_seed=idx,
            timeout_seconds=timeout_seconds,
        )
        if case_verifier is not None:
            v_res = case_verifier(case, result)
            case_passed = bool(v_res.get("strict_pass"))
            case_score = float(v_res.get("score", 100.0 if case_passed else 0.0))
            failed_checks = [
                f"{ch.get('name')}:{ch.get('detail')}"
                for ch in (v_res.get("checks") or [])
                if not ch.get("passed")
            ]
            caps = [f"cap:{c.get('reason')}({c.get('limit')})" for c in (v_res.get("caps") or [])]
            diffs = failed_checks + caps
            extra_fields = {
                "false_approval": bool(v_res.get("false_approval", False)),
                "false_hold": bool(v_res.get("false_hold", False)),
                "unexpected_writes": list(v_res.get("unexpected_writes") or []),
                "checks": list(v_res.get("checks") or []),
            }
        else:
            status_ok = result.get("status") == expected_status
            writes_ok, diffs = _writes_match(result.get("writes") or {}, expected_writes) if status_ok else (False, ["status mismatch"])
            case_passed = status_ok and writes_ok
            case_score = 100.0 if case_passed else 0.0
            extra_fields = {}

        if case_passed:
            passed += 1
        scores.append(case_score)
        fail_detail = ""
        if not case_passed:
            fail_detail = str(result.get("detail") or result.get("reason") or result.get("error") or "")
            if not fail_detail and result.get("changed_files"):
                fail_detail = f"changed_files={result['changed_files']}"
        per_case.append({
            "case_id": case_id,
            "kind": kind,
            "passed": case_passed,
            "score": case_score,
            "expected_status": expected_status,
            "actual_status": result.get("status"),
            "actual_writes": result.get("writes") or {},
            "diffs": diffs,
            **({"detail": fail_detail[:400]} if fail_detail else {}),
            **extra_fields,
            "audit_summary": result.get("audit_summary"),
            "trace_stages": [t.get("stage") for t in trace],
        })

    admitted = passed == len(replay_cases)
    report = {
        "admitted": admitted,
        "status": "admitted" if admitted else "rejected",
        "verifier_mode": "custom_verifier" if case_verifier is not None else "canonical_writes_match",
        "family": compiled["family"],
        "version": compiled["version"],
        "spec_sha256": compiled["spec_sha256"],
        "replay_sha256": _sha256_json([
            {"id": c.get("id"), "inputs": c.get("inputs"), "expected_status": c.get("expected_status", "completed")}
            for c in replay_cases
        ]),
        "passed": passed,
        "total": len(replay_cases),
        "mean_score": round(sum(scores) / len(scores), 2) if scores else 0.0,
        "student_model_exercised": bool(compiled["extract_contract"]["required"]),
        "per_case": per_case,
    }
    report["admission_sha256"] = _sha256_json(report)
    return report


def teacher_repair_drift(
    teacher_fn: Callable[[str], str],
    *,
    current_spec: dict,
    drift_inputs: dict[str, str],
    drift_reason: str,
    replay_cases: list[dict],
    student_fn: Callable[[str], str],
    teacher_audit_fn: Callable[[str], str] | None = None,
    policy_files: tuple[str, ...] = (),
) -> dict:
    """When runtime hits drift_detected, escalate back to Teacher Agent to compile & admit v(N+1)."""
    next_version = int(current_spec["version"]) + 1
    pinned = {
        name: hashlib.sha256(drift_inputs[name].encode("utf-8")).hexdigest()
        for name in (policy_files or tuple(current_spec.get("pinned_digests", {}).keys()))
        if name in drift_inputs
    }
    prompt = (
        f"Workflow '{current_spec['family']}' v{current_spec['version']} encountered runtime drift: {drift_reason}.\n"
        f"Produce an updated '{COMPILED_KIND}' JSON specification (v{next_version}) adapted to the new inputs/policy.\n\n"
        f"Previous spec:\n{json.dumps(current_spec, ensure_ascii=False)}\n\n"
        f"Drifted inputs:\n{json.dumps(drift_inputs, ensure_ascii=False)}\n\n"
        "Return ONLY the updated compiled_workflow_v1 JSON object."
    )
    candidate = _parse_json_reply(teacher_fn(prompt))
    candidate["kind"] = COMPILED_KIND
    candidate["version"] = next_version
    candidate["family"] = current_spec["family"]
    candidate["pinned_digests"] = pinned
    compiled_v2 = compile_compiled_workflow(candidate)
    admission = admit_compiled_workflow(
        compiled_v2,
        replay_cases,
        student_fn=student_fn,
        teacher_audit_fn=teacher_audit_fn,
    )
    return {
        "status": "admitted" if admission["admitted"] else "rejected",
        "spec": compiled_v2 if admission["admitted"] else None,
        "candidate_spec_sha256": compiled_v2["spec_sha256"],
        "admission": admission,
    }
