"""M3.3 Structured teaching package assets with anti-leakage checks, binding, and version rollback."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


from .persistence import write_json_atomic

MAX_SHORT_TEACHING_CHARS = 1200

# M4.3.1: shared short-teaching structure contract (initial generation and compaction use the same schema).
SHORT_TEACHING_SCHEMA_VERSION = "goaltree.short_teaching.v2"
SHORT_TEACHING_ADMISSION_PROTOCOL = "m4.3.1-paired-train-v2"
SHORT_TEACHING_TITLE = "[Teacher Guidance]"
SHORT_TEACHING_STRING_LIST_FIELDS = ("decision_rules", "stop_conditions", "common_mistakes", "self_check")
SHORT_TEACHING_EXAMPLE_FIELDS = {
    "positive_examples": ("pattern", "expected_snippet"),
    "negative_examples": ("wrong", "correction"),
}
SHORT_TEACHING_FIELDS = (*SHORT_TEACHING_STRING_LIST_FIELDS, *SHORT_TEACHING_EXAMPLE_FIELDS)
# Explicit whole-entry selection policy: per-field caps, then budget keeps by priority. Never a character cut.
SHORT_TEACHING_FIELD_CAPS = {
    "decision_rules": 6, "stop_conditions": 3, "common_mistakes": 4,
    "self_check": 4, "positive_examples": 1, "negative_examples": 1,
}
SHORT_TEACHING_KEEP_PRIORITY = (
    "decision_rules", "stop_conditions", "common_mistakes", "self_check", "negative_examples", "positive_examples",
)
SHORT_TEACHING_DISPLAY_ORDER = (
    "decision_rules", "stop_conditions", "common_mistakes", "positive_examples", "negative_examples", "self_check",
)
SHORT_TEACHING_LABELS = {
    "decision_rules": "Rules", "stop_conditions": "Stops", "common_mistakes": "Pitfalls",
    "positive_examples": "OK", "negative_examples": "Avoid", "self_check": "Check",
}
_PLACEHOLDER_RE = re.compile(
    r"^(?:n/?a|none|null|nil|todo|tbd|\.+|…+|\.{3}|-+|\*+|\(\s*\)|\{\s*\}|\[\s*\]|<[^>]*>"
    r"|as above|see above|same as above|placeholder|insert .*|fill in .*|待补充|无|略)$",
    re.IGNORECASE,
)

SHORT_TEACHING_JSON_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": SHORT_TEACHING_SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "decision_rules": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "stop_conditions": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "common_mistakes": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "self_check": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "positive_examples": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False, "required": ["pattern", "expected_snippet"],
                "properties": {"pattern": {"type": "string", "minLength": 1}, "expected_snippet": {}},
            },
        },
        "negative_examples": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False, "required": ["wrong", "correction"],
                "properties": {"wrong": {"type": "string", "minLength": 1}, "correction": {"type": "string", "minLength": 1}},
            },
        },
    },
    "allOf": [{"anyOf": [{"properties": {"decision_rules": {"minItems": 1}}}, {"properties": {"stop_conditions": {"minItems": 1}}}]}],
}


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TeachingLeakageError(ValueError):
    """Raised when a teaching artifact leaks evaluation case IDs or answer lookup tables."""


class TeachingStructureError(ValueError):
    """Raised when a short-teaching payload violates the shared structure contract (code is machine-readable)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}:{detail}" if detail else code)


def _is_placeholder_text(value: Any) -> bool:
    if not isinstance(value, str):
        return True
    stripped = value.strip()
    if not stripped:
        return True
    return bool(_PLACEHOLDER_RE.match(stripped))


def validate_short_teaching_fields(fields: Any) -> dict[str, Any]:
    """Validate a short-teaching payload against the shared contract and return a normalized deep copy.

    Rejects: non-object, unknown keys, wrong types, strings passed as lists, blank/placeholder items,
    example objects with missing/extra keys, and payloads without at least one concrete decision or stop rule.
    """
    if not isinstance(fields, dict):
        raise TeachingStructureError("not_object", type(fields).__name__)
    unknown = sorted(set(fields) - set(SHORT_TEACHING_FIELDS))
    if unknown:
        raise TeachingStructureError("unknown_keys", ",".join(unknown))
    normalized: dict[str, Any] = {}
    for name in SHORT_TEACHING_STRING_LIST_FIELDS:
        raw = fields.get(name)
        if raw is None:
            raw = []
        if isinstance(raw, str):
            raise TeachingStructureError("string_as_list", name)
        if not isinstance(raw, (list, tuple)):
            raise TeachingStructureError("wrong_type", f"{name}:{type(raw).__name__}")
        items: list[str] = []
        for item in raw:
            if _is_placeholder_text(item):
                raise TeachingStructureError("blank_or_placeholder_item", name)
            items.append(str(item).strip())
        normalized[name] = items
    for name, required in SHORT_TEACHING_EXAMPLE_FIELDS.items():
        raw = fields.get(name)
        if raw is None:
            raw = []
        if isinstance(raw, str):
            raise TeachingStructureError("string_as_list", name)
        if not isinstance(raw, (list, tuple)):
            raise TeachingStructureError("wrong_type", f"{name}:{type(raw).__name__}")
        examples: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                raise TeachingStructureError("example_not_object", name)
            extra = sorted(set(item) - set(required))
            if extra:
                raise TeachingStructureError("unknown_keys", f"{name}.{','.join(extra)}")
            missing = [k for k in required if k not in item]
            if missing:
                raise TeachingStructureError("example_missing_key", f"{name}.{','.join(missing)}")
            example: dict[str, Any] = {}
            for key in required:
                value = item[key]
                if key == "expected_snippet":
                    if value is None or (isinstance(value, str) and not value.strip()):
                        raise TeachingStructureError("blank_or_placeholder_item", f"{name}.{key}")
                    try:
                        json.dumps(value, ensure_ascii=False)
                    except (TypeError, ValueError) as exc:
                        raise TeachingStructureError("example_not_serializable", f"{name}.{key}:{exc}") from exc
                    example[key] = copy.deepcopy(value)
                else:
                    if _is_placeholder_text(value):
                        raise TeachingStructureError("blank_or_placeholder_item", f"{name}.{key}")
                    example[key] = str(value).strip()
            examples.append(example)
        normalized[name] = examples
    if not normalized["decision_rules"] and not normalized["stop_conditions"]:
        raise TeachingStructureError("no_actionable_rule", "need >=1 decision rule or stop condition")
    return normalized


def _render_entry(field: str, entries: list[Any]) -> str:
    if field == "positive_examples":
        return "\n".join(f"OK: {e['pattern']} => {json.dumps(e['expected_snippet'], ensure_ascii=False)}" for e in entries)
    if field == "negative_examples":
        return "\n".join(f"Avoid: {e['wrong']} -> {e['correction']}" for e in entries)
    sep = "; " if field == "self_check" else " | "
    return f"{SHORT_TEACHING_LABELS[field]}: " + sep.join(str(e) for e in entries)


def _render_from_kept(kept: dict[str, list[Any]]) -> str:
    lines = [SHORT_TEACHING_TITLE]
    for field in SHORT_TEACHING_DISPLAY_ORDER:
        if kept.get(field):
            lines.append(_render_entry(field, kept[field]))
    return "\n".join(lines).strip()


def _selection_info(fields: dict[str, Any], kept: dict[str, list[Any]], dropped: dict[str, dict[str, Any]],
                    cap_drops: dict[str, int], budget_drops: dict[str, int], max_chars: int) -> dict[str, Any]:
    full = {name: list(fields.get(name) or []) for name in SHORT_TEACHING_FIELDS}
    return {
        "chars": len(_render_from_kept(kept)), "sha256": _sha256_text(_render_from_kept(kept)), "dropped": dropped,
        "dropped_total": sum(v["count"] for v in dropped.values()), "max_chars": int(max_chars),
        # M4.3.4: the full render length (every entry) is distinct from the post-selection length (`chars`).
        "full_chars": len(_render_from_kept(full)),
        "cap_dropped_total": sum(cap_drops.values()), "budget_dropped_total": sum(budget_drops.values()),
    }


def select_short_teaching_entries(fields: dict[str, Any], *, max_chars: int = MAX_SHORT_TEACHING_CHARS) -> tuple[dict[str, list[Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """Shared whole-entry selection (M4.3.4): per-field caps first, then a keep-by-priority budget pass.

    Returns (kept_fields, dropped, info). Every dropped entry is recorded per field with its reason
    (`field_cap` = field count cap, `budget` = character budget; both keys appear when a field lost entries to
    both). The trial render of a candidate entry contains only entries already confirmed plus the candidate, so
    fields that are budgeted later never count against it. Never cuts text or entries.
    """
    dropped: dict[str, dict[str, Any]] = {}
    cap_drops: dict[str, int] = {}
    budget_drops: dict[str, int] = {}
    kept: dict[str, list[Any]] = {}
    for name in SHORT_TEACHING_FIELDS:
        entries = list(fields.get(name) or [])
        cap = SHORT_TEACHING_FIELD_CAPS[name]
        if len(entries) > cap:
            cap_drops[name] = len(entries) - cap
            entries = entries[:cap]
        kept[name] = entries
    budget_blocked: set[str] = set()
    confirmed: dict[str, list[Any]] = {}
    for name in SHORT_TEACHING_KEEP_PRIORITY:
        entries = kept[name]
        if budget_blocked:
            # Keep-by-priority: once a higher-priority field cannot fit, nothing lower-priority is kept either.
            if entries:
                budget_drops[name] = budget_drops.get(name, 0) + len(entries)
            kept[name] = []
            continue
        keep_list: list[Any] = []
        for entry in entries:
            # The trial render contains only entries already confirmed plus the candidate; fields that are
            # budgeted later must not count against this one (otherwise any overlength package drops everything).
            trial = dict(confirmed)
            trial[name] = [*keep_list, entry]
            if len(_render_from_kept(trial)) <= max_chars:
                keep_list.append(entry)
            else:
                budget_blocked.add(name)
                break
        remaining = len(entries) - len(keep_list)
        if remaining:
            budget_drops[name] = budget_drops.get(name, 0) + remaining
        kept[name] = keep_list
        confirmed[name] = keep_list
    for name in SHORT_TEACHING_FIELDS:
        c, b = cap_drops.get(name, 0), budget_drops.get(name, 0)
        if c or b:
            entry: dict[str, Any] = {"count": c + b, "reason": "budget" if b else "field_cap"}
            if c and b:
                entry.update(field_cap=c, budget=b)
            dropped[name] = entry
    return kept, dropped, _selection_info(fields, kept, dropped, cap_drops, budget_drops, max_chars)


def render_short_teaching_fields(fields: dict[str, Any], *, max_chars: int = MAX_SHORT_TEACHING_CHARS) -> tuple[str, dict[str, Any]]:
    """Deterministically render validated fields through the shared whole-entry selection (see select_short_teaching_entries)."""
    kept, dropped, info = select_short_teaching_entries(fields, max_chars=max_chars)
    text = _render_from_kept(kept)
    return text, {**info, "chars": len(text), "sha256": _sha256_text(text), "dropped": dropped}


SHORT_TEACHING_CORE_FIELDS = ("decision_rules", "stop_conditions", "common_mistakes", "self_check")
SHORT_TEACHING_EXAMPLE_ONLY_FIELDS = ("positive_examples", "negative_examples")
# Candidate construction policies. The strict policy is the M4.3.1 behaviour (a package that still needs drops after
# the single compaction attempt is rejected before scoring). m4.3.4-kept-entries-v1 is opt-in per experiment.
T_CANDIDATE_POLICY_STRICT = "m4.3.1-strict-render-v1"
T_CANDIDATE_POLICY_KEPT = "m4.3.4-kept-entries-v1"
T_CANDIDATE_POLICIES = (T_CANDIDATE_POLICY_STRICT, T_CANDIDATE_POLICY_KEPT)


def _fields_digest(fields: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def kept_entries_candidate(fields: dict[str, Any], *, max_chars: int = MAX_SHORT_TEACHING_CHARS) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """M4.3.4 kept-entries candidate: build a structured candidate from the entries whole-entry selection keeps.

    Allowed ONLY when every dropped entry is a positive/negative example and the four core fields are fully kept.
    The kept fields are re-validated against the shared schema and must re-render with zero drops. Returns
    (kept_fields or None, audit). The audit records the original/kept field digests, every drop with its reason and
    the final text hash; the caller records it with the candidate. Never cuts text, never fills in answers.
    """
    normalized = validate_short_teaching_fields(fields)
    kept, dropped, info = select_short_teaching_entries(normalized, max_chars=max_chars)
    core_dropped = {k: v["count"] for k, v in dropped.items() if k in SHORT_TEACHING_CORE_FIELDS}
    audit: dict[str, Any] = {
        "policy": T_CANDIDATE_POLICY_KEPT, "candidate_built": False, "status": "", "reason": "",
        "original_fields_digest": _fields_digest(normalized), "kept_fields_digest": None,
        "full_chars": info["full_chars"], "kept_chars": info["chars"], "max_chars": int(max_chars),
        "dropped": {k: dict(v) for k, v in dropped.items()}, "core_dropped": core_dropped,
        "cap_dropped_total": info["cap_dropped_total"], "budget_dropped_total": info["budget_dropped_total"],
        "text_sha256": None,
    }
    if not dropped:
        audit.update(status="not_needed", kept_fields_digest=audit["original_fields_digest"], text_sha256=info["sha256"])
        return normalized, audit
    if core_dropped:
        audit.update(status="rejected_core_entries_dropped",
                     reason=f"{sum(core_dropped.values())} core entries dropped after selection ({', '.join(f'{k}:{v}' for k, v in core_dropped.items())}); "
                            f"kept render {info['chars']} chars within {max_chars}, full render {info['full_chars']}")
        return None, audit
    revalidated = validate_short_teaching_fields(kept)
    text, re_info = render_short_teaching_fields(revalidated, max_chars=max_chars)
    if re_info["dropped_total"] != 0 or text != _render_from_kept(kept):
        audit.update(status="rejected_incomplete_candidate", reason=f"kept fields re-render with {re_info['dropped_total']} dropped entries or a different text")
        return None, audit
    if text.removeprefix(SHORT_TEACHING_TITLE).strip() == "":
        audit.update(status="rejected_incomplete_candidate", reason="kept fields render to the bare title")
        return None, audit
    audit.update(candidate_built=True, status="kept_entries_candidate", kept_fields_digest=_fields_digest(revalidated), text_sha256=re_info["sha256"])
    return revalidated, audit


def render_short_teaching_package(
    pkg: TeachingPackage,
    *,
    max_chars: int = MAX_SHORT_TEACHING_CHARS,
) -> tuple[str, str]:
    """Render draft-only Teacher guidance STRICTLY from the structured fields and verify the cached text.

    Never trusts pkg.rendered_text: the text is re-derived, must fit the budget with zero dropped entries,
    and must match the cached text/hash when present. Raises TeachingStructureError otherwise.
    """
    raw_fields = {name: getattr(pkg, name) for name in SHORT_TEACHING_FIELDS}
    normalized = validate_short_teaching_fields(raw_fields)
    text, info = render_short_teaching_fields(normalized, max_chars=max_chars)
    if info["dropped_total"] > 0:
        raise TeachingStructureError(
            "overlength", f"rendered {info['chars']} with {info['dropped_total']} dropped entries under budget {max_chars}"
        )
    if text.removeprefix(SHORT_TEACHING_TITLE).strip() == "":
        raise TeachingStructureError("no_actionable_rule", "rendered title only")
    if pkg.rendered_text and pkg.rendered_text != text:
        raise TeachingStructureError("cache_mismatch", f"cached {len(pkg.rendered_text)} chars != rendered {len(text)} chars")
    sha = info["sha256"]
    if pkg.rendered_sha256 and pkg.rendered_sha256 != sha:
        raise TeachingStructureError("cache_hash_mismatch", "cached rendered_sha256 differs from re-rendered text")
    return text, sha


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# M4.3.3: fields every new-protocol receipt must carry (non-empty, right shape); absence is never a pass.
T_RECEIPT_REQUIRED_KEYS = (
    "protocol", "schema_version", "decision", "round", "train_fold", "expected_case_count", "student_deployment_fingerprint",
    "task_signature", "contract_sha256", "policy_version", "input_digest", "evidence_digest", "baseline", "candidate",
    "draft", "final", "render_chars", "render_sha256",
)
T_RECEIPT_DIGEST_KEYS = ("input_digest", "evidence_digest", "render_sha256")
# receipt keys that must equal the package's own binding fields (three-way check: package <-> receipt <-> runtime)
T_RECEIPT_PACKAGE_KEYS = ("student_deployment_fingerprint", "task_signature", "train_fold", "contract_sha256", "policy_version", "schema_version")


def _receipt_missing(receipt: dict[str, Any], key: str) -> bool:
    value = receipt.get(key)
    if value is None or value == "" or value == {} or value == []:
        return True
    return False


def short_teaching_receipt_issues(
    pkg: TeachingPackage,
    *,
    student_deployment_fingerprint: str | None = None,
    contract_sha256: str | None = None,
    task_signature: str | None = None,
    train_fold: str | None = None,
    student_model: str | None = None,
    policy_version: str | None = None,
) -> list[str]:
    """Return admission-receipt problem codes (empty list == receipt valid for activation).

    M4.3.3: every required field must be present and well-formed, the receipt must agree with the package it
    travels with, and with the runtime expectation when one is supplied. A missing field never passes.
    """
    issues: list[str] = []
    if pkg.schema_version != SHORT_TEACHING_SCHEMA_VERSION:
        issues.append("legacy_schema_version")
    receipt = pkg.admission_receipt or {}
    if not receipt:
        return issues + ["missing_admission_receipt"]
    for key in T_RECEIPT_REQUIRED_KEYS:
        if _receipt_missing(receipt, key):
            issues.append(f"receipt_missing:{key}")
    for key in T_RECEIPT_DIGEST_KEYS:
        val = receipt.get(key)
        if val not in (None, "") and not (isinstance(val, str) and _SHA256_RE.match(val)):
            issues.append(f"receipt_invalid:{key}")
    if receipt.get("protocol") != SHORT_TEACHING_ADMISSION_PROTOCOL:
        issues.append("admission_protocol_mismatch")
    if receipt.get("decision") != "admitted" or not pkg.admitted:
        issues.append("not_admitted")
    if receipt.get("schema_version") != pkg.schema_version or receipt.get("render_sha256") != pkg.rendered_sha256:
        issues.append("receipt_render_mismatch")
    # package <-> receipt
    pkg_values = {
        "student_deployment_fingerprint": pkg.student_deployment_fingerprint,
        "task_signature": pkg.task_signature,
        "train_fold": pkg.train_fold,
        "contract_sha256": pkg.contract_sha256,
        "policy_version": pkg.policy_version,
        "schema_version": pkg.schema_version,
    }
    for key in T_RECEIPT_PACKAGE_KEYS:
        if not _receipt_missing(receipt, key) and receipt.get(key) != pkg_values[key]:
            issues.append(f"receipt_package_mismatch:{key}")
    # runtime <-> receipt (and runtime <-> package)
    runtime = (
        ("student_deployment_fingerprint", student_deployment_fingerprint),
        ("contract_sha256", contract_sha256),
        ("task_signature", task_signature),
        ("train_fold", train_fold),
        ("policy_version", policy_version),
    )
    for key, expected in runtime:
        if expected is not None and receipt.get(key) not in (None, "", expected):
            issues.append(f"receipt_binding_mismatch:{key}")
        if expected is not None and pkg_values[key] not in (None, "", expected):
            issues.append(f"package_binding_mismatch:{key}")
    if student_model is not None and pkg.student_model != student_model:
        issues.append(f"package_binding_mismatch:student_model")
    return issues


def load_admitted_short_teaching(
    pkg: TeachingPackage,
    *,
    max_chars: int = MAX_SHORT_TEACHING_CHARS,
    student_deployment_fingerprint: str | None = None,
    contract_sha256: str | None = None,
    task_signature: str | None = None,
    train_fold: str | None = None,
    student_model: str | None = None,
    policy_version: str | None = None,
    require_runtime_binding: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Production gate shared by Workbench, Benchmark loader and audits.

    Returns (text, sha256, reason). On success reason is None. Structure problems yield the
    TeachingStructureError code; receipt problems yield 'needs_revalidation:<code>'. Nothing is injected
    when a reason is returned. With require_runtime_binding=True the caller must supply the deployment
    fingerprint and task signature of the live task: a receipt is never trusted on its own.
    """
    try:
        text, sha = render_short_teaching_package(pkg, max_chars=max_chars)
    except TeachingStructureError as exc:
        return None, None, exc.code
    if require_runtime_binding and (not student_deployment_fingerprint or not task_signature):
        return None, None, "needs_revalidation:runtime_binding_missing"
    issues = short_teaching_receipt_issues(
        pkg,
        student_deployment_fingerprint=student_deployment_fingerprint,
        contract_sha256=contract_sha256,
        task_signature=task_signature,
        train_fold=train_fold,
        student_model=student_model,
        policy_version=policy_version,
    )
    if issues:
        return None, None, "needs_revalidation:" + ",".join(issues)
    return text, sha, None


@dataclass
class TeachingPackage:
    """Structured, compact error-targeted teaching object (Section 6.3)."""

    student_model: str
    student_model_version: str | None
    task_signature: str
    strategy_mode: str = "hybrid"  # teaching_only | hybrid
    observed_error_types: list[str] = field(default_factory=list)
    target_capabilities: list[str] = field(default_factory=list)
    decision_rules: list[str] = field(default_factory=list)
    positive_examples: list[dict[str, Any]] = field(default_factory=list)
    negative_examples: list[dict[str, Any]] = field(default_factory=list)
    common_mistakes: list[str] = field(default_factory=list)
    self_check: list[str] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    stop_conditions: list[str] = field(default_factory=list)
    version: int = 1
    source_receipts: list[str] = field(default_factory=list)
    validation_results: dict[str, Any] = field(default_factory=dict)
    contract_sha256: str = ""
    tool_version: str = "none"
    policy_version: str = "1"
    origin: str = "teacher_generated"
    teacher_model: str = ""
    student_deployment_fingerprint: str = ""
    router_policy_version: str = "m4.1-router-v1"
    train_fold: str = ""
    rendered_text: str = ""
    rendered_sha256: str = ""
    admitted: bool = False
    published: bool = False
    status: str = "draft"  # draft | active | frozen | published | rolled_back | revoked | invalidated
    revalidation_status: str = "valid"
    revalidation_reason: str = ""
    created_at_utc: str = ""
    package_sha256: str = ""
    schema_version: str = ""
    admission_receipt: dict[str, Any] = field(default_factory=dict)
    # M4.3.4: which candidate-construction policy produced this package; the default keeps legacy hashes verifiable.
    candidate_policy: str = T_CANDIDATE_POLICY_STRICT

    def __post_init__(self) -> None:
        if not self.created_at_utc:
            self.created_at_utc = datetime.now(timezone.utc).isoformat()
        if not self.package_sha256:
            self.recompute_sha256()

    def canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "student_model": self.student_model,
            "student_model_version": self.student_model_version,
            "student_deployment_fingerprint": self.student_deployment_fingerprint,
            "task_signature": self.task_signature,
            "strategy_mode": self.strategy_mode,
            "origin": self.origin,
            "teacher_model": self.teacher_model,
            "router_policy_version": self.router_policy_version,
            "train_fold": self.train_fold,
            "observed_error_types": list(self.observed_error_types),
            "target_capabilities": list(self.target_capabilities),
            "decision_rules": list(self.decision_rules),
            "positive_examples": copy.deepcopy(self.positive_examples),
            "negative_examples": copy.deepcopy(self.negative_examples),
            "common_mistakes": list(self.common_mistakes),
            "self_check": list(self.self_check),
            "required_tools": list(self.required_tools),
            "stop_conditions": list(self.stop_conditions),
            "version": int(self.version),
            "source_receipts": list(self.source_receipts),
            "contract_sha256": self.contract_sha256,
            "tool_version": self.tool_version,
            "policy_version": self.policy_version,
        }
        # Only new-protocol assets carry these keys, so legacy package hashes remain verifiable.
        if self.schema_version:
            payload["schema_version"] = self.schema_version
        if self.admission_receipt:
            payload["admission_receipt"] = copy.deepcopy(self.admission_receipt)
        if self.candidate_policy != T_CANDIDATE_POLICY_STRICT:
            payload["candidate_policy"] = self.candidate_policy
        return payload

    def recompute_sha256(self) -> str:
        self.package_sha256 = _sha256_json(self.canonical_payload())
        return self.package_sha256

    def verify_integrity(self) -> None:
        expected = _sha256_json(self.canonical_payload())
        if self.package_sha256 != expected:
            raise ValueError(f"teaching package integrity mismatch: stored={self.package_sha256} expected={expected}")
        if self.rendered_text:
            r_exp = hashlib.sha256(self.rendered_text.encode("utf-8")).hexdigest()
            if self.rendered_sha256 and self.rendered_sha256 != r_exp:
                raise ValueError("teaching package rendered_sha256 integrity mismatch")

    def assert_no_leakage(
        self,
        *,
        forbidden_case_ids: set[str] | None = None,
        forbidden_entities: set[str] | None = None,
    ) -> None:
        """Ensure package contains zero evaluation case IDs, entities, or answer lookup tables."""
        text = json.dumps(self.canonical_payload(), ensure_ascii=False)
        if self.rendered_text:
            text = text + "\n" + self.rendered_text
        for cid in sorted(forbidden_case_ids or ()):
            if cid and cid in text:
                raise TeachingLeakageError(f"teaching package leaked forbidden eval case_id: {cid}")
        for ent in sorted(forbidden_entities or ()):
            if ent and len(ent) >= 6 and ent in text:
                raise TeachingLeakageError(f"teaching package leaked forbidden eval entity: {ent}")

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.canonical_payload(),
            "rendered_text": self.rendered_text,
            "rendered_sha256": self.rendered_sha256,
            "validation_results": copy.deepcopy(self.validation_results),
            "admitted": bool(self.admitted),
            "published": bool(self.published),
            "status": self.status,
            "revalidation_status": self.revalidation_status,
            "revalidation_reason": self.revalidation_reason,
            "created_at_utc": self.created_at_utc,
            "package_sha256": self.recompute_sha256(),
            "schema_version": self.schema_version,
            "admission_receipt": copy.deepcopy(self.admission_receipt),
            "candidate_policy": self.candidate_policy,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, verify_hash: bool = False) -> "TeachingPackage":
        obj = cls(
            student_model=str(data["student_model"]),
            student_model_version=data.get("student_model_version"),
            task_signature=str(data["task_signature"]),
            strategy_mode=str(data.get("strategy_mode", "hybrid")),
            observed_error_types=list(data.get("observed_error_types") or []),
            target_capabilities=list(data.get("target_capabilities") or []),
            decision_rules=list(data.get("decision_rules") or []),
            positive_examples=list(data.get("positive_examples") or []),
            negative_examples=list(data.get("negative_examples") or []),
            common_mistakes=list(data.get("common_mistakes") or []),
            self_check=list(data.get("self_check") or []),
            required_tools=list(data.get("required_tools") or []),
            stop_conditions=list(data.get("stop_conditions") or []),
            version=int(data.get("version", 1)),
            source_receipts=list(data.get("source_receipts") or []),
            validation_results=dict(data.get("validation_results") or {}),
            contract_sha256=str(data.get("contract_sha256") or ""),
            tool_version=str(data.get("tool_version") or "none"),
            policy_version=str(data.get("policy_version") or "1"),
            origin=str(data.get("origin") or "teacher_generated"),
            teacher_model=str(data.get("teacher_model") or ""),
            student_deployment_fingerprint=str(data.get("student_deployment_fingerprint") or ""),
            router_policy_version=str(data.get("router_policy_version") or "m4.1-router-v1"),
            train_fold=str(data.get("train_fold") or ""),
            rendered_text=str(data.get("rendered_text") or ""),
            rendered_sha256=str(data.get("rendered_sha256") or ""),
            admitted=bool(data.get("admitted", False)),
            published=bool(data.get("published", False)),
            status=str(data.get("status", "draft")),
            revalidation_status=str(data.get("revalidation_status") or "valid"),
            revalidation_reason=str(data.get("revalidation_reason") or ""),
            created_at_utc=str(data.get("created_at_utc") or ""),
            package_sha256=str(data.get("package_sha256") or ""),
            schema_version=str(data.get("schema_version") or ""),
            admission_receipt=copy.deepcopy(dict(data.get("admission_receipt") or {})),
            candidate_policy=str(data.get("candidate_policy") or T_CANDIDATE_POLICY_STRICT),
        )
        if verify_hash and obj.package_sha256:
            obj.verify_integrity()
        return obj


def render_teaching_package(pkg: TeachingPackage, *, include_tools: bool = True, max_chars: int = 4500) -> str:
    """Render concise, actionable targeted guidance from a structured TeachingPackage."""
    sections: list[str] = [
        f"## Targeted Guidance (v{pkg.version}, targets={pkg.observed_error_types})"
    ]
    if pkg.decision_rules:
        sections.append("### Decision Rules\n" + "\n".join(f"- {r}" for r in pkg.decision_rules[:8]))
    if pkg.stop_conditions:
        sections.append("### Batch Stop vs Per-Item Handling\n" + "\n".join(f"- {s}" for s in pkg.stop_conditions[:5]))
    if pkg.common_mistakes:
        sections.append("### Avoid These Observed Errors\n" + "\n".join(f"- {m}" for m in pkg.common_mistakes[:6]))
    if include_tools and pkg.required_tools:
        sections.append("### Required Verification Tools\n" + "\n".join(f"- Call `{t}` before submitting." for t in pkg.required_tools[:6]))
    if pkg.positive_examples:
        pos_lines = []
        for ex in pkg.positive_examples[:2]:
            pos_lines.append(f"- {ex.get('pattern', '')} => {json.dumps(ex.get('expected_snippet', ''), ensure_ascii=False)}")
        sections.append("### Contrastive Correct Examples\n" + "\n".join(pos_lines))
    if pkg.negative_examples:
        neg_lines = []
        for ex in pkg.negative_examples[:2]:
            neg_lines.append(f"- WRONG: {ex.get('wrong', '')} | FIX: {ex.get('correction', '')}")
        sections.append("### Contrastive Failure Corrections\n" + "\n".join(neg_lines))
    if pkg.self_check:
        sections.append("### Pre-Submit Self-Check\n" + "\n".join(f"- [ ] {s}" for s in pkg.self_check[:6]))

    rendered = "\n\n".join(sections)
    if len(rendered) > max_chars:
        rendered = rendered[: max_chars - 24].rstrip() + "\n...(trimmed concisely)"
    return rendered


class TeachingAssetStore:
    """Manages versioned teaching assets with binding verification, freeze, and rollback."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir else None
        self._versions: dict[tuple[str, str, str], list[TeachingPackage]] = {}
        if self.root_dir is not None and self.root_dir.is_dir():
            self._load_all()

    def _load_all(self) -> None:
        assert self.root_dir is not None
        for p in sorted(self.root_dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                versions = [TeachingPackage.from_dict(v, verify_hash=True) for v in (raw.get("versions") or [])]
                if versions:
                    self._versions[self._key(versions[-1])] = versions
            except Exception:
                continue

    @staticmethod
    def _key(pkg: TeachingPackage) -> tuple[str, str, str]:
        return (pkg.student_model, str(pkg.student_model_version or "unversioned"), pkg.task_signature)

    def save_version(self, pkg: TeachingPackage, *, activate: bool = True) -> TeachingPackage:
        pkg.recompute_sha256()
        k = self._key(pkg)
        lst = self._versions.setdefault(k, [])
        if activate:
            for prev in lst:
                if prev.status == "active" and prev.version != pkg.version:
                    prev.status = "superseded"
            pkg.status = "active"
        existing = next((i for i, p in enumerate(lst) if p is pkg), None)
        if existing is None:
            lst.append(pkg)
        else:
            lst[existing] = pkg  # re-saving the same object replaces in place, never duplicates
        self._persist(k)
        return pkg

    def list_versions(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
    ) -> list[TeachingPackage]:
        k = (student_model, str(student_model_version or "unversioned"), task_signature)
        return list(self._versions.get(k, []))

    def list_all_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for lst in self._versions.values():
            for pkg in lst:
                out.append(pkg.to_dict())
        return out

    def get_active(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
        contract_sha256: str | None = None,
        tool_version: str | None = None,
        student_deployment_fingerprint: str | None = None,
        require_admitted: bool = False,
        require_published: bool = False,
    ) -> TeachingPackage | None:
        versions = self.list_versions(
            student_model=student_model,
            student_model_version=student_model_version,
            task_signature=task_signature,
        )
        for pkg in reversed(versions):
            if pkg.status in {"active", "frozen", "published"} and pkg.revalidation_status == "valid":
                if require_admitted and not pkg.admitted:
                    continue
                if require_published and not pkg.published:
                    continue
                if contract_sha256 and pkg.contract_sha256 and pkg.contract_sha256 != contract_sha256:
                    continue
                if tool_version and pkg.tool_version and pkg.tool_version != tool_version:
                    continue
                if student_deployment_fingerprint and pkg.student_deployment_fingerprint and pkg.student_deployment_fingerprint != student_deployment_fingerprint:
                    continue
                pkg.verify_integrity()
                return pkg
        return None

    def publish(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
        version: int,
    ) -> TeachingPackage:
        k = (student_model, str(student_model_version or "unversioned"), task_signature)
        lst = self._versions.get(k, [])
        target = next((p for p in lst if p.version == version), None)
        if target is None:
            raise KeyError(f"teaching version v{version} not found for {k}")
        if not target.admitted:
            raise ValueError("cannot publish unadmitted teaching package")
        if target.revalidation_status != "valid":
            raise ValueError("teaching package needs revalidation before publish")
        # M4.3.1: publishing re-runs the shared admission gate (structure + re-render + receipt); legacy shells stay read-only.
        _, _, gate_reason = load_admitted_short_teaching(target)
        if gate_reason:
            raise ValueError(f"cannot publish teaching package failing the admission gate: {gate_reason}")
        for p in lst:
            if p.version != version and p.published:
                p.published = False
        target.published = True
        target.status = "published"
        self._persist(k)
        return target

    def revoke(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
        version: int,
    ) -> TeachingPackage:
        k = (student_model, str(student_model_version or "unversioned"), task_signature)
        lst = self._versions.get(k, [])
        target = next((p for p in lst if p.version == version), None)
        if target is None:
            raise KeyError(f"teaching version v{version} not found for {k}")
        target.published = False
        target.status = "revoked"
        self._persist(k)
        return target

    def mark_needs_revalidation_for_student_switch(
        self,
        *,
        new_student_fingerprint: str,
        new_student_model: str,
        reason: str,
    ) -> int:
        changed = 0
        for k, lst in list(self._versions.items()):
            touched = False
            for pkg in lst:
                bound_fp = pkg.student_deployment_fingerprint
                if bound_fp and bound_fp != new_student_fingerprint:
                    pkg.revalidation_status = "needs_revalidation"
                    pkg.revalidation_reason = reason
                    pkg.published = False
                    touched = True
                    changed += 1
                elif not bound_fp and pkg.student_model and pkg.student_model != new_student_model:
                    pkg.revalidation_status = "needs_revalidation"
                    pkg.revalidation_reason = reason
                    pkg.published = False
                    touched = True
                    changed += 1
            if touched:
                self._persist(k)
        return changed

    def restore_valid_for_student_deployment(
        self,
        *,
        student_deployment_fingerprint: str,
        student_model: str | None = None,
    ) -> list[dict[str, Any]]:
        """Restore assets whose bound deployment matches again (e.g. after role switch-back/rollback)."""
        restored: list[dict[str, Any]] = []
        for k, lst in list(self._versions.items()):
            touched = False
            for pkg in lst:
                if pkg.status in {"revoked", "invalidated", "rolled_back", "superseded"}:
                    continue
                if pkg.revalidation_status != "needs_revalidation":
                    continue
                bound_fp = pkg.student_deployment_fingerprint
                match = (bound_fp and bound_fp == student_deployment_fingerprint) or (
                    not bound_fp and student_model and pkg.student_model == student_model
                )
                if not match:
                    continue
                if pkg.admitted:
                    _, _, gate_reason = load_admitted_short_teaching(
                        pkg, student_deployment_fingerprint=bound_fp or student_deployment_fingerprint,
                        task_signature=pkg.task_signature, student_model=student_model,
                        require_runtime_binding=True,
                    )
                    if gate_reason:
                        continue
                pkg.revalidation_status = "valid"
                pkg.revalidation_reason = ""
                if pkg.status == "published" and pkg.admitted:
                    pkg.published = True
                restored.append({"version": pkg.version, "student_model": pkg.student_model,
                                 "task_signature": pkg.task_signature})
                touched = True
            if touched:
                self._persist(k)
        return restored

    def rollback(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
        to_version: int,
    ) -> TeachingPackage:
        k = (student_model, str(student_model_version or "unversioned"), task_signature)
        lst = self._versions.get(k, [])
        target = next((p for p in lst if p.version == to_version), None)
        if target is None:
            raise KeyError(f"teaching version v{to_version} not found for {k}")
        if target.admitted and target.revalidation_status == "valid":
            _, _, gate_reason = load_admitted_short_teaching(target)
            if gate_reason:
                raise ValueError(f"cannot roll back to a teaching package failing the admission gate: {gate_reason}")
        for pkg in lst:
            if pkg.version == to_version:
                target = pkg
            elif pkg.status in {"active", "frozen", "published"}:
                pkg.status = "rolled_back"
                pkg.published = False
        target.status = "published" if target.admitted else "active"
        if target.admitted:
            target.published = True
        self._persist(k)
        return target

    def freeze(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
    ) -> TeachingPackage | None:
        pkg = self.get_active(
            student_model=student_model,
            student_model_version=student_model_version,
            task_signature=task_signature,
        )
        if pkg is not None:
            pkg.status = "frozen"
            self._persist(self._key(pkg))
        return pkg

    def invalidate_all(
        self,
        *,
        student_model: str,
        student_model_version: str | None,
        task_signature: str,
    ) -> None:
        k = (student_model, str(student_model_version or "unversioned"), task_signature)
        for pkg in self._versions.get(k, []):
            pkg.status = "invalidated"
        self._persist(k)

    def _persist(self, key: tuple[str, str, str]) -> None:
        if self.root_dir is None:
            return
        safe_model = key[0].replace("/", "__").replace(":", "_")
        target = self.root_dir / f"{safe_model}__{key[1]}__{key[2]}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"versions": [p.to_dict() for p in self._versions.get(key, [])]}
        write_json_atomic(target, payload)
