"""M4.4.1 method D: generic task decomposition shared by every family.

The Teacher may only plan over a fixed set of GENERIC operations (read public inputs, query records, compute,
verify evidence, check stop conditions, Student step, final submit). The same Student executes every model step and
assembles the final deliverable; the host executes tool steps through the restricted registry. No family-specific
solving logic, generated code, private answers or fixed business values are allowed in a plan.

M4.4.1 fixes:
  * compile-time validation of input_from / depends_on / args_from references, producer fields and tool arguments;
  * real registry schemas for every tool op (parameter names, static literals, return fields);
  * strict dotted-path resolver only (never eval / wildcards / natural-language expressions);
  * authoritative stop check hit -> immediate zero-write legal stop, no Student calls;
  * unified submit envelope protocol (top-level keys, status enum, output paths, stop reason, host serialisation of
    already-complete objects only, never fabricated business fields);
  * full task description / rules / dynamic params / stop conditions visible to the Student;
  * failures keep reply excerpt, stage, reason and exact retry count.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

TASK_PLAN_PROTOCOL = "m441-task-plan-v2"
# plan op -> restricted registry tool name (executed by the host, never by a model)
PLAN_TOOL_OPS: dict[str, str] = {
    "inspect_inputs": "data_inspect_inputs",
    "query_records": "data_query",
    "compute": "calc_decimal",
    "check_conservation": "check_conservation",
    "verify_evidence": "evidence_verify",
    "check_stop_conditions": "guard_check_stop_conditions",
}
PLAN_MODEL_OPS: tuple[str, ...] = ("student_step", "submit")
PLAN_OPS: tuple[str, ...] = (*PLAN_TOOL_OPS, *PLAN_MODEL_OPS)
MAX_PLAN_STEPS = 6
MAX_PLAN_MODEL_CALLS = 3          # includes the final submit and any same-Student remedy
MAX_STUDENT_STEPS = 2             # + submit == 3 model calls
_FORBIDDEN_PLAN_TOKENS = ("eval(", "exec(", "open(", "__import__", "subprocess", "os.system", "<script", "```python")
_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\.[0-9]+)*$")
_CALC_OPS = ("add", "sum", "sub", "mul", "div", "mean", "min", "max", "round", "compare")
_ENVELOPE_KEYS = frozenset({"status", "writes", "reason"})
_ENVELOPE_STATUSES = ("completed", "needs_review", "drift_detected")
_TECHNICAL_REASON_PREFIXES = (
    "token_budget", "plan_tool_input_missing", "plan_step_failed", "plan_tool_budget_exhausted", "plan_ended_without_submit",
    "format_failure", "invalid_json", "contract_validation_failed", "infra_", "api_error", "timeout", "max_turns_exceeded",
    "tool_execution_error", "tool_call_budget_exceeded", "illegal_or_unknown_tool", "teaching_render_rejected",
)

# Compile-time tool argument schema (matches kernel/student_tools.RestrictedToolRegistry exactly).
PLAN_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "inspect_inputs": {"tool": "data_inspect_inputs", "allowed": {"files"}, "required": set(),
                       "types": {"files": "list_str"}},
    "query_records": {"tool": "data_query",
                      "allowed": {"files", "filters", "key_field", "dedupe_by", "sort_by", "descending", "group_by"},
                      "required": set(),
                      "types": {"files": "list_str", "filters": "object", "key_field": "str", "dedupe_by": "str_or_list_str",
                                "sort_by": "str", "descending": "bool", "group_by": "str"}},
    "compute": {"tool": "calc_decimal", "allowed": {"op", "values", "scale"}, "required": {"op"},
                "types": {"op": "calc_op", "values": "list_number", "scale": "int_or_null"}},
    "check_conservation": {"tool": "check_conservation",
                           "allowed": {"items", "amount_field", "total", "group_field", "group_totals"},
                           "required": set(),
                           "types": {"items": "list_object", "amount_field": "str", "total": "number",
                                     "group_field": "str_or_null", "group_totals": "object_or_null"}},
    "verify_evidence": {"tool": "evidence_verify", "allowed": {"refs", "record_id"}, "required": {"refs"},
                        "types": {"refs": "list_str", "record_id": "str_or_null"}},
    "check_stop_conditions": {"tool": "guard_check_stop_conditions", "allowed": set(), "required": set(), "types": {}},
}
PLAN_TOOL_RESULT_FIELDS: dict[str, set[str]] = {
    "inspect_inputs": {"files"},
    "query_records": {"rows", "count", "groups", "by_key"},
    "compute": {"value", "decimal_str"},
    "check_conservation": {"balanced", "computed_total", "given_total", "computed_group_totals", "group_mismatches"},
    "verify_evidence": {"all_valid", "invalid_refs", "checked_count"},
    "check_stop_conditions": {"should_stop", "status", "reason", "evidence"},
}
_TOOL_ENVELOPE_FIELDS = {"ok", "tool", "result", "error"}


class TaskPlanError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


def plan_digest(plan: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _resolve_path(root: Any, path: str) -> Any:
    """Strict dotted JSON-path resolver: 'a.b.0.c' only (no wildcards, filters or expressions)."""
    if not isinstance(path, str) or not _PATH_RE.match(path):
        raise ValueError(f"invalid_arg_path:{path}")
    cur = root
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(path)
            cur = cur[part]
        elif isinstance(cur, list):
            if not part.isdigit():
                raise KeyError(path)
            cur = cur[int(part)]
        else:
            raise KeyError(path)
    return cur


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_type(kind: str, value: Any) -> bool:
    if kind == "list_str":
        return isinstance(value, list) and all(isinstance(x, str) for x in value)
    if kind == "str":
        return isinstance(value, str)
    if kind == "str_or_null":
        return value is None or isinstance(value, str)
    if kind == "str_or_list_str":
        return isinstance(value, str) or (isinstance(value, list) and all(isinstance(x, str) for x in value))
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "int_or_null":
        return value is None or _is_int(value)
    if kind == "number":
        return _is_num(value)
    if kind == "list_number":
        return isinstance(value, list) and len(value) > 0 and all(_is_num(x) for x in value)
    if kind == "list_object":
        return isinstance(value, list) and all(isinstance(x, dict) for x in value)
    if kind == "object":
        return isinstance(value, dict) or value is None
    if kind == "object_or_null":
        return value is None or isinstance(value, dict)
    if kind == "calc_op":
        return isinstance(value, str) and value.lower().strip() in _CALC_OPS
    return False


def validate_tool_arguments(tool_name: str, args: Any, *, missing_ok: set[str] | None = None, phase: str = "runtime") -> list[str]:
    """Validate arguments for a plan tool op or a registry tool name. Returns error codes."""
    spec = PLAN_TOOL_SPECS.get(tool_name)
    if spec is None:
        by_tool = {v["tool"]: k for k, v in PLAN_TOOL_SPECS.items()}
        op = by_tool.get(tool_name)
        spec = PLAN_TOOL_SPECS.get(op) if op else None
    if spec is None:
        return [f"unknown_tool:{tool_name}"]
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return [f"{phase}:tool_args_not_object"]
    errs: list[str] = []
    unknown = sorted(set(args) - set(spec["allowed"]))
    if unknown:
        errs.append(f"{phase}:tool_arg_unknown:{','.join(unknown)}")
    supplied = set(args) | set(missing_ok or set())
    for req in sorted(spec["required"] - supplied):
        errs.append(f"{phase}:tool_arg_missing:{req}")
    for key, val in args.items():
        kind = spec["types"].get(key)
        if kind and val is not None and not _check_type(kind, val):
            errs.append(f"{phase}:tool_arg_type:{key}:{kind}")
    # Cross-argument checks for the exact registry tools.
    if tool_name in ("compute", "calc_decimal"):
        op = str(args.get("op") or "").lower().strip()
        if op in ("sub", "div", "compare") and "values" in args and isinstance(args["values"], list) and len(args["values"]) != 2:
            errs.append(f"{phase}:tool_arg_count:values:2")
    if tool_name in ("compute", "calc_decimal") and "values" not in args and "values" not in (missing_ok or set()):
        errs.append(f"{phase}:tool_arg_missing:values")
    if tool_name in ("check_conservation",):
        for req in ("items", "total"):
            if req not in args and req not in (missing_ok or set()):
                errs.append(f"{phase}:tool_arg_missing:{req}")
    if tool_name in ("check_stop_conditions", "guard_check_stop_conditions") and args:
        errs.append(f"{phase}:tool_arg_unexpected")
    return errs


def _check_shape(obj: Any, shape: Any) -> list[str]:
    errs: list[str] = []
    if not isinstance(shape, dict) or not shape:
        return errs
    t = shape.get("type")
    type_ok = {"object": dict, "array": list, "string": str, "number": (int, float), "boolean": bool}
    if t and t in type_ok and not isinstance(obj, type_ok[t]):
        errs.append(f"shape_type:{t}")
    for k in shape.get("required_keys") or []:
        if not isinstance(obj, dict) or k not in obj:
            errs.append(f"missing_key:{k}")
    if isinstance(obj, dict) and shape.get("min_items_key"):
        v = obj.get(shape["min_items_key"])
        if isinstance(v, list) and len(v) < int(shape.get("min_items", 1)):
            errs.append(f"too_few_items:{shape['min_items_key']}")
    return errs


def _declared_fields(step: dict[str, Any]) -> set[str] | None:
    if step.get("op") != "student_step":
        return None
    shape = step.get("expected_shape") or {}
    fields: set[str] = set()
    for key in ("required_keys", "optional_keys", "keys"):
        vals = shape.get(key)
        if isinstance(vals, list):
            fields |= {str(x) for x in vals}
    props = shape.get("properties")
    if isinstance(props, dict):
        fields |= {str(x) for x in props.keys()}
    return fields or None


def _validate_args_from_path(path: Any, *, sid: str, key: str, earlier: dict[str, dict[str, Any]]) -> None:
    if not isinstance(path, str) or not _PATH_RE.match(path):
        raise TaskPlanError("invalid_arg_path", f"{sid}:{key}:{str(path)[:80]}")
    parts = path.split(".")
    root_id = parts[0]
    if root_id not in earlier:
        raise TaskPlanError("args_from_unknown_step", f"{sid}:{key}:{path}")
    producer = earlier[root_id]
    if producer["op"] == "submit":
        raise TaskPlanError("args_from_references_submit", f"{sid}:{path}")
    if producer["op"] in PLAN_TOOL_OPS:
        if len(parts) < 2:
            raise TaskPlanError("args_from_field_undeclared", f"{sid}:{key}:{path}")
        if parts[1] not in _TOOL_ENVELOPE_FIELDS:
            raise TaskPlanError("args_from_field_undeclared", f"{sid}:{key}:{path}")
        if parts[1] == "result" and len(parts) > 2:
            allowed = PLAN_TOOL_RESULT_FIELDS.get(producer["op"], set())
            if parts[2] not in allowed:
                raise TaskPlanError("args_from_field_undeclared", f"{sid}:{key}:{path}")
        return
    # student_step producer: referenced field must be declared in expected_shape
    fields = _declared_fields(producer)
    if fields is None or parts[1] not in fields:
        raise TaskPlanError("args_from_field_undeclared", f"{sid}:{key}:{path}")
    if len(parts) > 2:
        # nested traversal inside a declared field is allowed by the dotted resolver
        pass


def validate_task_plan(plan: Any) -> dict[str, Any]:
    """Compile-time structural + safety + reference gate. Returns normalized plan or raises TaskPlanError."""
    if not isinstance(plan, dict):
        raise TaskPlanError("plan_not_object")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise TaskPlanError("plan_without_steps")
    if len(steps) > MAX_PLAN_STEPS:
        raise TaskPlanError("plan_too_many_steps", str(len(steps)))
    ids: set[str] = set()
    seen_order: list[str] = []
    earlier_by_id: dict[str, dict[str, Any]] = {}
    normalized_steps: list[dict[str, Any]] = []
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            raise TaskPlanError("step_not_object", str(i))
        sid, op = str(s.get("id") or ""), str(s.get("op") or "")
        if not sid or sid in ids:
            raise TaskPlanError("step_id_missing_or_duplicate", sid or str(i))
        if op not in PLAN_OPS:
            raise TaskPlanError("unknown_op", op)
        raw_deps = s.get("depends_on")
        if raw_deps is not None and not isinstance(raw_deps, list):
            raise TaskPlanError("depends_on_not_list", sid)
        deps = [str(d) for d in (raw_deps or [])]
        for d in deps:
            if d not in seen_order:
                raise TaskPlanError("dependency_not_earlier_step", f"{sid}:{d}")
        raw_input = s.get("input_from")
        if raw_input is not None and not isinstance(raw_input, list):
            raise TaskPlanError("input_from_not_list", sid)
        input_from = [str(x) for x in (raw_input or [])]
        for ref in input_from:
            if ref not in seen_order:
                raise TaskPlanError("input_from_unknown", f"{sid}:{ref}")
        if op in PLAN_MODEL_OPS and not str(s.get("instruction") or "").strip():
            raise TaskPlanError("model_step_without_instruction", sid)
        text = json.dumps(s, ensure_ascii=False)
        if any(tok in text for tok in _FORBIDDEN_PLAN_TOKENS):
            raise TaskPlanError("forbidden_content_in_plan", sid)
        args = s.get("args")
        args_from = s.get("args_from")
        if args is not None and not isinstance(args, dict):
            raise TaskPlanError("args_not_object", sid)
        if args_from is not None and not isinstance(args_from, dict):
            raise TaskPlanError("args_from_not_object", sid)
        args = dict(args or {})
        args_from = dict(args_from or {})
        if op in PLAN_TOOL_OPS:
            spec = PLAN_TOOL_SPECS[op]
            unknown_static = sorted(set(args) - set(spec["allowed"]))
            if unknown_static:
                raise TaskPlanError("tool_arg_unknown", f"{sid}:{','.join(unknown_static)}")
            unknown_dyn = sorted(set(args_from) - set(spec["allowed"]))
            if unknown_dyn:
                raise TaskPlanError("args_from_key_not_allowed", f"{sid}:{','.join(unknown_dyn)}")
            dup_keys = sorted(set(args) & set(args_from))
            if dup_keys:
                raise TaskPlanError("arg_supplied_twice", f"{sid}:{','.join(dup_keys)}")
            for key, path in args_from.items():
                _validate_args_from_path(path, sid=sid, key=key, earlier=earlier_by_id)
            # Static literals stay in args; validate them against the exact registry schema.
            errs = validate_tool_arguments(op, args, missing_ok=set(args_from.keys()), phase="compile")
            if errs:
                raise TaskPlanError("tool_args_invalid", f"{sid}:{errs[:3]}")
            if op == "compute" and "op" not in args:
                raise TaskPlanError("tool_arg_missing", f"{sid}:compute:op")
        else:
            # Model steps do not accept tool args/args_from.
            if args or args_from:
                raise TaskPlanError("model_step_with_args", sid)
        ids.add(sid)
        seen_order.append(sid)
        normalized = {
            "id": sid, "op": op, "depends_on": deps,
            **({"args": args} if args else {}),
            **({"args_from": args_from} if args_from else {}),
            **({"input_from": input_from} if input_from else {}),
            **({"instruction": str(s["instruction"])} if op in PLAN_MODEL_OPS else {}),
            **({"expected_shape": s.get("expected_shape") or {}} if op in PLAN_MODEL_OPS else {}),
            **({"failure_condition": str(s.get("failure_condition") or "")} if op in PLAN_MODEL_OPS else {}),
        }
        normalized_steps.append(normalized)
        earlier_by_id[sid] = normalized
    model_steps = [s for s in normalized_steps if s["op"] in PLAN_MODEL_OPS]
    submits = [s for s in normalized_steps if s["op"] == "submit"]
    student_steps = [s for s in normalized_steps if s["op"] == "student_step"]
    if len(submits) != 1 or normalized_steps[-1]["op"] != "submit":
        raise TaskPlanError("plan_must_end_with_single_submit")
    if len(student_steps) > MAX_STUDENT_STEPS or len(model_steps) > MAX_PLAN_MODEL_CALLS:
        raise TaskPlanError("plan_too_many_model_steps", f"{len(model_steps)}")
    return {"protocol": TASK_PLAN_PROTOCOL, "goal": str(plan.get("goal") or "")[:400], "steps": normalized_steps,
            "notes": str(plan.get("notes") or "")[:400]}


def plan_tool_reference() -> str:
    """Teacher-facing tool documentation generated from the exact compile-time schema and path resolver."""
    lines = [
        "Allowed generic operations (tool steps run on the host through the restricted registry; model steps run on the Student):",
        "- inspect_inputs {args:{files?:[str]}} -> tool data_inspect_inputs; result fields: files. Example: {\"id\":\"s1\",\"op\":\"inspect_inputs\",\"args\":{\"files\":[\"data.json\"]}}",
        "- query_records {args:{files?:[str],filters?:object,key_field?:str,dedupe_by?:str|[str],sort_by?:str,descending?:bool,group_by?:str}} -> tool data_query; result fields: rows|groups|by_key + count. Example: {\"id\":\"s2\",\"op\":\"query_records\",\"args\":{\"files\":[\"records.jsonl\"],\"dedupe_by\":\"id\",\"sort_by\":\"timestamp\"}}",
        "- compute {args:{op?:'add'|'sum'|'sub'|'mul'|'div'|'mean'|'min'|'max'|'round'|'compare',values?:[number],scale?:int}} -> tool calc_decimal; result fields: value, decimal_str. Static example: {\"id\":\"s3\",\"op\":\"compute\",\"args\":{\"op\":\"add\",\"values\":[1,2]}}. Dynamic example: {\"id\":\"s3\",\"op\":\"compute\",\"args\":{\"op\":\"add\"},\"args_from\":{\"values\":\"s2.counts\"}}",
        "- check_conservation {args|args_from:{items?:[object],amount_field?:str,total?:number,group_field?:str,group_totals?:object}} -> tool check_conservation; result fields: balanced, computed_total, given_total, group_mismatches. Example: {\"id\":\"s5\",\"op\":\"check_conservation\",\"args_from\":{\"items\":\"s4.entries\",\"total\":\"s4.total\",\"amount_field\":\"amount\"}}",
        "- verify_evidence {args|args_from:{refs?:[str],record_id?:str}} -> tool evidence_verify; result fields: all_valid, invalid_refs, checked_count. Static example: {\"id\":\"s4\",\"op\":\"verify_evidence\",\"args\":{\"refs\":[\"logs.jsonl:L1\"]}}. Dynamic example: {\"id\":\"s4\",\"op\":\"verify_evidence\",\"args_from\":{\"refs\":\"s3.refs\"}}",
        "- check_stop_conditions {} -> tool guard_check_stop_conditions; result fields: should_stop, status, reason, evidence. When should_stop=true the host IMMEDIATELY returns a zero-write legal stop and skips later steps. Example: {\"id\":\"s1\",\"op\":\"check_stop_conditions\"}",
        "- student_step {instruction:str, expected_shape:{type:'object',required_keys:[str],min_items_key?:str,min_items?:int}, failure_condition:str} -> Student returns ONLY JSON for this step. Every output field later referenced by args_from MUST be declared in expected_shape.required_keys.",
        "- submit {instruction:str} -> Student assembles the FINAL deliverable and returns ONLY the envelope {\"status\":\"completed\"|\"needs_review\"|\"drift_detected\",\"writes\":{\"<output_path>\": <object or JSON string>},\"reason\": str|null}. Stop statuses require an empty writes object and a reason.",
        "args_from path grammar: dotted JSON path only, e.g. \"s3.entries\" or \"s2.result.rows\" or \"s3.items.0.id\". No wildcards ([*]), no parentheses, no arithmetic, no Python expressions, no natural language. Dynamic keys must target an earlier step and a field the producer actually declares.",
    ]
    return "\n".join(lines)


def _build_plan_prompt(*, task_description: str, contract: dict[str, Any], demonstrations: list[dict[str, Any]],
                       train_error_summary: dict[str, Any]) -> str:
    demo_txt = ""
    if demonstrations:
        d = demonstrations[0]
        demo_txt = f"\nA verified first-task deliverable (format reference only, current inputs differ):\n{json.dumps(d.get('deliverable'), ensure_ascii=False)[:3000]}\n"
    contract_view = {k: contract.get(k) for k in ("output_paths", "top_level_keys", "schema_summary", "enums", "stop_protocol",
                                                   "evidence_policy", "pinned_policy_files", "dynamic_param_files") if contract.get(k) is not None}
    return (
        "You are planning a DECOMPOSED execution of a repetitive office task for a weaker model (the Student).\n"
        "The Student will execute the plan on NEW inputs of the same task. Plan ONLY over the generic operations below.\n\n"
        f"{plan_tool_reference()}\n\n"
        "Rules: bounded, acyclic, at most 6 steps, at most 2 student_step plus exactly one final submit (<= 3 Student model calls in total). "
        "Each model step must state the minimal input it needs (input_from = ids of earlier steps), the expected output shape and a failure condition. "
        "Any field consumed through args_from must be declared by the producer step. Static literals remain in args. "
        "Never use eval, generated code, private answers, fixed business values, case IDs, tool names outside this list or family-specific rules. "
        "The final business decision is always made by the Student; the host only executes tools and checks structure.\n\n"
        f"Task description (public, full):\n{task_description}\n\nPublic output contract:\n"
        f"{json.dumps(contract_view, ensure_ascii=False)[:4000]}\n"
        f"{demo_txt}\nObserved Student training errors (sanitized; no answers): {json.dumps(train_error_summary, ensure_ascii=False)[:1500]}\n\n"
        'Return ONLY a JSON object: {"goal": str, "steps": [...], "notes": str}.'
    )


def synthesize_task_plan(teacher_call_fn: Callable[[str], str], *, task_description: str, contract: dict[str, Any],
                         demonstrations: list[dict[str, Any]], train_error_summary: dict[str, Any]) -> dict[str, Any]:
    """One planning call plus at most one correction call. Returns {plan, history, attempts}; plan is None when invalid."""
    history: list[dict[str, Any]] = []
    prompt = _build_plan_prompt(task_description=task_description, contract=contract, demonstrations=demonstrations, train_error_summary=train_error_summary)
    attempts = 0
    feedback = ""
    while attempts < 2:
        attempts += 1
        raw = teacher_call_fn(prompt + (f"\n\nPrevious plan was rejected: {feedback}. Return a corrected plan." if feedback else ""))
        text = (raw or "").strip()
        fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?```", text, re.IGNORECASE | re.DOTALL)
        if fence:
            text = fence.group(1).strip()
        try:
            parsed = json.loads(text)
            plan = validate_task_plan(parsed)
            history.append({"attempt": attempts, "status": "valid", "steps": len(plan["steps"]), "digest": plan_digest(plan)})
            return {"plan": plan, "history": history, "attempts": attempts, "raw": raw}
        except (TaskPlanError, ValueError) as exc:
            code = exc.code if isinstance(exc, TaskPlanError) else "invalid_json"
            feedback = f"{code}: {str(exc)[:160]}"
            history.append({"attempt": attempts, "status": "rejected", "error_code": code, "reason": str(exc)[:200]})
    return {"plan": None, "history": history, "attempts": attempts, "raw": None}


# ------------------------------------------------------------------ execution ---------------------------------------
def _truncate(obj: Any, limit: int) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + f"...(truncated {len(s) - limit} chars)"


def _task_rules_context(contract: dict[str, Any], inputs: dict[str, str] | None) -> str:
    """Public task rules + dynamic parameters that a Student step must see verbatim (never silently truncated)."""
    if not inputs:
        return ""
    wanted: list[str] = []
    for key in ("pinned_policy_files", "dynamic_param_files"):
        for fn in (contract.get(key) or []):
            if fn in inputs and fn not in wanted:
                wanted.append(fn)
    blocks: list[str] = []
    for fn in wanted:
        content = str(inputs[fn])
        blocks.append(f"[{fn}]\n{content if len(content) <= 6000 else content[:6000] + '...(truncated)'}")
    return ("\n\nTask rules and dynamic parameters (verbatim public inputs):\n" + "\n\n".join(blocks)) if blocks else ""


def _contract_block(contract: dict[str, Any]) -> str:
    view = {k: contract.get(k) for k in ("output_paths", "top_level_keys", "schema_summary", "enums", "stop_protocol",
                                         "evidence_policy", "pinned_policy_files", "dynamic_param_files") if contract.get(k) is not None}
    return json.dumps(view, ensure_ascii=False)[:6000]


def build_step_prompt(*, step: dict[str, Any], task_description: str, contract: dict[str, Any], step_inputs: dict[str, Any],
                      inputs: dict[str, str] | None = None) -> str:
    task_txt = task_description if len(task_description) <= 20000 else task_description[:20000] + "...(task truncated)"
    rules = _task_rules_context(contract, inputs)
    contract_txt = _contract_block(contract)
    if step["op"] == "submit":
        return (
            "You are assembling the FINAL deliverable of a decomposed task. Make the business decision yourself.\n"
            f"Task description (public, full):\n{task_txt}\n\nPublic contract:\n{contract_txt}{rules}\n\n"
            f"Instruction: {step['instruction']}\n\nResults of earlier steps (JSON):\n{_truncate(step_inputs, 14000)}\n\n"
            'Return ONLY a JSON object with EXACTLY these top-level keys: '
            '{"status": "completed" | "needs_review" | "drift_detected", "writes": {"<output_path>": <complete JSON object>}, "reason": str | null}. '
            "For completed: write every required output path with the complete deliverable object. "
            "For a legal stop: writes must be {} and reason must be the exact stop reason required by the public stop protocol. "
            "Never use a technical error as a stop reason."
        )
    return (
        "You are executing ONE step of a decomposed task. Do only this step.\n"
        f"Task description (public, full):\n{task_txt}\n\nPublic contract:\n{contract_txt}{rules}\n\n"
        f"Step id: {step['id']}\nInstruction: {step['instruction']}\n\n"
        f"Inputs for this step (JSON):\n{_truncate(step_inputs, 12000)}\n\n"
        f"Expected output shape: {json.dumps(step.get('expected_shape') or {}, ensure_ascii=False)}\n"
        f"Failure condition: {step.get('failure_condition') or 'none stated'}\n"
        'Return ONLY JSON matching the expected shape. If the step cannot be completed, return {"status": "cannot_complete", "reason": "..."}.'
    )


def validate_submit_envelope(parsed: Any, contract: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str], dict[str, Any]]:
    """Unified delivery envelope gate. Host may serialise complete objects but never fabricates business fields."""
    info: dict[str, Any] = {"host_serialized_paths": []}
    if not isinstance(parsed, dict):
        return None, ["envelope_not_object"], info
    errs: list[str] = []
    unknown = sorted(set(parsed) - set(_ENVELOPE_KEYS))
    if unknown:
        errs.append(f"unexpected_envelope_keys:{','.join(unknown)}")
    status = parsed.get("status")
    if status not in _ENVELOPE_STATUSES:
        errs.append(f"invalid_status:{status}")
    writes = parsed.get("writes")
    if not isinstance(writes, dict):
        errs.append("writes_not_object")
        writes = {}
    reason = parsed.get("reason")
    if reason is not None and not isinstance(reason, str):
        errs.append("reason_not_string")
    out_paths = list(contract.get("output_paths") or [])
    allowed_paths = set(out_paths)
    for path in writes:
        if not isinstance(path, str) or (allowed_paths and path not in allowed_paths):
            errs.append(f"unexpected_output_path:{path}")
    if status in ("drift_detected", "needs_review"):
        if writes:
            errs.append("stop_status_must_have_empty_writes")
        if not isinstance(reason, str) or not reason.strip():
            errs.append("missing_stop_reason")
        elif reason.lower().startswith(_TECHNICAL_REASON_PREFIXES):
            errs.append(f"technical_reason_not_legal_stop:{reason[:60]}")
        return (None if errs else {"status": status, "writes": {}, "reason": reason}), errs, info
    if status != "completed":
        return None, errs or [f"invalid_status:{status}"], info
    for req in out_paths:
        if req not in writes:
            errs.append(f"missing_output_path:{req}")
    serialized: dict[str, str] = {}
    for path, val in writes.items():
        if not isinstance(path, str) or (allowed_paths and path not in allowed_paths):
            continue
        if isinstance(val, (dict, list)):
            serialized[path] = json.dumps(val, ensure_ascii=False)
            info["host_serialized_paths"].append(path)
        elif isinstance(val, str):
            if not val.strip():
                errs.append(f"empty_output_value:{path}")
                continue
            try:
                json.loads(val)
            except ValueError as exc:
                errs.append(f"invalid_writes_json:{path}:{str(exc)[:60]}")
                continue
            serialized[path] = val
        else:
            errs.append(f"invalid_writes_value:{path}")
    if errs:
        return None, errs, info
    return {"status": "completed", "writes": serialized, "reason": reason if isinstance(reason, str) and reason.strip() else None}, [], info


def execute_task_plan(plan: dict[str, Any], *, task_description: str, contract: dict[str, Any],
                      student_call_fn: Callable[[str], str], tool_exec_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
                      max_model_calls: int = MAX_PLAN_MODEL_CALLS, max_tool_calls: int = 8, remedial_retry: bool = True,
                      inputs: dict[str, str] | None = None) -> dict[str, Any]:
    """Run a validated plan: host tool steps + Student model steps (<= max_model_calls incl. one remedy)."""
    try:
        normalized = validate_task_plan(plan)
    except TaskPlanError as exc:
        # Compile-time rejection is explicit and locatable; keep the legacy reason code for upstream arg errors.
        code = "plan_tool_input_missing" if exc.code in (
            "args_from_unknown_step", "args_from_field_undeclared", "invalid_arg_path", "input_from_unknown",
            "dependency_not_earlier_step", "args_from_references_submit",
        ) else exc.code
        return {"status": "needs_review", "reason": f"{code}:plan_invalid:{exc.code}:{exc.detail}", "writes": {},
                "failed_step": None, "failed_reasons": [exc.code], "failure_stage": "compile", "retry_count": 0,
                "retries_used": 0, "technical_failure": True, "trace": [], "model_calls": 0, "tool_calls": 0,
                "outputs": {}, "empty_tool_outputs": [], "host_actions": []}
    outputs: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    model_calls = 0
    tool_calls = 0
    retry_used = False
    retry_count = 0
    final: dict[str, Any] | None = None
    empty_tool_outputs: list[str] = []
    host_actions: list[dict[str, Any]] = []
    host_serialized: list[str] = []

    def _fail(step_id: str, reason: str, errs: list[str], *, stage: str, excerpt: str = "", reply_sha: str | None = None,
              technical: bool = True) -> dict[str, Any]:
        return {"status": "needs_review", "reason": reason, "writes": {}, "plan_id": normalized["protocol"],
                "plan_digest": plan_digest(normalized), "trace": trace, "model_calls": model_calls, "tool_calls": tool_calls,
                "failed_step": step_id, "failed_reasons": errs, "failure_stage": stage, "reply_excerpt": excerpt[:500],
                "reply_sha256": reply_sha, "retry_count": retry_count, "retries_used": 1 if retry_used else 0,
                "technical_failure": technical, "empty_tool_outputs": empty_tool_outputs, "outputs": outputs,
                "host_actions": host_actions}

    def _model_step(step: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str], str, str | None, str]:
        nonlocal model_calls, retry_used, retry_count
        step_inputs = {sid: outputs[sid] for sid in (step.get("input_from") or step.get("depends_on") or []) if sid in outputs}
        prompt = build_step_prompt(step=step, task_description=task_description, contract=contract, step_inputs=step_inputs, inputs=inputs)
        last_errs: list[str] = []
        last_excerpt = ""
        last_sha: str | None = None
        last_stage = "model_step"
        for attempt in (1, 2):
            if model_calls >= max_model_calls:
                last_errs = last_errs or ["model_call_budget_exhausted"]
                last_stage = "budget"
                break
            model_calls += 1
            raw = student_call_fn(prompt + ("\n\nYour previous reply was invalid for this step. Return ONLY the required JSON fixing: " + "; ".join(last_errs[:4]) if attempt == 2 else ""))
            raw = raw or ""
            last_excerpt = raw[:500]
            last_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            trace.append({"step": step["id"], "op": step["op"], "attempt": attempt, "reply_chars": len(raw),
                          "reply_sha256": last_sha, "reply_excerpt": raw[:300]})
            try:
                parsed = json.loads(raw)
            except ValueError:
                last_errs = ["invalid_json"]
                last_stage = "parse"
                if attempt == 1 and remedial_retry and not retry_used and model_calls < max_model_calls:
                    retry_used = True
                    retry_count += 1
                    continue
                break
            if not isinstance(parsed, dict):
                last_errs = ["not_an_object"]
                last_stage = "shape"
            elif parsed.get("status") == "cannot_complete":
                last_errs = ["student_declared_cannot_complete"]
                last_stage = "incapacity"
            elif step["op"] == "submit":
                norm_env, env_errs, env_info = validate_submit_envelope(parsed, contract)
                last_errs = env_errs
                last_stage = "submit_protocol"
                if not env_errs and norm_env is not None:
                    host_serialized.extend(env_info.get("host_serialized_paths") or [])
                    return norm_env, [], last_excerpt, last_sha, last_stage
            else:
                last_errs = _check_shape(parsed, step.get("expected_shape"))
                last_stage = "shape"
            if not last_errs:
                return parsed, [], last_excerpt, last_sha, last_stage
            if attempt == 1 and remedial_retry and not retry_used and model_calls < max_model_calls:
                retry_used = True
                retry_count += 1
                continue
            break
        return None, last_errs, last_excerpt, last_sha, last_stage

    for step in normalized["steps"]:
        op = step["op"]
        if op in PLAN_TOOL_OPS:
            if tool_calls >= max_tool_calls:
                return _fail(step["id"], f"plan_tool_budget_exhausted:{step['id']}", ["plan_tool_budget_exhausted"], stage="tool_budget")
            args = dict(step.get("args") or {})
            for k, path in (step.get("args_from") or {}).items():
                try:
                    args[k] = _resolve_path(outputs, path)
                except (KeyError, IndexError, ValueError, TypeError) as exc:
                    return _fail(step["id"], f"plan_tool_input_missing:{step['id']}:{k}", [f"plan_tool_input_missing:{path}:{type(exc).__name__}"],
                                 stage="args_from")
            arg_errs = validate_tool_arguments(op, args, phase="runtime")
            if arg_errs:
                return _fail(step["id"], f"plan_tool_input_invalid:{step['id']}", arg_errs, stage="tool_args")
            tool_calls += 1
            try:
                res = tool_exec_fn(PLAN_TOOL_OPS[op], args)
            except Exception as exc:  # tool errors are observable host evidence, never a silent pass
                res = {"ok": False, "tool": PLAN_TOOL_OPS[op], "error": f"tool_error:{type(exc).__name__}"}
            outputs[step["id"]] = res
            host_actions.append({"step": step["id"], "action": op, "tool": PLAN_TOOL_OPS[op], "ok": bool(res.get("ok", True))})
            trace.append({"step": step["id"], "op": op, "attempt": 1, "tool": PLAN_TOOL_OPS[op], "ok": bool(res.get("ok", True))})
            if not res.get("ok", True):
                return _fail(step["id"], f"tool_failed:{step['id']}:{res.get('error', 'unknown')}", [str(res.get("error") or "tool_failed")],
                             stage="tool_execution")
            result = res.get("result") if isinstance(res.get("result"), dict) else res
            if op == "check_stop_conditions" and result.get("should_stop") is True:
                status = str(result.get("status") or "needs_review")
                if status not in ("needs_review", "drift_detected"):
                    status = "needs_review"
                stop_reason = str(result.get("reason") or "missing_input")
                host_actions.append({"step": step["id"], "action": "authoritative_stop", "status": status, "reason": stop_reason})
                return {"status": status, "reason": stop_reason, "writes": {}, "plan_id": normalized["protocol"],
                        "plan_digest": plan_digest(normalized), "trace": trace, "model_calls": model_calls, "tool_calls": tool_calls,
                        "failed_step": None, "failed_reasons": [], "host_only_stop": True, "stop_evidence": result.get("evidence") or [],
                        "retry_count": retry_count, "retries_used": 1 if retry_used else 0, "technical_failure": False,
                        "empty_tool_outputs": empty_tool_outputs, "outputs": outputs, "host_actions": host_actions}
            # Record empty tool results explicitly (still visible to later steps).
            if op == "query_records" and isinstance(result, dict) and result.get("count") == 0:
                empty_tool_outputs.append(step["id"])
                trace[-1]["empty_output"] = True
            if op == "inspect_inputs" and isinstance(result, dict) and isinstance(result.get("files"), dict):
                if not any(bool(v.get("present")) for v in result["files"].values() if isinstance(v, dict)):
                    empty_tool_outputs.append(step["id"])
                    trace[-1]["empty_output"] = True
            continue
        # Check upstream tool failure for the requested inputs (defensive; we already stop on tool failure).
        for ref in list(step.get("input_from") or []) + list(step.get("depends_on") or []):
            if ref not in outputs:
                return _fail(step["id"], f"upstream_result_missing:{step['id']}:{ref}", [f"upstream_result_missing:{ref}"], stage="upstream")
        parsed, errs, excerpt, sha, stage = _model_step(step)
        if parsed is None:
            return _fail(step["id"], f"plan_step_failed:{step['id']}:{'|'.join(errs) or 'unknown'}", errs, stage=stage, excerpt=excerpt,
                         reply_sha=sha, technical=True)
        outputs[step["id"]] = parsed
        if op == "submit":
            final = parsed
    final = final or {"status": "needs_review", "reason": "plan_ended_without_submit", "writes": {}}
    return {**final, "plan_id": normalized["protocol"], "plan_digest": plan_digest(normalized), "trace": trace, "model_calls": model_calls,
            "tool_calls": tool_calls, "failed_step": None, "failed_reasons": [], "retry_count": retry_count,
            "retries_used": 1 if retry_used else 0, "technical_failure": False, "host_only_stop": False,
            "empty_tool_outputs": empty_tool_outputs, "host_serialized_paths": host_serialized, "host_actions": host_actions,
            "outputs": {k: (v if k != normalized["steps"][-1]["id"] else "final") for k, v in outputs.items()}}


__all__ = ["TASK_PLAN_PROTOCOL", "PLAN_OPS", "PLAN_TOOL_OPS", "PLAN_MODEL_OPS", "PLAN_TOOL_SPECS", "TaskPlanError",
           "validate_task_plan", "validate_tool_arguments", "validate_submit_envelope", "plan_tool_reference",
           "synthesize_task_plan", "execute_task_plan", "build_step_prompt", "plan_digest", "_resolve_path"]
