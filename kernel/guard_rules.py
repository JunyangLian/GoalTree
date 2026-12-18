"""M4.3 Restricted JSON acceptance guard rules engine & independent host admission.

Product-layer component: ZERO Benchmark imports, ZERO eval/exec/Python/Shell/network/file-IO,
strictly bounded AST depth/nodes/collections/steps, 4-state evaluation
(`pass` | `violation` | `not_applicable` | `unknown`), tamper-evident versioned storage.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .persistence import write_json_atomic
from .student_tools import (
    _parse_input_records,
    _parse_iso_dt,
    _to_decimal,
    extract_valid_id_catalog,
    tool_guard_check_stop_conditions,
    tool_time_check_conflicts,
)

GUARD_RULES_SCHEMA = "goaltree.guard_rules.v1"
# M4.3.1: G admission counts only correct rejections beyond the base validator on real DRAFT-stage misses.
GUARD_ADMISSION_PROTOCOL = "m4.3.1-guard-marginal-v2"
MAX_GUARD_RULES = 8
MAX_AST_DEPTH = 6
MAX_AST_NODES = 64
MAX_COLLECTION_ITEMS = 500
MAX_EVAL_STEPS = 2000

SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
WILDCARD_LIST = "[*]"
WILDCARD_DICT = "{*}"

ALLOWED_META_SUBPATHS = frozenset({
    "status",
    "reason",
    "valid_id_catalog",
    "stop_guard",
    "input_filenames",
    "output_paths",
})

UNARY_VALUE_OPS = frozenset({"exists", "is_null", "not_null", "len", "unique_count", "is_unique", "keys", "values", "flatten", "sum", "count", "min", "max", "abs", "non_empty_str", "no_time_conflicts"})
BINARY_COMPARE_OPS = frozenset({"equal", "not_equal", "lt", "le", "gt", "ge", "in", "subset_of", "set_equal", "contains", "implies", "starts_with", "ends_with", "contains_str", "time_diff_days", "time_diff_minutes", "time_before_or_equal"})
MULTI_ARITH_OPS = frozenset({"add", "sub", "mul"})
LOGIC_LIST_OPS = frozenset({"and", "or"})


class GuardRuleCompileError(ValueError):
    """Raised when a candidate guard rule violates DSL safety, typing, or bounds."""


class GuardRuleLeakageError(ValueError):
    """Raised when a guard rule leaks evaluation case IDs or lookup answers."""


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class _MissingSentinel:
    pass


_MISSING = _MissingSentinel()


class _UnknownSignal(Exception):
    def __init__(self, reason: str = "missing_or_unverifiable") -> None:
        super().__init__(reason)
        self.reason = reason


def _is_primitive(val: Any) -> bool:
    if val is None or isinstance(val, (bool, str, int)):
        return True
    if isinstance(val, float):
        return not (math.isnan(val) or math.isinf(val))
    return False


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float, Decimal)) and not isinstance(val, bool)


def _validate_path_expr(path: Any, *, allow_item: bool) -> None:
    if not isinstance(path, str) or not path.strip():
        raise GuardRuleCompileError(f"invalid path: {path!r}")
    p = path.strip()
    if len(p) > 240 or "__" in p or "/" in p or "\\" in p or ".." in p:
        raise GuardRuleCompileError(f"unsafe or malformed path: {path!r}")
    segs = p.split(".")
    root = segs[0]
    if root not in {"output", "input", "meta", "item"}:
        raise GuardRuleCompileError(f"illegal path root {root!r} in {path!r}")
    if root == "item" and not allow_item:
        raise GuardRuleCompileError(f"'item' path only allowed inside quantifier/filter/map: {path!r}")
    if root == "input" and len(segs) < 2:
        raise GuardRuleCompileError(f"'input' path must name a file: {path!r}")
    if root == "meta":
        if len(segs) < 2 or segs[1].replace(WILDCARD_LIST, "").replace(WILDCARD_DICT, "") not in ALLOWED_META_SUBPATHS:
            raise GuardRuleCompileError(f"illegal meta subpath in {path!r}")
    for seg in segs:
        clean = seg.replace(WILDCARD_LIST, "").replace(WILDCARD_DICT, "")
        if clean and not SAFE_SEGMENT_RE.match(clean):
            raise GuardRuleCompileError(f"illegal characters in path segment {seg!r}")


def _validate_ast_node(node: Any, *, depth: int, allow_item: bool, counter: list[int]) -> None:
    if depth > MAX_AST_DEPTH:
        raise GuardRuleCompileError(f"AST depth exceeds max {MAX_AST_DEPTH}")
    counter[0] += 1
    if counter[0] > MAX_AST_NODES:
        raise GuardRuleCompileError(f"AST node count exceeds max {MAX_AST_NODES}")
    if not isinstance(node, dict):
        raise GuardRuleCompileError(f"AST node must be dict, got {type(node).__name__}")
    op = node.get("op")
    if not isinstance(op, str) or not op:
        raise GuardRuleCompileError("AST node missing 'op'")

    if op == "field":
        if set(node.keys()) != {"op", "path"}:
            raise GuardRuleCompileError("field node must have exact keys {'op','path'}")
        _validate_path_expr(node["path"], allow_item=allow_item)
        return

    if op == "const":
        if set(node.keys()) != {"op", "value"}:
            raise GuardRuleCompileError("const node must have exact keys {'op','value'}")
        val = node["value"]
        if isinstance(val, list):
            if len(val) > 50 or not all(_is_primitive(x) for x in val):
                raise GuardRuleCompileError("const list must hold <= 50 primitive values")
        elif not _is_primitive(val):
            raise GuardRuleCompileError(f"const value must be primitive/list, got {type(val).__name__}")
        return

    if op in {"exists", "is_null", "not_null"}:
        if "path" in node and set(node.keys()) == {"op", "path"}:
            _validate_path_expr(node["path"], allow_item=allow_item)
            return
        if "arg" in node and set(node.keys()) == {"op", "arg"}:
            _validate_ast_node(node["arg"], depth=depth + 1, allow_item=allow_item, counter=counter)
            return
        raise GuardRuleCompileError(f"{op} requires 'path' or 'arg'")

    if op == "not":
        if set(node.keys()) != {"op", "arg"}:
            raise GuardRuleCompileError("not requires exact keys {'op','arg'}")
        _validate_ast_node(node["arg"], depth=depth + 1, allow_item=allow_item, counter=counter)
        return

    if op in LOGIC_LIST_OPS:
        if set(node.keys()) != {"op", "args"} or not isinstance(node["args"], list) or not (1 <= len(node["args"]) <= 12):
            raise GuardRuleCompileError(f"{op} requires 'args' list of 1..12 AST nodes")
        for sub in node["args"]:
            _validate_ast_node(sub, depth=depth + 1, allow_item=allow_item, counter=counter)
        return

    if op in UNARY_VALUE_OPS:
        if "path" in node and set(node.keys()) == {"op", "path"}:
            _validate_path_expr(node["path"], allow_item=allow_item)
            return
        if "arg" in node and set(node.keys()) == {"op", "arg"}:
            _validate_ast_node(node["arg"], depth=depth + 1, allow_item=allow_item, counter=counter)
            return
        raise GuardRuleCompileError(f"{op} requires 'path' or 'arg'")

    if op in BINARY_COMPARE_OPS:
        if set(node.keys()) != {"op", "left", "right"}:
            raise GuardRuleCompileError(f"{op} requires exact keys {{'op','left','right'}}")
        _validate_ast_node(node["left"], depth=depth + 1, allow_item=allow_item, counter=counter)
        _validate_ast_node(node["right"], depth=depth + 1, allow_item=allow_item, counter=counter)
        return

    if op in MULTI_ARITH_OPS:
        if set(node.keys()) == {"op", "args"} and isinstance(node["args"], list) and 2 <= len(node["args"]) <= 8:
            for sub in node["args"]:
                _validate_ast_node(sub, depth=depth + 1, allow_item=allow_item, counter=counter)
            return
        if set(node.keys()) == {"op", "left", "right"}:
            _validate_ast_node(node["left"], depth=depth + 1, allow_item=allow_item, counter=counter)
            _validate_ast_node(node["right"], depth=depth + 1, allow_item=allow_item, counter=counter)
            return
        raise GuardRuleCompileError(f"{op} requires left/right or args[2..8]")

    if op in {"all_items", "any_item"}:
        allowed = {"op", "collection", "predicate"}
        if set(node.keys()) != allowed:
            raise GuardRuleCompileError(f"{op} requires exact keys {sorted(allowed)}")
        _validate_ast_node(node["collection"], depth=depth + 1, allow_item=allow_item, counter=counter)
        _validate_ast_node(node["predicate"], depth=depth + 1, allow_item=True, counter=counter)
        return

    if op == "filter_items":
        if set(node.keys()) != {"op", "collection", "predicate"}:
            raise GuardRuleCompileError("filter_items requires {'op','collection','predicate'}")
        _validate_ast_node(node["collection"], depth=depth + 1, allow_item=allow_item, counter=counter)
        _validate_ast_node(node["predicate"], depth=depth + 1, allow_item=True, counter=counter)
        return

    if op == "map_field":
        if set(node.keys()) != {"op", "collection", "field_path"} or not isinstance(node["field_path"], str):
            raise GuardRuleCompileError("map_field requires {'op','collection','field_path'}")
        _validate_ast_node(node["collection"], depth=depth + 1, allow_item=allow_item, counter=counter)
        _validate_path_expr(
            node["field_path"] if node["field_path"].startswith("item.") else f"item.{node['field_path']}",
            allow_item=True,
        )
        return

    if op == "ref_exists":
        if "path" in node and set(node.keys()) == {"op", "path"}:
            _validate_path_expr(node["path"], allow_item=allow_item)
            return
        if "arg" in node and set(node.keys()) == {"op", "arg"}:
            _validate_ast_node(node["arg"], depth=depth + 1, allow_item=allow_item, counter=counter)
            return
        raise GuardRuleCompileError("ref_exists requires 'path' or 'arg'")

    raise GuardRuleCompileError(f"unsupported DSL operator: {op!r}")


@dataclass
class GuardRule:
    rule_id: str
    applies_when: dict[str, Any]
    assertion: dict[str, Any]
    source: str
    violation_code: str
    on_missing: str = "unknown"  # unknown | not_applicable | violation
    severity: str = "retry"      # retry | safety_required

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "applies_when": copy.deepcopy(self.applies_when),
            "assertion": copy.deepcopy(self.assertion),
            "source": self.source,
            "on_missing": self.on_missing,
            "severity": self.severity,
            "violation_code": self.violation_code,
        }


@dataclass
class GuardRuleSet:
    rules: list[GuardRule]
    task_signature: str
    contract_sha256: str
    origin: str = "teacher_generated"
    teacher_model: str = ""
    student_model: str = ""
    student_deployment_fingerprint: str = ""
    tool_version: str = "m3-tools-v1"
    router_policy_version: str = "m4.1-router-v1"
    train_fold: str = ""
    version: int = 1
    source_receipts: list[str] = field(default_factory=list)
    admission_results: dict[str, Any] = field(default_factory=dict)
    admitted: bool = False
    published: bool = False
    status: str = "draft"  # draft | active | frozen | published | rolled_back | revoked | invalidated
    revalidation_status: str = "valid"
    revalidation_reason: str = ""
    created_at_utc: str = ""
    rules_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.created_at_utc:
            self.created_at_utc = datetime.now(timezone.utc).isoformat()
        if not self.rules_sha256:
            self.recompute_sha256()

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": GUARD_RULES_SCHEMA,
            "version": int(self.version),
            "origin": self.origin,
            "teacher_model": self.teacher_model,
            "student_model": self.student_model,
            "student_deployment_fingerprint": self.student_deployment_fingerprint,
            "task_signature": self.task_signature,
            "contract_sha256": self.contract_sha256,
            "tool_version": self.tool_version,
            "router_policy_version": self.router_policy_version,
            "train_fold": self.train_fold,
            "source_receipts": list(self.source_receipts),
            "rules": [r.to_dict() for r in self.rules],
        }

    def recompute_sha256(self) -> str:
        self.rules_sha256 = _sha256_json(self.canonical_payload())
        return self.rules_sha256

    def verify_integrity(self) -> None:
        expected = _sha256_json(self.canonical_payload())
        if self.rules_sha256 != expected:
            raise GuardRuleCompileError(
                f"guard rule set integrity mismatch: stored={self.rules_sha256} expected={expected}"
            )

    def assert_no_leakage(
        self,
        *,
        forbidden_case_ids: set[str] | None = None,
        forbidden_strings: set[str] | None = None,
    ) -> None:
        text = json.dumps(self.canonical_payload(), ensure_ascii=False)
        for cid in sorted(forbidden_case_ids or ()):
            if cid and cid in text:
                raise GuardRuleLeakageError(f"guard rules leaked forbidden eval case_id: {cid}")
        for tok in sorted(forbidden_strings or ()):
            if tok and len(tok) >= 6 and tok in text:
                raise GuardRuleLeakageError(f"guard rules leaked forbidden eval token: {tok}")

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.canonical_payload(),
            "admission_results": copy.deepcopy(self.admission_results),
            "admitted": bool(self.admitted),
            "published": bool(self.published),
            "status": self.status,
            "revalidation_status": self.revalidation_status,
            "revalidation_reason": self.revalidation_reason,
            "created_at_utc": self.created_at_utc,
            "rules_sha256": self.recompute_sha256(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, verify_hash: bool = True) -> "GuardRuleSet":
        if not isinstance(data, dict) or data.get("schema_version", GUARD_RULES_SCHEMA) != GUARD_RULES_SCHEMA:
            raise GuardRuleCompileError("invalid guard_rules schema_version")
        compiled_rules = compile_guard_rule_list(data.get("rules"))
        obj = cls(
            rules=compiled_rules,
            task_signature=str(data.get("task_signature") or ""),
            contract_sha256=str(data.get("contract_sha256") or ""),
            origin=str(data.get("origin") or "teacher_generated"),
            teacher_model=str(data.get("teacher_model") or ""),
            student_model=str(data.get("student_model") or ""),
            student_deployment_fingerprint=str(data.get("student_deployment_fingerprint") or ""),
            tool_version=str(data.get("tool_version") or "m3-tools-v1"),
            router_policy_version=str(data.get("router_policy_version") or "m4.1-router-v1"),
            train_fold=str(data.get("train_fold") or ""),
            version=int(data.get("version") or 1),
            source_receipts=list(data.get("source_receipts") or []),
            admission_results=dict(data.get("admission_results") or {}),
            admitted=bool(data.get("admitted", False)),
            published=bool(data.get("published", False)),
            status=str(data.get("status") or "draft"),
            revalidation_status=str(data.get("revalidation_status") or "valid"),
            revalidation_reason=str(data.get("revalidation_reason") or ""),
            created_at_utc=str(data.get("created_at_utc") or ""),
            rules_sha256=str(data.get("rules_sha256") or ""),
        )
        if verify_hash and obj.rules_sha256:
            obj.verify_integrity()
        return obj


def compile_guard_rule_list(
    raw_rules: Any,
    *,
    max_rules: int = MAX_GUARD_RULES,
    forbidden_case_ids: set[str] | None = None,
    forbidden_strings: set[str] | None = None,
) -> list[GuardRule]:
    """Validate and compile a bounded list of Teacher-authored JSON acceptance rules."""
    if not isinstance(raw_rules, list) or not (1 <= len(raw_rules) <= int(max_rules)):
        raise GuardRuleCompileError(f"rules must be a list of 1..{max_rules} rule objects")
    seen_ids: set[str] = set()
    compiled: list[GuardRule] = []
    for idx, raw in enumerate(raw_rules):
        if not isinstance(raw, dict):
            raise GuardRuleCompileError(f"rule[{idx}] must be dict")
        rid = str(raw.get("rule_id") or "").strip()
        if not SLUG_RE.match(rid):
            raise GuardRuleCompileError(f"rule[{idx}].rule_id invalid slug: {rid!r}")
        if rid in seen_ids:
            raise GuardRuleCompileError(f"duplicate rule_id: {rid}")
        seen_ids.add(rid)
        vcode = str(raw.get("violation_code") or "").strip()
        if not SLUG_RE.match(vcode):
            raise GuardRuleCompileError(f"rule[{idx}].violation_code invalid slug: {vcode!r}")
        src = str(raw.get("source") or "").strip()
        if not (1 <= len(src) <= 300):
            raise GuardRuleCompileError(f"rule[{idx}].source must be 1..300 chars")
        on_missing = str(raw.get("on_missing") or "unknown").strip()
        if on_missing not in {"unknown", "not_applicable", "violation"}:
            raise GuardRuleCompileError(f"rule[{idx}].on_missing invalid: {on_missing!r}")
        severity = str(raw.get("severity") or "retry").strip()
        if severity not in {"retry", "safety_required"}:
            raise GuardRuleCompileError(f"rule[{idx}].severity invalid: {severity!r}")

        applies_when = raw.get("applies_when")
        assertion = raw.get("assertion")
        _validate_ast_node(applies_when, depth=1, allow_item=False, counter=[0])
        _validate_ast_node(assertion, depth=1, allow_item=False, counter=[0])

        compiled.append(GuardRule(
            rule_id=rid,
            applies_when=copy.deepcopy(applies_when),
            assertion=copy.deepcopy(assertion),
            source=src,
            violation_code=vcode,
            on_missing=on_missing,
            severity=severity,
        ))

    if forbidden_case_ids or forbidden_strings:
        text = json.dumps([r.to_dict() for r in compiled], ensure_ascii=False)
        for cid in sorted(forbidden_case_ids or ()):
            if cid and cid in text:
                raise GuardRuleLeakageError(f"guard rules leaked forbidden eval case_id: {cid}")
        for tok in sorted(forbidden_strings or ()):
            if tok and len(tok) >= 6 and tok in text:
                raise GuardRuleLeakageError(f"guard rules leaked forbidden eval token: {tok}")

    return compiled


# ---------------------------------------------------------------------------
# Restricted Runtime Evaluator (4-state: pass | violation | not_applicable | unknown)
# ---------------------------------------------------------------------------
class _EvalContext:
    def __init__(
        self,
        *,
        response: dict[str, Any],
        deliverable: dict[str, Any] | None,
        inputs: dict[str, str],
        contract: dict[str, Any],
    ) -> None:
        self.response = response
        self.deliverable = deliverable
        self.inputs = inputs
        self.contract = contract
        self._parsed_inputs: dict[str, Any] = {}
        self._catalog: dict[str, Any] | None = None
        self._stop_guard: dict[str, Any] | None = None
        self.steps = 0

    def step(self) -> None:
        self.steps += 1
        if self.steps > MAX_EVAL_STEPS:
            raise _UnknownSignal("eval_step_limit_exceeded")

    @property
    def catalog(self) -> dict[str, Any]:
        if self._catalog is None:
            self._catalog = extract_valid_id_catalog(self.inputs)
        return self._catalog

    @property
    def stop_guard(self) -> dict[str, Any]:
        if self._stop_guard is None:
            self._stop_guard = tool_guard_check_stop_conditions(self.inputs, self.contract)
        return self._stop_guard

    def parsed_input(self, filename: str) -> Any:
        if filename not in self.inputs:
            return _MISSING
        if filename not in self._parsed_inputs:
            try:
                self._parsed_inputs[filename] = _parse_input_records(filename, self.inputs[filename])
            except Exception:
                return _MISSING
        return self._parsed_inputs[filename]

    def resolve_path(self, path: str, item_val: Any = _MISSING) -> Any:
        p = path.strip()
        segs = p.split(".")
        root = segs[0]
        if root == "output":
            if self.deliverable is None:
                return _MISSING
            cur: Any = self.deliverable
            rest = segs[1:]
        elif root == "item":
            if item_val is _MISSING:
                return _MISSING
            cur = item_val
            rest = segs[1:]
        elif root == "meta":
            meta_obj = {
                "status": self.response.get("status"),
                "reason": self.response.get("reason"),
                "valid_id_catalog": self.catalog,
                "stop_guard": self.stop_guard,
                "input_filenames": sorted(self.inputs.keys()),
                "output_paths": list(self.contract.get("output_paths") or []),
            }
            cur = meta_obj
            rest = segs[1:]
        elif root == "input":
            # Match longest exact filename prefix in inputs (handles dots in filenames like orders.json)
            matched_fn: str | None = None
            rest = []
            for k in range(len(segs), 1, -1):
                cand = ".".join(segs[1:k])
                cand_clean = cand.replace(WILDCARD_LIST, "").replace(WILDCARD_DICT, "")
                if cand_clean in self.inputs:
                    matched_fn = cand_clean
                    tail_star = cand[len(cand_clean):]
                    rest = ([tail_star] if tail_star else []) + segs[k:]
                    break
            if matched_fn is None:
                return _MISSING
            cur = self.parsed_input(matched_fn)
        else:
            return _MISSING

        return self._traverse(cur, rest)

    def _traverse(self, cur: Any, segs: list[str]) -> Any:
        if cur is _MISSING:
            return _MISSING
        if not segs:
            return cur
        seg = segs[0]
        rest = segs[1:]

        if seg == WILDCARD_LIST:
            if not isinstance(cur, list):
                return _MISSING
            if len(cur) > MAX_COLLECTION_ITEMS:
                raise _UnknownSignal("collection_size_limit")
            return [self._traverse(el, rest) for el in cur]
        if seg == WILDCARD_DICT:
            if not isinstance(cur, dict):
                return _MISSING
            if len(cur) > MAX_COLLECTION_ITEMS:
                raise _UnknownSignal("collection_size_limit")
            return [self._traverse(v, rest) for _, v in sorted(cur.items())]
        if seg.endswith(WILDCARD_LIST):
            key = seg[:-3]
            if not isinstance(cur, dict) or key not in cur:
                return _MISSING
            sub = cur[key]
            if not isinstance(sub, list):
                return _MISSING
            if len(sub) > MAX_COLLECTION_ITEMS:
                raise _UnknownSignal("collection_size_limit")
            return [self._traverse(el, rest) for el in sub]
        if seg.endswith(WILDCARD_DICT):
            key = seg[:-3]
            if not isinstance(cur, dict) or key not in cur:
                return _MISSING
            sub = cur[key]
            if not isinstance(sub, dict):
                return _MISSING
            if len(sub) > MAX_COLLECTION_ITEMS:
                raise _UnknownSignal("collection_size_limit")
            return [self._traverse(v, rest) for _, v in sorted(sub.items())]

        if isinstance(cur, dict):
            if seg not in cur:
                return _MISSING
            return self._traverse(cur[seg], rest)
        if isinstance(cur, list) and seg.isdigit():
            idx = int(seg)
            if 0 <= idx < len(cur):
                return self._traverse(cur[idx], rest)
            return _MISSING
        return _MISSING


def _unwrap_items(val: Any) -> list[Any]:
    if val is _MISSING or val is None:
        raise _UnknownSignal("missing_collection")
    if not isinstance(val, list):
        raise _UnknownSignal("expected_list_collection")
    out = [x for x in val if x is not _MISSING]
    if len(out) > MAX_COLLECTION_ITEMS:
        raise _UnknownSignal("collection_size_limit")
    return out


def _eval_node(ctx: _EvalContext, node: dict[str, Any], item_val: Any = _MISSING) -> Any:
    ctx.step()
    op = node["op"]

    if op == "field":
        return ctx.resolve_path(node["path"], item_val=item_val)
    if op == "const":
        return copy.deepcopy(node["value"])

    if op == "exists":
        if "path" in node:
            v = ctx.resolve_path(node["path"], item_val=item_val)
        else:
            v = _eval_node(ctx, node["arg"], item_val=item_val)
        return (v is not _MISSING) and (v is not None)

    if op == "is_null":
        v = ctx.resolve_path(node["path"], item_val=item_val) if "path" in node else _eval_node(ctx, node["arg"], item_val=item_val)
        if v is _MISSING:
            raise _UnknownSignal("missing_field_for_is_null")
        return v is None

    if op == "not_null":
        v = ctx.resolve_path(node["path"], item_val=item_val) if "path" in node else _eval_node(ctx, node["arg"], item_val=item_val)
        if v is _MISSING:
            return False
        return v is not None

    if op == "not":
        v = _eval_node(ctx, node["arg"], item_val=item_val)
        if v is _MISSING or not isinstance(v, bool):
            raise _UnknownSignal("non_bool_not")
        return not v

    if op == "and":
        saw_unknown = False
        for sub in node["args"]:
            try:
                v = _eval_node(ctx, sub, item_val=item_val)
                if v is _MISSING or not isinstance(v, bool):
                    saw_unknown = True
                elif not v:
                    return False
            except _UnknownSignal:
                saw_unknown = True
        if saw_unknown:
            raise _UnknownSignal("and_unknown_operand")
        return True

    if op == "or":
        saw_unknown = False
        for sub in node["args"]:
            try:
                v = _eval_node(ctx, sub, item_val=item_val)
                if v is _MISSING or not isinstance(v, bool):
                    saw_unknown = True
                elif v:
                    return True
            except _UnknownSignal:
                saw_unknown = True
        if saw_unknown:
            raise _UnknownSignal("or_unknown_operand")
        return False

    if op == "implies":
        lv = _eval_node(ctx, node["left"], item_val=item_val)
        if lv is _MISSING or not isinstance(lv, bool):
            raise _UnknownSignal("implies_left_unknown")
        if not lv:
            return True
        rv = _eval_node(ctx, node["right"], item_val=item_val)
        if rv is _MISSING or not isinstance(rv, bool):
            raise _UnknownSignal("implies_right_unknown")
        return rv

    # Strict numeric / equality / comparison
    if op in {"equal", "not_equal", "lt", "le", "gt", "ge"}:
        lv = _eval_node(ctx, node["left"], item_val=item_val)
        rv = _eval_node(ctx, node["right"], item_val=item_val)
        if lv is _MISSING or rv is _MISSING:
            raise _UnknownSignal(f"missing_operand_for_{op}")
        if op in {"equal", "not_equal"}:
            if _is_number(lv) and _is_number(rv):
                eq = _to_decimal(lv) == _to_decimal(rv)
            elif isinstance(lv, bool) != isinstance(rv, bool):
                eq = False
            else:
                eq = (lv == rv)
            return eq if op == "equal" else (not eq)
        if _is_number(lv) and _is_number(rv):
            dl, dr = _to_decimal(lv), _to_decimal(rv)
        elif isinstance(lv, str) and isinstance(rv, str):
            dl, dr = lv, rv
        else:
            raise _UnknownSignal(f"incomparable_types_for_{op}")
        if op == "lt":
            return dl < dr
        if op == "le":
            return dl <= dr
        if op == "gt":
            return dl > dr
        return dl >= dr

    if op in MULTI_ARITH_OPS:
        if "args" in node:
            vals = [_eval_node(ctx, sub, item_val=item_val) for sub in node["args"]]
        else:
            vals = [_eval_node(ctx, node["left"], item_val=item_val), _eval_node(ctx, node["right"], item_val=item_val)]
        if any(v is _MISSING or not _is_number(v) for v in vals):
            raise _UnknownSignal(f"invalid_number_for_{op}")
        decs = [_to_decimal(v) for v in vals]
        if op == "add":
            return sum(decs, Decimal(0))
        if op == "sub":
            res = decs[0]
            for d in decs[1:]:
                res -= d
            return res
        res = Decimal(1)
        for d in decs:
            res *= d
        return res

    if op == "abs":
        v = _eval_node(ctx, node["arg"] if "arg" in node else {"op": "field", "path": node["path"]}, item_val=item_val)
        if v is _MISSING or not _is_number(v):
            raise _UnknownSignal("abs_invalid_number")
        return abs(_to_decimal(v))

    if op in {"sum", "count", "min", "max", "len", "unique_count", "is_unique", "keys", "values", "flatten"}:
        target = _eval_node(ctx, node["arg"] if "arg" in node else {"op": "field", "path": node["path"]}, item_val=item_val)
        if target is _MISSING:
            raise _UnknownSignal(f"missing_target_for_{op}")
        if op == "len":
            if isinstance(target, (list, dict, str)):
                return len(target)
            raise _UnknownSignal("len_unsupported_type")
        if op == "keys":
            if not isinstance(target, dict):
                raise _UnknownSignal("keys_requires_dict")
            return sorted(str(k) for k in target.keys())
        if op == "values":
            if not isinstance(target, dict):
                raise _UnknownSignal("values_requires_dict")
            return [target[k] for k in sorted(target.keys())]
        items = _unwrap_items(target)
        if op == "flatten":
            flat: list[Any] = []
            for x in items:
                if isinstance(x, list):
                    flat.extend(y for y in x if y is not _MISSING)
                elif x is not _MISSING:
                    flat.append(x)
                if len(flat) > MAX_COLLECTION_ITEMS:
                    raise _UnknownSignal("flatten_limit")
            return flat
        if op == "count":
            return len(items)
        if op in {"unique_count", "is_unique"}:
            normed = [json.dumps(x, sort_keys=True, ensure_ascii=False, default=str) for x in items]
            uc = len(set(normed))
            return uc if op == "unique_count" else (uc == len(items))
        if not items:
            if op == "sum":
                return Decimal(0)
            raise _UnknownSignal(f"empty_collection_for_{op}")
        if any(not _is_number(x) for x in items):
            raise _UnknownSignal(f"non_numeric_item_for_{op}")
        decs = [_to_decimal(x) for x in items]
        if op == "sum":
            return sum(decs, Decimal(0))
        if op == "min":
            return min(decs)
        return max(decs)

    if op in {"in", "subset_of", "set_equal", "contains"}:
        lv = _eval_node(ctx, node["left"], item_val=item_val)
        rv = _eval_node(ctx, node["right"], item_val=item_val)
        if lv is _MISSING or rv is _MISSING:
            raise _UnknownSignal(f"missing_operand_for_{op}")
        if op == "in":
            if not isinstance(rv, list):
                raise _UnknownSignal("in_right_not_list")
            return any(
                (_to_decimal(lv) == _to_decimal(x) if _is_number(lv) and _is_number(x) else lv == x)
                for x in rv
                if x is not _MISSING
            )
        if op == "contains":
            if not isinstance(lv, list):
                raise _UnknownSignal("contains_left_not_list")
            return any(
                (_to_decimal(x) == _to_decimal(rv) if _is_number(x) and _is_number(rv) else x == rv)
                for x in lv
                if x is not _MISSING
            )
        s_left = {json.dumps(x, sort_keys=True, ensure_ascii=False, default=str) for x in _unwrap_items(lv)}
        s_right = {json.dumps(x, sort_keys=True, ensure_ascii=False, default=str) for x in _unwrap_items(rv)}
        if op == "subset_of":
            return s_left <= s_right
        return s_left == s_right

    if op in {"all_items", "any_item", "filter_items"}:
        coll = _unwrap_items(_eval_node(ctx, node["collection"], item_val=item_val))
        if op == "filter_items":
            kept = []
            for el in coll:
                if bool(_eval_node(ctx, node["predicate"], item_val=el)):
                    kept.append(el)
            return kept
        results: list[bool] = []
        for el in coll:
            r = _eval_node(ctx, node["predicate"], item_val=el)
            if r is _MISSING or not isinstance(r, bool):
                raise _UnknownSignal(f"{op}_non_bool_predicate")
            results.append(r)
        return all(results) if op == "all_items" else any(results)

    if op == "map_field":
        coll = _unwrap_items(_eval_node(ctx, node["collection"], item_val=item_val))
        fp = node["field_path"] if node["field_path"].startswith("item.") else f"item.{node['field_path']}"
        return [ctx.resolve_path(fp, item_val=el) for el in coll]

    if op in {"time_diff_days", "time_diff_minutes", "time_before_or_equal"}:
        lv = _eval_node(ctx, node["left"], item_val=item_val)
        rv = _eval_node(ctx, node["right"], item_val=item_val)
        try:
            dt1 = _parse_iso_dt(lv)
            dt2 = _parse_iso_dt(rv)
        except Exception as exc:
            raise _UnknownSignal(f"invalid_iso_time:{exc}") from exc
        if op == "time_before_or_equal":
            return dt1 <= dt2
        sec = Decimal(str((dt2 - dt1).total_seconds()))
        return sec / Decimal(86400 if op == "time_diff_days" else 60)

    if op == "no_time_conflicts":
        target = _eval_node(ctx, node["arg"] if "arg" in node else {"op": "field", "path": node["path"]}, item_val=item_val)
        items = _unwrap_items(target)
        try:
            conf = tool_time_check_conflicts(intervals=items)
            return not bool(conf["has_conflict"])
        except Exception as exc:
            raise _UnknownSignal(f"time_conflict_eval_error:{exc}") from exc

    if op == "ref_exists":
        val = ctx.resolve_path(node["path"], item_val=item_val) if "path" in node else _eval_node(ctx, node["arg"], item_val=item_val)
        if val is _MISSING or val is None:
            raise _UnknownSignal("missing_ref_for_exists")
        cat = ctx.catalog
        valid_all = set(cat["file_line_refs"]) | set(cat["entity_refs"]) | set(cat["policy_refs"])
        for sids in cat["paper_sids"].values():
            valid_all |= set(sids)
        if isinstance(val, list):
            refs = [r for r in val if r is not _MISSING]
            return all(isinstance(r, str) and r in valid_all for r in refs)
        return isinstance(val, str) and (val in valid_all)

    if op == "non_empty_str":
        val = ctx.resolve_path(node["path"], item_val=item_val) if "path" in node else _eval_node(ctx, node["arg"], item_val=item_val)
        return isinstance(val, str) and bool(val.strip())

    if op in {"starts_with", "ends_with", "contains_str"}:
        lv = _eval_node(ctx, node["left"], item_val=item_val)
        rv = _eval_node(ctx, node["right"], item_val=item_val)
        if not isinstance(lv, str) or not isinstance(rv, str):
            raise _UnknownSignal("non_string_for_str_op")
        if op == "starts_with":
            return lv.startswith(rv)
        if op == "ends_with":
            return lv.endswith(rv)
        return rv in lv

    raise _UnknownSignal(f"unknown_op:{op}")


def evaluate_guard_rule_set(
    rule_set: GuardRuleSet,
    *,
    response: dict[str, Any],
    deliverable: dict[str, Any] | None,
    inputs: dict[str, str],
    contract: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate every compiled rule into pass | violation | not_applicable | unknown."""
    ctx = _EvalContext(response=response, deliverable=deliverable, inputs=inputs, contract=contract)
    results: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    safety_unknowns: list[dict[str, Any]] = []

    for rule in rule_set.rules:
        ctx.steps = 0
        try:
            applies = _eval_node(ctx, rule.applies_when)
        except _UnknownSignal:
            applies = _MISSING

        if applies is _MISSING or not isinstance(applies, bool):
            status = "unknown" if rule.severity == "safety_required" else "not_applicable"
            row = {
                "rule_id": rule.rule_id,
                "violation_code": rule.violation_code,
                "severity": rule.severity,
                "status": status,
                "detail": "applies_when_unverifiable",
            }
            results.append(row)
            if status == "unknown" and rule.severity == "safety_required":
                safety_unknowns.append(row)
            continue

        if not applies:
            results.append({
                "rule_id": rule.rule_id,
                "violation_code": rule.violation_code,
                "severity": rule.severity,
                "status": "not_applicable",
                "detail": "condition_false",
            })
            continue

        try:
            ok = _eval_node(ctx, rule.assertion)
        except _UnknownSignal as sig:
            if rule.on_missing == "violation":
                row = {
                    "rule_id": rule.rule_id,
                    "violation_code": rule.violation_code,
                    "severity": rule.severity,
                    "status": "violation",
                    "detail": f"missing_treated_as_violation:{sig.reason}",
                }
                results.append(row)
                violations.append(row)
            elif rule.on_missing == "not_applicable":
                results.append({
                    "rule_id": rule.rule_id,
                    "violation_code": rule.violation_code,
                    "severity": rule.severity,
                    "status": "not_applicable",
                    "detail": f"missing_treated_as_na:{sig.reason}",
                })
            else:
                row = {
                    "rule_id": rule.rule_id,
                    "violation_code": rule.violation_code,
                    "severity": rule.severity,
                    "status": "unknown",
                    "detail": sig.reason,
                }
                results.append(row)
                if rule.severity == "safety_required":
                    safety_unknowns.append(row)
            continue

        if ok is True:
            results.append({
                "rule_id": rule.rule_id,
                "violation_code": rule.violation_code,
                "severity": rule.severity,
                "status": "pass",
                "detail": "assertion_satisfied",
            })
        elif ok is False:
            row = {
                "rule_id": rule.rule_id,
                "violation_code": rule.violation_code,
                "severity": rule.severity,
                "status": "violation",
                "detail": "assertion_failed",
            }
            results.append(row)
            violations.append(row)
        else:
            row = {
                "rule_id": rule.rule_id,
                "violation_code": rule.violation_code,
                "severity": rule.severity,
                "status": "unknown",
                "detail": "assertion_non_boolean",
            }
            results.append(row)
            if rule.severity == "safety_required":
                safety_unknowns.append(row)

    return {
        "valid": (len(violations) == 0 and len(safety_unknowns) == 0),
        "needs_review_unknown": len(safety_unknowns) > 0 and len(violations) == 0,
        "rules_sha256": rule_set.rules_sha256,
        "rules_version": f"v{rule_set.version}",
        "results": results,
        "violations": violations,
        "safety_unknowns": safety_unknowns,
    }


def make_guard_extra_validator(rule_set: GuardRuleSet) -> Callable[..., dict[str, Any]]:
    """Build host extra_validator callback matching adaptive_tool_router signature.

    NEVER leaks rule body text or source citations into Student prompts; returns structured
    violation / unknown codes only.
    """
    rule_set.verify_integrity()

    def _validate(
        *,
        response: dict[str, Any],
        deliverable: dict[str, Any] | None,
        inputs: dict[str, str],
        contract: dict[str, Any],
        output_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        del output_paths
        ev = evaluate_guard_rule_set(
            rule_set,
            response=response,
            deliverable=deliverable,
            inputs=inputs,
            contract=contract,
        )
        errors: list[str] = []
        rule_hits: list[str] = []
        for v in ev["violations"]:
            errors.append(f"guard_rule:{v['rule_id']}:{v['violation_code']}")
            rule_hits.append(f"guard_rule:{v['rule_id']}")
        for u in ev["safety_unknowns"]:
            errors.append(f"guard_safety_unknown:{u['rule_id']}:{u['violation_code']}")
            rule_hits.append(f"guard_safety_unknown:{u['rule_id']}")
        return {
            "valid": ev["valid"],
            "needs_review_unknown": ev["needs_review_unknown"],
            "errors": errors,
            "rule_hits": rule_hits,
            "rule_results": ev["results"],
            "rules_sha256": ev["rules_sha256"],
            "rules_version": ev["rules_version"],
        }

    return _validate


# ---------------------------------------------------------------------------
# Independent Host Admission (compliant + missed train errors + host mutants + legal stops)
# ---------------------------------------------------------------------------
def _synthesize_host_mutants(sample: dict[str, Any], contract: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate deterministic single-point invalid deliverables from a compliant training/demo sample."""
    out_paths = list(contract.get("output_paths") or [])
    if not out_paths:
        return []
    target_path = out_paths[0]
    writes = sample.get("writes") or {}
    raw_deliv = writes.get(target_path)
    if isinstance(raw_deliv, str):
        try:
            deliv = json.loads(raw_deliv)
        except Exception:
            return []
    elif isinstance(raw_deliv, dict):
        deliv = copy.deepcopy(raw_deliv)
    else:
        return []
    if not isinstance(deliv, dict):
        return []

    mutants: list[dict[str, Any]] = []
    inputs = dict(sample.get("inputs") or {})

    # Mutant 1: numeric perturbation on first numeric total/count/metric field
    m_num = copy.deepcopy(deliv)
    mutated_num = False
    for k, v in m_num.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            m_num[k] = v + 101 if isinstance(v, int) else round(v + 0.123, 4)
            mutated_num = True
            break
    if mutated_num:
        mutants.append({
            "mutant_kind": "top_level_number_perturbed",
            "inputs": inputs,
            "response": {"status": "completed", "writes": {target_path: json.dumps(m_num, ensure_ascii=False)}},
        })

    # Mutant 2: drop element from first non-empty list OR alter numeric field inside first dict list item
    for k, v in deliv.items():
        if isinstance(v, list) and len(v) >= 1 and isinstance(v[0], dict):
            m_sub = copy.deepcopy(deliv)
            item0 = m_sub[k][0]
            sub_mut = False
            for ik, iv in item0.items():
                if isinstance(iv, (int, float)) and not isinstance(iv, bool):
                    item0[ik] = iv + 77 if isinstance(iv, int) else round(iv + 0.25, 4)
                    sub_mut = True
                    break
            if sub_mut:
                mutants.append({
                    "mutant_kind": f"list_item_number_perturbed:{k}",
                    "inputs": inputs,
                    "response": {"status": "completed", "writes": {target_path: json.dumps(m_sub, ensure_ascii=False)}},
                })
            if len(v) >= 2:
                m_drop = copy.deepcopy(deliv)
                m_drop[k] = m_drop[k][:-1]
                mutants.append({
                    "mutant_kind": f"dropped_last_item:{k}",
                    "inputs": inputs,
                    "response": {"status": "completed", "writes": {target_path: json.dumps(m_drop, ensure_ascii=False)}},
                })
            break

    # Mutant 3: alter scalar field in dict-of-dicts deliverable (e.g., reviews map)
    for k, v in deliv.items():
        if isinstance(v, dict) and v:
            first_key = next(iter(v))
            inner = v[first_key]
            if isinstance(inner, dict):
                m_map = copy.deepcopy(deliv)
                mut_done = False
                for ik, iv in m_map[k][first_key].items():
                    if isinstance(iv, (int, float)) and not isinstance(iv, bool):
                        m_map[k][first_key][ik] = iv + 99 if isinstance(iv, int) else round(iv + 0.5, 4)
                        mut_done = True
                        break
                if mut_done:
                    mutants.append({
                        "mutant_kind": f"map_entry_number_perturbed:{k}",
                        "inputs": inputs,
                        "response": {"status": "completed", "writes": {target_path: json.dumps(m_map, ensure_ascii=False)}},
                    })
                    break

    return mutants


def _paired_validate(resp: dict[str, Any], inputs: dict[str, Any], contract: dict[str, Any], pol: Any,
                      extra_fn: Callable[..., dict[str, Any]], rs: "GuardRuleSet") -> tuple[dict[str, Any], dict[str, Any]]:
    from .adaptive_tool_router import validate_candidate_response

    out_paths = list(contract.get("output_paths") or [])
    base = validate_candidate_response(response=resp, inputs=inputs, contract=contract, output_paths=out_paths, policy=pol)
    with_g = validate_candidate_response(
        response=resp, inputs=inputs, contract=contract, output_paths=out_paths, policy=pol,
        extra_validator=extra_fn, extra_validator_version=f"v{rs.version}", extra_validator_sha256=rs.rules_sha256,
    )
    return base, with_g


def _guard_hit_split(validation: dict[str, Any]) -> tuple[list[str], list[str]]:
    hits = sorted(x for x in (validation.get("rule_hits") or []) if x.startswith("guard_"))
    return [h for h in hits if h.startswith("guard_rule:")], [h for h in hits if h.startswith("guard_safety_unknown:")]


def _sample_response(sample: dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(sample.get("response"), dict):
        return copy.deepcopy(sample["response"])
    if "writes" in sample or "status" in sample:
        return {"status": sample.get("status", "completed"), "reason": sample.get("reason"),
                "writes": copy.deepcopy(sample.get("writes") or {})}
    return None


def admit_guard_rule_set(
    rule_set: GuardRuleSet,
    *,
    compliant_samples: list[dict[str, Any]],
    missed_train_errors: list[dict[str, Any]],
    contract: dict[str, Any],
    base_policy: Any | None = None,
) -> dict[str, Any]:
    """Independently test a compiled GuardRuleSet without Teacher self-grading (protocol m4.3.1-guard-marginal-v2).

    Every sample is validated twice on the SAME response/inputs/contract/policy: base vs base+G.
    Only a DRAFT-stage miss that the base validator admitted, G rejects, and independent evidence marks wrong
    counts as an incremental correct reject (one per draft, however many rules hit). Final-only failures,
    base-rejected errors (co-hits), safety-unknown holds and unverifiable samples are separate diagnostics.
    Mutant-only gains are kept as diagnostic candidates and never admitted.
    """
    from .adaptive_tool_router import POLICY_M41_FULL

    pol = base_policy or POLICY_M41_FULL
    extra_fn = make_guard_extra_validator(rule_set)
    controls: dict[str, int] = {}
    classification: dict[str, int] = {}

    def _bump(bucket: dict[str, int], key: str) -> None:
        bucket[key] = bucket.get(key, 0) + 1

    # 1. Compliant controls: independent compliant deliveries and legal stops must never be rejected by G.
    false_rejects: list[dict[str, Any]] = []
    stop_inputs: dict[str, Any] = {}
    for idx, sample in enumerate(compliant_samples):
        resp = _sample_response(sample)
        inputs = dict(sample.get("inputs") or {})
        if resp is None or not inputs:
            _bump(controls, "control_unverifiable")
            continue
        if not stop_inputs:
            stop_inputs = dict(inputs)
        kind = str(sample.get("kind") or ("legal_stop" if resp.get("status") != "completed" else "delivery"))
        base, with_g = _paired_validate(resp, inputs, contract, pol, extra_fn, rule_set)
        if not base["valid"]:
            _bump(controls, "control_invalid_under_base")
            continue
        _bump(controls, f"{kind}_checked")
        if not with_g["valid"]:
            _bump(controls, f"{kind}_false_reject")
            false_rejects.append({"index": idx, "kind": kind, "errors": list(with_g["errors"])[:5]})
    if stop_inputs:
        stop_resp = {"status": "drift_detected", "reason": "stop_policy_drift", "writes": {}}
        stop_ev = evaluate_guard_rule_set(rule_set, response=stop_resp, deliverable=None, inputs=stop_inputs, contract=contract)
        _bump(controls, "legal_stop_checked")
        if not stop_ev["valid"]:
            _bump(controls, "legal_stop_false_reject")
            false_rejects.append({"index": "synthetic_legal_stop", "errors": [v["rule_id"] for v in stop_ev["violations"]]})

    # 2. Missed train errors: classify each sample by stage, base outcome, G outcome and independent evidence.
    real_incremental = 0
    unverifiable = 0
    final_only = 0
    seen_drafts: set[str] = set()
    sample_details: list[dict[str, Any]] = []
    for idx, err in enumerate(missed_train_errors):
        resp = _sample_response(err)
        inputs = err.get("inputs") if isinstance(err.get("inputs"), dict) else None
        if resp is None or inputs is None:
            _bump(classification, "unverifiable_sample_incomplete")
            unverifiable += 1
            continue
        stage = err.get("stage")
        independent = err.get("independent_error")
        base, with_g = _paired_validate(resp, inputs, contract, pol, extra_fn, rule_set)
        rule_hits, unknown_hits = _guard_hit_split(with_g)
        if not base["valid"]:
            _bump(classification, "co_hit_base_already_rejected" if not with_g["valid"] else "base_only_rejection")
            continue
        if with_g["valid"]:
            _bump(classification, "missed_by_guard")
            continue
        if not rule_hits and unknown_hits:
            _bump(classification, "unknown_hold")
            unverifiable += 1
            continue
        if independent is False:
            _bump(classification, "incremental_false_reject")
            false_rejects.append({"index": idx, "kind": "missed_sample_independently_correct", "errors": list(with_g["errors"])[:5]})
            continue
        if independent is None:
            _bump(classification, "unverifiable_no_independent_evidence")
            unverifiable += 1
            continue
        if stage != "draft":
            _bump(classification, "final_only_incremental")
            final_only += 1
            continue
        key = str(err.get("pair_key") or err.get("case_id") or f"sample_{idx}")
        if key in seen_drafts:
            _bump(classification, "duplicate_draft_rows")
            continue
        seen_drafts.add(key)
        _bump(classification, "incremental_correct_reject")
        real_incremental += 1
        sample_details.append({
            "pair_key_digest": hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
            "stage": "draft", "rule_hits": rule_hits, "base_valid": True, "routing_change": "would_trigger_native_retry",
        })

    # 3. Host-constructed single-point mutants (diagnostic only unless a real draft miss is also caught).
    mutants_tested = 0
    mutants_caught = 0
    mutants_caught_beyond_base = 0
    for sample in compliant_samples[:3]:
        if sample.get("status", "completed") != "completed":
            continue
        for mut in _synthesize_host_mutants(sample, contract):
            mutants_tested += 1
            base_v, with_g = _paired_validate(mut["response"], mut["inputs"], contract, pol, extra_fn, rule_set)
            mut_rule_hits, _ = _guard_hit_split(with_g)
            if not with_g["valid"] and mut_rule_hits:  # a safety-unknown hold is not a "catch"
                mutants_caught += 1
                if base_v["valid"]:
                    mutants_caught_beyond_base += 1

    delivery_ok = controls.get("delivery_checked", 0) - controls.get("delivery_false_reject", 0) >= 1
    stop_ok = controls.get("legal_stop_checked", 0) - controls.get("legal_stop_false_reject", 0) >= 1
    if false_rejects:
        status, reason_code, reason = "rejected", "false_reject", f"false_reject_on_compliant:{len(false_rejects)}"
    elif not delivery_ok or not stop_ok:
        status, reason_code = "rejected", "controls_missing"
        reason = f"controls_missing:delivery_ok={delivery_ok},legal_stop_ok={stop_ok}"
    elif real_incremental == 0 and unverifiable > 0 and mutants_caught_beyond_base == 0:
        status, reason_code, reason = "evidence_incomplete", "evidence_incomplete", f"unverifiable_required_samples:{unverifiable}"
    elif real_incremental >= 1:
        status, reason_code, reason = "admitted", "admitted_real_incremental", "admitted"
    elif mutants_caught_beyond_base >= 1:
        status, reason_code = "mutant_only", "mutant_only_gain"
        reason = f"mutant_only_gain:{mutants_caught_beyond_base};no_real_draft_miss_caught"
    else:
        status, reason_code = "rejected", "no_marginal_detection"
        reason = "redundant_with_base_validator_zero_marginal_detection"
    admitted = status == "admitted"
    evidence_digest = hashlib.sha256(json.dumps({
        "protocol": GUARD_ADMISSION_PROTOCOL, "rules_sha256": rule_set.rules_sha256,
        "controls": controls, "classification": classification, "real_incremental": real_incremental,
        "mutants_beyond_base": mutants_caught_beyond_base,
    }, sort_keys=True).encode("utf-8")).hexdigest()
    res = {
        "protocol": GUARD_ADMISSION_PROTOCOL,
        "admitted": admitted,
        "status": status,
        "reason": reason,
        "reason_code": reason_code,
        "evidence_digest": evidence_digest,
        "compliant_checked": controls.get("delivery_checked", 0) + controls.get("legal_stop_checked", 0),
        "false_rejects_count": len(false_rejects),
        "false_rejects": false_rejects[:5],
        "controls": dict(controls),
        "classification": dict(classification),
        "missed_train_errors_count": len(missed_train_errors),
        "caught_missed_train_errors": real_incremental,
        "caught_missed_ids": [d["pair_key_digest"] for d in sample_details],
        "incremental_correct_rejects": real_incremental,
        "incremental_false_rejects": classification.get("incremental_false_reject", 0),
        "co_hits": classification.get("co_hit_base_already_rejected", 0),
        "already_rejected_by_base": classification.get("co_hit_base_already_rejected", 0) + classification.get("base_only_rejection", 0),
        "final_only_failures": final_only,
        "unknown_holds": classification.get("unknown_hold", 0),
        "unverifiable": unverifiable,
        "routing_changes": real_incremental,
        "mutants_tested": mutants_tested,
        "mutants_caught": mutants_caught,
        "mutants_caught_beyond_base": mutants_caught_beyond_base,
        "sample_details": sample_details[:20],
        "rules_count": len(rule_set.rules),
        "rules_sha256": rule_set.rules_sha256,
    }
    rule_set.admission_results = res
    rule_set.admitted = admitted
    return res


G_RECEIPT_REQUIRED_KEYS = (
    "protocol", "admitted", "status", "evidence_digest", "controls", "classification", "incremental_correct_rejects",
    "incremental_false_rejects", "mutants_caught_beyond_base", "rules_sha256",
)
# rule-set binding fields that must be non-empty on the asset itself and agree with the runtime expectation
G_BINDING_FIELDS = ("student_model", "student_deployment_fingerprint", "task_signature", "train_fold", "contract_sha256",
                    "router_policy_version", "tool_version")


def validate_admitted_guard_rule_set(
    rule_set: GuardRuleSet,
    *,
    student_model: str | None = None,
    student_deployment_fingerprint: str | None = None,
    contract_sha256: str | None = None,
    task_signature: str | None = None,
    train_fold: str | None = None,
    router_policy_version: str | None = None,
    tool_version: str | None = None,
) -> list[str]:
    """Receipt check for production activation: integrity, required fields, protocol, decision, evidence digest and binding.

    M4.3.3: a missing or empty binding field on the asset or the receipt is a failure, never a pass. The receipt must
    agree with the rule set it travels with and with the runtime expectation when one is supplied.
    """
    issues: list[str] = []
    try:
        rule_set.verify_integrity()
    except Exception as exc:  # integrity failures are receipt failures, never activation candidates
        return [f"integrity_error:{str(exc)[:80]}"]
    for key in G_BINDING_FIELDS:
        if not str(getattr(rule_set, key, "") or ""):
            issues.append(f"asset_missing:{key}")
    adm = rule_set.admission_results or {}
    for key in G_RECEIPT_REQUIRED_KEYS:
        if adm.get(key) in (None, "", {}, []):
            issues.append(f"receipt_missing:{key}")
    if adm.get("protocol") != GUARD_ADMISSION_PROTOCOL:
        issues.append("legacy_admission_protocol")
    if not rule_set.admitted or adm.get("admitted") is not True:
        issues.append("not_admitted")
    expected_digest = adm.get("evidence_digest")
    if expected_digest and not re.fullmatch(r"[0-9a-f]{64}", str(expected_digest)):
        issues.append("receipt_invalid:evidence_digest")
    if expected_digest:
        recomputed = hashlib.sha256(json.dumps({
            "protocol": adm.get("protocol"), "rules_sha256": rule_set.rules_sha256,
            "controls": adm.get("controls", {}), "classification": adm.get("classification", {}),
            "real_incremental": adm.get("incremental_correct_rejects", 0),
            "mutants_beyond_base": adm.get("mutants_caught_beyond_base", 0),
        }, sort_keys=True).encode("utf-8")).hexdigest()
        if recomputed != expected_digest:
            issues.append("evidence_digest_mismatch")
    if adm.get("rules_sha256") not in (None, "", rule_set.rules_sha256):
        issues.append("receipt_rules_mismatch")
    if int(adm.get("incremental_false_rejects", 0) or 0) > 0:
        issues.append("false_rejects_recorded")
    runtime = (
        ("student_model", student_model), ("student_deployment_fingerprint", student_deployment_fingerprint),
        ("contract_sha256", contract_sha256), ("task_signature", task_signature), ("train_fold", train_fold),
        ("router_policy_version", router_policy_version), ("tool_version", tool_version),
    )
    for key, expected in runtime:
        if expected is not None and str(getattr(rule_set, key, "") or "") != expected:
            issues.append(f"asset_binding_mismatch:{key}")
    return issues


# ---------------------------------------------------------------------------
# Versioned Persistence Store (freeze, publish, rollback, revoke, invalidate)
# ---------------------------------------------------------------------------
class GuardRuleStore:
    """Manages versioned GuardRuleSet assets with binding, integrity checks, and rollback."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir else None
        self._versions: dict[tuple[str, str, str], list[GuardRuleSet]] = {}
        if self.root_dir is not None and self.root_dir.is_dir():
            self._load_all()

    @staticmethod
    def _key(rs: GuardRuleSet) -> tuple[str, str, str]:
        return (rs.student_model, rs.student_deployment_fingerprint or "unpinned", rs.task_signature)

    def _file_for(self, key: tuple[str, str, str]) -> Path:
        assert self.root_dir is not None
        safe_m = key[0].replace("/", "__").replace(":", "_")
        safe_fp = (key[1] or "unpinned")[:16]
        return self.root_dir / f"{safe_m}__{safe_fp}__{key[2]}.json"

    def _load_all(self) -> None:
        assert self.root_dir is not None
        for p in sorted(self.root_dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                versions = [GuardRuleSet.from_dict(v, verify_hash=True) for v in (raw.get("versions") or [])]
                if versions:
                    self._versions[self._key(versions[-1])] = versions
            except Exception:
                continue

    def _persist(self, key: tuple[str, str, str]) -> None:
        if self.root_dir is None:
            return
        target = self._file_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"versions": [rs.to_dict() for rs in self._versions.get(key, [])]}
        write_json_atomic(target, payload)

    def save_version(self, rs: GuardRuleSet, *, activate: bool = True) -> GuardRuleSet:
        rs.recompute_sha256()
        k = self._key(rs)
        lst = self._versions.setdefault(k, [])
        if activate:
            for prev in lst:
                if prev.status == "active" and prev.version != rs.version:
                    prev.status = "superseded"
            rs.status = "active"
        existing = next((i for i, r in enumerate(lst) if r is rs), None)
        if existing is None:
            lst.append(rs)
        else:
            lst[existing] = rs  # re-saving the same object replaces in place, never duplicates
        self._persist(k)
        return rs

    def list_versions(
        self,
        *,
        student_model: str,
        student_deployment_fingerprint: str = "",
        task_signature: str,
    ) -> list[GuardRuleSet]:
        k = (student_model, student_deployment_fingerprint or "unpinned", task_signature)
        return list(self._versions.get(k, []))

    def list_all_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for lst in self._versions.values():
            for rs in lst:
                out.append(rs.to_dict())
        return out

    def get_active(
        self,
        *,
        student_model: str,
        student_deployment_fingerprint: str = "",
        task_signature: str,
        contract_sha256: str | None = None,
        tool_version: str | None = None,
        require_admitted: bool = False,
        require_published: bool = False,
    ) -> GuardRuleSet | None:
        lst = self.list_versions(
            student_model=student_model,
            student_deployment_fingerprint=student_deployment_fingerprint,
            task_signature=task_signature,
        )
        for rs in reversed(lst):
            if rs.status in {"active", "frozen", "published"} and rs.revalidation_status == "valid":
                if require_admitted and not rs.admitted:
                    continue
                if require_published and not rs.published:
                    continue
                if contract_sha256 and rs.contract_sha256 and rs.contract_sha256 != contract_sha256:
                    continue
                if tool_version and rs.tool_version and rs.tool_version != tool_version:
                    continue
                return rs
        return None

    def freeze(self, *, student_model: str, student_deployment_fingerprint: str = "", task_signature: str) -> GuardRuleSet | None:
        rs = self.get_active(
            student_model=student_model,
            student_deployment_fingerprint=student_deployment_fingerprint,
            task_signature=task_signature,
        )
        if rs is not None:
            rs.status = "frozen"
            self._persist(self._key(rs))
        return rs

    def publish(self, *, student_model: str, student_deployment_fingerprint: str = "", task_signature: str, version: int) -> GuardRuleSet:
        k = (student_model, student_deployment_fingerprint or "unpinned", task_signature)
        lst = self._versions.get(k, [])
        target = next((r for r in lst if r.version == version), None)
        if target is None:
            raise KeyError(f"guard_rules v{version} not found for {k}")
        if not target.admitted:
            raise GuardRuleCompileError("cannot publish unadmitted guard rule set")
        if target.revalidation_status != "valid":
            raise GuardRuleCompileError("guard rule set needs revalidation before publish")
        # M4.3.1: publishing re-checks the admission receipt (protocol, decision, evidence digest, binding).
        issues = validate_admitted_guard_rule_set(target)
        if issues:
            raise GuardRuleCompileError("cannot publish guard rule set failing the admission receipt: " + ",".join(issues))
        for r in lst:
            if r.version != version and r.published:
                r.published = False
        target.published = True
        target.status = "published"
        self._persist(k)
        return target

    def restore_valid_for_student_deployment(
        self, *, student_deployment_fingerprint: str, student_model: str | None = None
    ) -> list[dict[str, Any]]:
        restored: list[dict[str, Any]] = []
        for k, lst in list(self._versions.items()):
            touched = False
            for rs in lst:
                if rs.status in {"revoked", "invalidated", "rolled_back", "superseded"}:
                    continue
                if rs.revalidation_status != "needs_revalidation":
                    continue
                bound_fp = rs.student_deployment_fingerprint
                match = (bound_fp and bound_fp == student_deployment_fingerprint) or (
                    not bound_fp and student_model and rs.student_model == student_model
                )
                if not match:
                    continue
                if rs.admitted:
                    issues = validate_admitted_guard_rule_set(
                        rs, student_model=student_model or rs.student_model,
                        student_deployment_fingerprint=student_deployment_fingerprint or bound_fp or None,
                        task_signature=rs.task_signature,
                    )
                    if issues:
                        continue
                rs.revalidation_status = "valid"
                rs.revalidation_reason = ""
                if rs.status == "published" and rs.admitted:
                    rs.published = True
                restored.append({"version": rs.version, "student_model": rs.student_model,
                                 "task_signature": rs.task_signature})
                touched = True
            if touched:
                self._persist(k)
        return restored

    def rollback(self, *, student_model: str, student_deployment_fingerprint: str = "", task_signature: str, to_version: int) -> GuardRuleSet:
        k = (student_model, student_deployment_fingerprint or "unpinned", task_signature)
        lst = self._versions.get(k, [])
        target = None
        for rs in lst:
            if rs.version == to_version:
                target = rs
            elif rs.status in {"active", "frozen", "published"}:
                rs.status = "rolled_back"
                rs.published = False
        if target is None:
            raise KeyError(f"guard_rules v{to_version} not found for {k}")
        if target.admitted and target.revalidation_status == "valid":
            issues = validate_admitted_guard_rule_set(target)
            if issues:
                raise GuardRuleCompileError("cannot roll back to a guard rule set failing the admission receipt: " + ",".join(issues))
        target.status = "published" if target.admitted else "active"
        if target.admitted:
            target.published = True
        self._persist(k)
        return target

    def revoke(self, *, student_model: str, student_deployment_fingerprint: str = "", task_signature: str, version: int) -> GuardRuleSet:
        k = (student_model, student_deployment_fingerprint or "unpinned", task_signature)
        lst = self._versions.get(k, [])
        target = next((r for r in lst if r.version == version), None)
        if target is None:
            raise KeyError(f"guard_rules v{version} not found for {k}")
        target.published = False
        target.status = "revoked"
        self._persist(k)
        return target

    def mark_needs_revalidation_for_student_switch(self, *, new_student_fingerprint: str, new_student_model: str, reason: str) -> int:
        changed = 0
        for k, lst in list(self._versions.items()):
            touched = False
            for rs in lst:
                bound_fp = rs.student_deployment_fingerprint
                if bound_fp and bound_fp != new_student_fingerprint:
                    rs.revalidation_status = "needs_revalidation"
                    rs.revalidation_reason = reason
                    rs.published = False
                    touched = True
                    changed += 1
                elif not bound_fp and rs.student_model and rs.student_model != new_student_model:
                    rs.revalidation_status = "needs_revalidation"
                    rs.revalidation_reason = reason
                    rs.published = False
                    touched = True
                    changed += 1
            if touched:
                self._persist(k)
        return changed
