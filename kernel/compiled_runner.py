"""Domain-agnostic execution engine for compiled workflows with L1-L4 semantic audit.

Four-layer verification gate:
  L1: Protocol & schema gate (JSON normalization, duplicate-key rejection, schema validation,
      fallback escalation to Teacher on structural extraction failure).
  L2: Deterministic invariant alarms emitted by the compiled pipeline trigger Teacher review.
  L3: High-risk / irreversible outcome rules (audit_policy.high_risk_conditions) force
      lightweight per-item Teacher semantic verification against raw source text.
  L4: Configurable random sampled audit monitors silent disagreement rate for drift.
"""
from __future__ import annotations

import copy
import hashlib
import json
import random
import re
from typing import Any, Callable

from .workflow_sandbox import SandboxExecutionError, run_sandboxed_pipeline

JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)
ALLOWED_NORMALIZATIONS = ("fenced_json", "wrapper_object_array", "item_array")


class CompiledWorkflowError(ValueError):
    pass


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CompiledWorkflowError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _items_wrapper(value):
    return isinstance(value, dict) and value.keys() == {"items"} and isinstance(value["items"], list)


def _check_type(value: Any, expected_type: str) -> bool:
    if expected_type in {"str", "string"}:
        return isinstance(value, str) and bool(value.strip()) if expected_type == "str" else isinstance(value, str)
    if expected_type == "str_optional":
        return isinstance(value, str)
    if expected_type in {"int", "integer"}:
        return type(value) is int
    if expected_type == "pos_int":
        return type(value) is int and value >= 1
    if expected_type == "number":
        return type(value) in (int, float) and not isinstance(value, bool)
    if expected_type in {"bool", "boolean"}:
        return type(value) is bool
    if expected_type in {"list", "array"}:
        return isinstance(value, list)
    if expected_type in {"dict", "object"}:
        return isinstance(value, dict)
    return True


def normalize_and_validate_extraction(raw_text: str, contract: dict) -> tuple[list[dict], str]:
    """L1 protocol & schema gate: normalize valid JSON shapes and validate item schema."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise CompiledWorkflowError("empty model extraction reply")
    text = raw_text.strip()
    fence = JSON_FENCE.fullmatch(text)
    try:
        parsed = json.loads(fence[1] if fence else text, object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise CompiledWorkflowError(f"invalid JSON extraction: {exc}") from exc

    allowed_shapes = set(contract.get("normalization") or ALLOWED_NORMALIZATIONS)
    if _items_wrapper(parsed):
        entries, shape, kind = parsed["items"], "object", "object"
    elif isinstance(parsed, list) and all(_items_wrapper(g) for g in parsed) and parsed:
        entries = [item for group in parsed for item in group["items"]]
        shape, kind = "wrapper_array", "wrapper_object_array"
    elif isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
        entries, shape, kind = parsed, "item_array", "item_array"
    else:
        raise CompiledWorkflowError("extraction must be {'items': [...]} or a homogeneous item array")

    if fence and "fenced_json" not in allowed_shapes:
        raise CompiledWorkflowError("fenced_json shape not allowed by extract_contract")
    if kind != "object" and kind not in allowed_shapes:
        raise CompiledWorkflowError(f"shape {kind} not allowed by extract_contract")

    schema = contract.get("item_schema") or {}
    required_fields = list(schema.get("required_fields") or [])
    field_types = schema.get("field_types") or {}
    field_enums = schema.get("field_enums") or {}
    allow_empty = bool(schema.get("allow_empty", True))
    if not allow_empty and not entries:
        raise CompiledWorkflowError("extraction returned empty items list")

    validated = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise CompiledWorkflowError(f"item[{idx}] is not an object")
        for field in required_fields:
            if field not in entry:
                raise CompiledWorkflowError(f"item[{idx}] missing required field: {field}")
        for field, expected_type in field_types.items():
            if field in entry and entry[field] is not None:
                if not _check_type(entry[field], expected_type):
                    raise CompiledWorkflowError(f"item[{idx}].{field} failed type check {expected_type}")
        for field, allowed_vals in field_enums.items():
            if field in entry and entry[field] not in allowed_vals:
                raise CompiledWorkflowError(f"item[{idx}].{field}={entry[field]!r} not in {allowed_vals}")
        validated.append(entry)
    return validated, f"fenced_{shape}" if fence else shape


def build_extraction_prompt(contract: dict, inputs: dict[str, str]) -> str:
    visible_names = contract.get("input_files") or sorted(inputs.keys())
    visible = {name: inputs[name] for name in visible_names if name in inputs}
    schema = contract.get("item_schema") or {}
    return (
        contract["student_prompt"].strip()
        + "\n\nReturn JSON only as {\"items\": [...]}. "
        + f"Required item fields: {json.dumps(schema.get('required_fields', []), ensure_ascii=False)}. "
        + (f"Allowed enum values: {json.dumps(schema.get('field_enums', {}), ensure_ascii=False)}. "
           if schema.get("field_enums") else "")
        + "\n\nInputs:\n"
        + json.dumps(visible, ensure_ascii=False)
    )


def _match_condition(item: dict, condition: dict) -> bool:
    """Evaluate a declarative L3 high-risk predicate against a pipeline item record."""
    if "all" in condition:
        return all(_match_condition(item, sub) for sub in condition["all"])
    if "any" in condition:
        return any(_match_condition(item, sub) for sub in condition["any"])
    field = condition.get("field")
    if not isinstance(field, str) or field not in item:
        return False
    val = item[field]
    if "eq" in condition and val != condition["eq"]:
        return False
    if "ne" in condition and val == condition["ne"]:
        return False
    if "in" in condition and val not in condition["in"]:
        return False
    if "gte" in condition and not (isinstance(val, (int, float)) and val >= condition["gte"]):
        return False
    if "gt" in condition and not (isinstance(val, (int, float)) and val > condition["gt"]):
        return False
    if "lte" in condition and not (isinstance(val, (int, float)) and val <= condition["lte"]):
        return False
    if "lt" in condition and not (isinstance(val, (int, float)) and val < condition["lt"]):
        return False
    return True


def evaluate_audit_triggers(
    pipeline_result: dict,
    audit_policy: dict,
    *,
    rng: random.Random | None = None,
) -> list[dict]:
    """Identify items requiring Teacher semantic review across L2, L3, and L4."""
    items_by_id = {}
    ordered_ids = []
    for idx, item in enumerate(pipeline_result.get("items") or []):
        item_id = str(item.get("item_id") or f"item_{idx}")
        items_by_id[item_id] = item
        ordered_ids.append(item_id)

    triggers: dict[str, dict] = {}

    # L2: Deterministic invariant violations emitted by pipeline.py
    if audit_policy.get("check_invariants", True):
        for inv in pipeline_result.get("invariants") or []:
            if inv.get("passed") is False:
                item_id = str(inv.get("item_id") or "")
                target = triggers.setdefault(item_id, {
                    "item_id": item_id,
                    "layers": [],
                    "reasons": [],
                    "item": items_by_id.get(item_id, {}),
                })
                if "L2_invariant" not in target["layers"]:
                    target["layers"].append("L2_invariant")
                target["reasons"].append(f"invariant:{inv.get('rule', 'failed')}:{inv.get('detail', '')}")

    # Explicit pipeline audit_targets
    for explicit in pipeline_result.get("audit_targets") or []:
        item_id = str(explicit.get("item_id") or "")
        target = triggers.setdefault(item_id, {
            "item_id": item_id,
            "layers": [],
            "reasons": [],
            "item": items_by_id.get(item_id, explicit),
        })
        if "L3_high_risk" not in target["layers"]:
            target["layers"].append("L3_high_risk")
        target["reasons"].append(f"explicit:{explicit.get('reason', 'flagged')}")

    # L3: Declarative high-risk / irreversible outcome conditions
    for condition in audit_policy.get("high_risk_conditions") or []:
        for item_id in ordered_ids:
            item = items_by_id[item_id]
            if _match_condition(item, condition):
                target = triggers.setdefault(item_id, {
                    "item_id": item_id,
                    "layers": [],
                    "reasons": [],
                    "item": item,
                })
                if "L3_high_risk" not in target["layers"]:
                    target["layers"].append("L3_high_risk")
                target["reasons"].append(f"high_risk:{condition.get('name') or json.dumps(condition, ensure_ascii=False)}")

    # L4: Random sampled audit on remaining low-risk items
    sample_rate = float(audit_policy.get("sample_rate") or 0.0)
    if sample_rate > 0.0:
        prng = rng or random.Random(0)
        for item_id in ordered_ids:
            if item_id in triggers:
                continue
            if prng.random() < sample_rate:
                triggers[item_id] = {
                    "item_id": item_id,
                    "layers": ["L4_sample"],
                    "reasons": [f"random_sample:{sample_rate}"],
                    "item": items_by_id[item_id],
                }

    return list(triggers.values())


def _parse_audit_reply(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    fence = JSON_FENCE.fullmatch(text) or JSON_FENCE.search(text)
    parsed = json.loads((fence[1].strip() if fence else text), object_pairs_hook=_unique_keys)
    if not isinstance(parsed, dict) or parsed.get("verdict") not in {"PASS", "OVERRIDE"}:
        raise CompiledWorkflowError("teacher audit reply must contain verdict PASS or OVERRIDE")
    return parsed


ALLOWED_OVERRIDE_BASES = frozenset({"source_conflict", "omitted_field_default", "benign_non_request"})


def _number_explicitly_in_text(value: Any, text: str) -> bool:
    """Return True if a standalone numeric token matching `value` appears in `text`."""
    if not text or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    candidates = [str(int(value))] if float(value).is_integer() else []
    s = str(value)
    if s not in candidates:
        candidates.append(s)
    for token in candidates:
        pattern = r"(?<![A-Za-z0-9.])" + re.escape(token) + r"(?![A-Za-z0-9.])"
        if re.search(pattern, text):
            return True
    return False


def _enforce_override_guardrail(
    trigger: dict,
    old_item: dict | None,
    verdict_obj: dict,
) -> tuple[bool, str | None, dict | None, list[str]]:
    """Enforce host audit authority bounds before applying any Teacher OVERRIDE.

    Permitted: filling user-omitted fields from reference_context, correcting extraction vs.
    source_text conflicts, or dropping benign non-requests.
    Forbidden: rewriting explicit user values in source_text (e.g. clamping out-of-policy
    inputs to satisfy limits) or injecting unauthorized decision/amount fields.
    """
    basis = verdict_obj.get("override_basis")
    if basis is not None and (not isinstance(basis, str) or basis not in ALLOWED_OVERRIDE_BASES):
        return False, f"unauthorized_override_basis:{str(basis)[:80]}", None, []

    corrected = verdict_obj.get("corrected_item")
    if corrected is None and verdict_obj.get("drop_item"):
        return True, None, None, []

    if not isinstance(corrected, dict):
        return False, "invalid_corrected_item", None, []

    if old_item is None:
        return True, None, corrected, []

    known_keys = set(old_item.keys())
    stripped_keys = sorted(k for k in corrected if known_keys and k not in known_keys)
    merged = dict(old_item)
    for k, v in corrected.items():
        if v is not None and (not known_keys or k in known_keys):
            merged[k] = v

    if merged == old_item:
        return False, "no_editable_field_changed", None, stripped_keys

    item_record = trigger.get("item") or {}
    source_text = str(item_record.get("source_text") or "")
    audit_ctx = item_record.get("audit_context")
    ref_nums = (
        {v for v in audit_ctx.values() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if isinstance(audit_ctx, dict)
        else set()
    )

    if source_text:
        for k, old_v in old_item.items():
            new_v = merged.get(k)
            if new_v == old_v:
                continue
            if isinstance(old_v, (int, float)) and not isinstance(old_v, bool) and _number_explicitly_in_text(old_v, source_text):
                if basis == "omitted_field_default":
                    return False, f"explicit_source_fact_preserved:{k}:{old_v}->{new_v}", None, stripped_keys
                new_is_num = isinstance(new_v, (int, float)) and not isinstance(new_v, bool)
                if not new_is_num or not _number_explicitly_in_text(new_v, source_text):
                    return False, f"explicit_source_fact_preserved:{k}:{old_v}->{new_v}", None, stripped_keys
                if new_is_num and new_v in ref_nums and old_v > new_v:
                    # Reject clamping an explicit excessive user value down to a reference default/cap
                    return False, f"explicit_source_fact_preserved:{k}:{old_v}->{new_v}", None, stripped_keys

    return True, None, merged, stripped_keys


def _build_audit_prompt(audit_policy: dict, trigger: dict, extracted_item: dict | None, raw_inputs: dict[str, str]) -> str:
    rubric = audit_policy.get("audit_prompt") or (
        "Verify whether the student's extracted fields accurately match the raw source text and reference context. "
        "Do NOT rubber-stamp schema-valid errors (wrong action, wrong entity/identifier, wrong quantity, or hallucinated request), "
        "and do NOT override valid policy defaults grounded in `reference_context`."
    )
    item_record = trigger.get("item") or {}
    source_excerpt = item_record.get("source_text")
    item_audit_context = item_record.get("audit_context")
    policy_context_files = {
        name: raw_inputs[name][:4000]
        for name in (audit_policy.get("context_files") or [])
        if isinstance(name, str) and name in raw_inputs
    }
    if item_audit_context is not None and policy_context_files:
        reference_context: Any = {"item_context": item_audit_context, "context_files": policy_context_files}
    elif item_audit_context is not None:
        reference_context = item_audit_context
    elif policy_context_files:
        reference_context = policy_context_files
    else:
        reference_context = None

    editable_keys = list(extracted_item.keys()) if isinstance(extracted_item, dict) else []
    context_obj = {
        "item_id": trigger["item_id"],
        "trigger_layers": trigger["layers"],
        "trigger_reasons": trigger["reasons"],
        "student_extracted": extracted_item,
        "editable_keys": editable_keys,
        "pipeline_decision": {k: v for k, v in item_record.items() if k not in {"source_text", "audit_context"}},
        "source_text": source_excerpt if source_excerpt is not None else raw_inputs,
    }
    if reference_context is not None:
        ref_serialized = json.dumps(reference_context, ensure_ascii=False)
        if len(ref_serialized) > 6000:
            context_obj["reference_context"] = ref_serialized[:6000]
        else:
            context_obj["reference_context"] = reference_context

    return (
        rubric.strip()
        + "\n\nAUDIT AUTHORITY BOUNDARY (strictly enforced by host):\n"
        + "1. User-explicit facts: preserve values explicitly stated in `source_text` verbatim; NEVER rewrite or clamp them unless `student_extracted` conflicts with `source_text`.\n"
        + "2. User-omitted fields: allowed to fill/fix ONLY when omitted from `source_text` and governed by an explicit rule or default in `reference_context` (`override_basis='omitted_field_default'`).\n"
        + "3. Extraction vs. source conflict: allowed to fix `student_extracted` (`override_basis='source_conflict'`) or drop a benign non-request (`drop_item=true`, `override_basis='benign_non_request'`) strictly based on `source_text`.\n"
        + "4. Policy-violating requests: if the customer explicitly requested an out-of-policy value (e.g., quantity exceeding limit, cap violation) and `student_extracted` faithfully captures `source_text`, return `PASS` so the deterministic rule engine holds/rejects it — NEVER clamp a stated value down to satisfy policy.\n"
        + "5. Final amounts, permissions, and decisions belong solely to the deterministic pipeline; NEVER include decision/amount/reason fields in `corrected_item`.\n"
        + "IMPORTANT: If verdict is OVERRIDE and the item should be corrected, set `corrected_item` to an object "
        + f"containing ALL keys from `editable_keys` ({json.dumps(editable_keys, ensure_ascii=False)}) with corrected extracted values.\n"
        + 'If the raw source_text is a benign non-request message that should be removed, set verdict="OVERRIDE", corrected_item=null, drop_item=true, override_basis="benign_non_request".\n'
        + 'Return JSON only: {"verdict":"PASS"|"OVERRIDE","override_basis":"source_conflict"|"omitted_field_default"|"benign_non_request","corrected_item":<object or null>,"drop_item":false,"reason":"<brief>"}.\n\n'
        + json.dumps(context_obj, ensure_ascii=False)
    )


def _find_extracted_index(items: list[dict], item_record: dict) -> int | None:
    idx = item_record.get("extracted_index")
    if type(idx) is int and 0 <= idx < len(items):
        return idx
    item_id = item_record.get("item_id")
    if item_id is not None:
        target = str(item_id)
        for i, entry in enumerate(items):
            if str(entry.get("item_id") or entry.get("message_id") or "") == target:
                return i
            if "#" in target:
                left, right = target.split("#", 1)
                if str(entry.get("message_id") or "") == left and str(entry.get("sku") or "") == right:
                    return i
            if any(isinstance(v, str) and v == target for v in entry.values()):
                return i
    return None


def check_pinned_digests(spec: dict, inputs: dict[str, str]) -> list[str]:
    changed = []
    for filename, expected_sha in (spec.get("pinned_digests") or {}).items():
        actual = inputs.get(filename)
        if not isinstance(actual, str):
            changed.append(f"{filename}:missing")
            continue
        digest = hashlib.sha256(actual.encode("utf-8")).hexdigest()
        if digest != expected_sha:
            changed.append(f"{filename}:changed")
    return changed


def execute_compiled_workflow(
    spec: dict,
    inputs: dict[str, str],
    *,
    student_fn: Callable[[str], str] | None = None,
    teacher_fn: Callable[[str], str] | None = None,
    rng_seed: int = 0,
    timeout_seconds: float = 5.0,
    inject_silent_error: Callable[[list[dict], dict[str, str]], list[dict]] | None = None,
) -> tuple[dict, list[dict]]:
    """Execute a frozen compiled_workflow_v1 package with L1-L4 verification & drift detection."""
    trace: list[dict] = []

    # 0. Policy / pinned input drift detection
    drift_files = check_pinned_digests(spec, inputs)
    if drift_files:
        trace.append({"stage": "drift_check", "status": "drift_detected", "changed_files": drift_files})
        return {
            "status": "drift_detected",
            "reason": "pinned_input_changed",
            "changed_files": drift_files,
            "writes": {},
        }, trace

    contract = spec.get("extract_contract") or {}
    audit_policy = spec.get("audit_policy") or {}
    items: list[dict] = []

    # 1. L1 Small-model extraction with structural validation and Teacher fallback
    if contract.get("required", True):
        if student_fn is None and teacher_fn is None:
            raise CompiledWorkflowError("student_fn or teacher_fn is required for extraction workflow")
        prompt = build_extraction_prompt(contract, inputs)
        actor = "student"
        l1_error = None
        shape = None
        parsed_items = None
        if student_fn is not None:
            try:
                raw_reply = student_fn(prompt)
                parsed_items, shape = normalize_and_validate_extraction(raw_reply, contract)
            except (CompiledWorkflowError, ValueError, TypeError) as exc:
                l1_error = str(exc)[:200]
                parsed_items = None
        if parsed_items is None and teacher_fn is not None:
            actor = "L1_teacher_escalation"
            retry_prompt = (
                prompt + f"\n\nPrevious extraction failed L1 validation ({l1_error}). Re-extract valid JSON."
                if l1_error else prompt
            )
            try:
                raw_reply = teacher_fn(retry_prompt)
                parsed_items, shape = normalize_and_validate_extraction(raw_reply, contract)
            except (CompiledWorkflowError, ValueError, TypeError) as exc:
                l1_error = str(exc)[:200]
                parsed_items = None
        if parsed_items is None:
            trace.append({"stage": "L1_extract", "actor": actor, "status": "failed", "error": l1_error})
            return {"status": "needs_review", "reason": "l1_extraction_failed", "writes": {}}, trace
        items = copy.deepcopy(parsed_items)
        if inject_silent_error is not None:
            items = inject_silent_error(items, inputs)
        trace.append({
            "stage": "L1_extract",
            "actor": actor,
            "status": "completed",
            "items": len(items),
            "response_shape": shape,
            "fallback_reason": l1_error,
        })

    # 2. Deterministic sandboxed pipeline execution
    try:
        pipeline_result = run_sandboxed_pipeline(
            spec["pipeline_code"], inputs, {"items": items}, timeout_seconds=timeout_seconds
        )
    except SandboxExecutionError as exc:
        trace.append({"stage": "pipeline", "status": "drift_detected", "error": str(exc)[:300]})
        return {
            "status": "drift_detected",
            "reason": "pipeline_runtime_error",
            "detail": str(exc)[:300],
            "writes": {},
        }, trace

    trace.append({
        "stage": "pipeline",
        "status": pipeline_result["status"],
        "item_count": len(pipeline_result["items"]),
        "invariant_failures": sum(inv.get("passed") is False for inv in pipeline_result["invariants"]),
    })
    if pipeline_result["status"] == "drift_detected":
        return pipeline_result, trace

    # 3. L2 / L3 / L4 Teacher semantic audit of key processes & results
    rng = random.Random(rng_seed)
    triggers = evaluate_audit_triggers(pipeline_result, audit_policy, rng=rng)
    overrides = 0
    overrides_blocked = 0
    audits_run = 0
    if triggers and teacher_fn is not None:
        updated_items = copy.deepcopy(items)
        any_override = False
        for trigger in triggers:
            ex_idx = _find_extracted_index(updated_items, trigger.get("item") or {})
            ex_item = updated_items[ex_idx] if ex_idx is not None else None
            audit_prompt = _build_audit_prompt(audit_policy, trigger, ex_item, inputs)
            audits_run += 1
            try:
                verdict_obj = _parse_audit_reply(teacher_fn(audit_prompt))
            except (CompiledWorkflowError, ValueError, TypeError) as exc:
                trace.append({
                    "stage": "semantic_audit",
                    "item_id": trigger["item_id"],
                    "layers": trigger["layers"],
                    "status": "audit_parse_error",
                    "error": str(exc)[:200],
                })
                return {"status": "needs_review", "reason": "teacher_audit_failed", "writes": {}}, trace

            verdict = verdict_obj["verdict"]
            if verdict == "OVERRIDE":
                allowed, block_reason, sanitized, stripped_keys = _enforce_override_guardrail(
                    trigger, ex_item, verdict_obj
                )
                if not allowed:
                    overrides_blocked += 1
                    trace.append({
                        "stage": "semantic_audit",
                        "item_id": trigger["item_id"],
                        "layers": trigger["layers"],
                        "reasons": trigger["reasons"],
                        "verdict": "OVERRIDE_BLOCKED_BY_HOST",
                        "block_reason": block_reason,
                        **({"stripped_keys": stripped_keys} if stripped_keys else {}),
                        "audit_reason": str(verdict_obj.get("reason") or "")[:200],
                    })
                    continue

                overrides += 1
                trace.append({
                    "stage": "semantic_audit",
                    "item_id": trigger["item_id"],
                    "layers": trigger["layers"],
                    "reasons": trigger["reasons"],
                    "verdict": verdict,
                    **({"override_basis": verdict_obj.get("override_basis")} if verdict_obj.get("override_basis") else {}),
                    **({"stripped_keys": stripped_keys} if stripped_keys else {}),
                    "audit_reason": str(verdict_obj.get("reason") or "")[:200],
                })
                if isinstance(sanitized, dict):
                    if ex_idx is not None:
                        updated_items[ex_idx] = sanitized
                    else:
                        updated_items.append(sanitized)
                    any_override = True
                elif sanitized is None and ex_idx is not None and verdict_obj.get("drop_item"):
                    updated_items[ex_idx] = None  # mark for drop
                    any_override = True
            else:
                trace.append({
                    "stage": "semantic_audit",
                    "item_id": trigger["item_id"],
                    "layers": trigger["layers"],
                    "reasons": trigger["reasons"],
                    "verdict": verdict,
                    "audit_reason": str(verdict_obj.get("reason") or "")[:200],
                })

        if any_override:
            updated_items = [item for item in updated_items if item is not None]
            try:
                pipeline_result = run_sandboxed_pipeline(
                    spec["pipeline_code"], inputs, {"items": updated_items}, timeout_seconds=timeout_seconds
                )
            except SandboxExecutionError as exc:
                trace.append({"stage": "pipeline_post_audit", "status": "drift_detected", "error": str(exc)[:300]})
                return {
                    "status": "drift_detected",
                    "reason": "pipeline_post_audit_error",
                    "detail": str(exc)[:300],
                    "writes": {},
                }, trace
            trace.append({
                "stage": "pipeline_post_audit",
                "status": pipeline_result["status"],
                "overrides_applied": overrides,
            })

    disagreement_rate = (overrides / audits_run) if audits_run else 0.0
    max_rate = float(audit_policy.get("max_silent_disagreement_rate", 1.0))
    trace.append({
        "stage": "audit_summary",
        "triggers": len(triggers),
        "audits_run": audits_run,
        "overrides": overrides,
        "overrides_blocked": overrides_blocked,
        "silent_disagreement_rate": round(disagreement_rate, 4),
        "drift_alert": audits_run > 0 and disagreement_rate > max_rate,
    })

    return {
        "status": pipeline_result["status"],
        "writes": pipeline_result["writes"],
        "audit_summary": {
            "triggers": len(triggers),
            "audits_run": audits_run,
            "overrides": overrides,
            "overrides_blocked": overrides_blocked,
            "silent_disagreement_rate": round(disagreement_rate, 4),
        },
        **({"reason": pipeline_result["reason"]} if pipeline_result.get("reason") else {}),
    }, trace
