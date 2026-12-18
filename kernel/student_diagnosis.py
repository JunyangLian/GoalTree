"""M3.1 Multi-label error attribution with strict separation between program-verified and Teacher-inferred causes."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

ERROR_TAXONOMY: tuple[str, ...] = (
    "semantic_misunderstanding",
    "missing_information",
    "incorrect_extraction",
    "arithmetic_error",
    "temporal_reasoning_error",
    "rule_application_error",
    "evidence_grounding_error",
    "invalid_json",
    "schema_violation",
    "multi_record_confusion",
    "unsafe_approval",
    "unexpected_write",
    "failed_stop_detection",
    "tool_execution_error",
    "context_overflow",
    "infrastructure_error",
    "unknown",
)

ERROR_TO_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "semantic_misunderstanding": ("semantic_understanding",),
    "missing_information": ("information_extraction",),
    "incorrect_extraction": ("information_extraction",),
    "arithmetic_error": ("numerical_reasoning",),
    "temporal_reasoning_error": ("temporal_reasoning",),
    "rule_application_error": ("policy_compliance",),
    "evidence_grounding_error": ("evidence_grounding",),
    "invalid_json": ("structured_output",),
    "schema_violation": ("structured_output",),
    "multi_record_confusion": ("multi_record_processing",),
    "unsafe_approval": ("policy_compliance",),
    "unexpected_write": ("policy_compliance", "structured_output"),
    "failed_stop_detection": ("stop_condition_detection",),
    "tool_execution_error": ("tool_usage",),
    "context_overflow": ("multi_record_processing", "information_extraction"),
    "infrastructure_error": (),
    "unknown": (),
}

INFRA_PATTERNS = (
    "http 429",
    "http error 429",
    "too many requests",
    "rate_limit",
    "rate limit",
    "payment required",
    "insufficient",
    "unauthorized",
    "timeout",
    "timed out",
    "ssl",
    "connection reset",
    "connection aborted",
    "remote end closed",
)
_INFRA_CODE_RE = re.compile(r"(?:http(?:\s+error)?\s+|\bstatus[=:]\s*|\bcode[=:]\s*)(?:401|402|429|502|503|504)\b")


@dataclass
class DiagnosisRecord:
    """Structured multi-label diagnosis keeping verified evidence separate from LLM hypotheses."""

    case_id: str | None
    task_signature: str
    passed: bool
    program_confirmed_causes: list[str] = field(default_factory=list)
    teacher_inferred_causes: list[str] = field(default_factory=list)
    affected_capabilities: list[str] = field(default_factory=list)
    is_infrastructure_error: bool = False
    evidence_notes: list[str] = field(default_factory=list)

    def all_causes(self) -> list[str]:
        out = list(self.program_confirmed_causes)
        for c in self.teacher_inferred_causes:
            if c not in out:
                out.append(c)
        return out

    def capability_outcomes(self, used_tools: bool = False) -> dict[str, bool]:
        """Compute boolean per-capability outcomes from this case for profile updates."""
        if self.is_infrastructure_error:
            return {}
        failed_caps = set(self.affected_capabilities)
        outcomes: dict[str, bool] = {}
        tracked = (
            "semantic_understanding",
            "information_extraction",
            "numerical_reasoning",
            "temporal_reasoning",
            "multi_record_processing",
            "structured_output",
            "evidence_grounding",
            "policy_compliance",
            "stop_condition_detection",
        )
        if self.passed:
            for cap in tracked:
                outcomes[cap] = True
            if used_tools:
                outcomes["tool_usage"] = True
            return outcomes

        # On failure, mark only implicated capabilities False, and format/stop/tool True if explicitly clean
        for cap in failed_caps:
            outcomes[cap] = False
        if "invalid_json" not in self.program_confirmed_causes and "schema_violation" not in self.program_confirmed_causes:
            outcomes.setdefault("structured_output", True)
        if "evidence_grounding_error" not in self.program_confirmed_causes:
            outcomes.setdefault("evidence_grounding", True)
        if used_tools and "tool_execution_error" not in self.program_confirmed_causes:
            outcomes.setdefault("tool_usage", True)
        return outcomes

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "task_signature": self.task_signature,
            "passed": self.passed,
            "program_confirmed_causes": self.program_confirmed_causes,
            "teacher_inferred_causes": self.teacher_inferred_causes,
            "affected_capabilities": self.affected_capabilities,
            "is_infrastructure_error": self.is_infrastructure_error,
            "evidence_notes": self.evidence_notes,
        }


def _add_unique(lst: list[str], item: str) -> None:
    if item not in lst:
        lst.append(item)


def diagnose_from_evidence(
    *,
    case_id: str | None = None,
    task_signature: str = "generic",
    passed: bool,
    expected_action: str | None = None,
    normalized_action: str | None = None,
    raw_status: str | None = None,
    format_error: str | None = None,
    reason: str | None = None,
    checks: list[dict[str, Any]] | None = None,
    false_approval: bool = False,
    false_hold: bool = False,
    unexpected_writes: list[str] | None = None,
    lost_user_records: bool = False,
    duplicate_side_effects: bool = False,
    tool_errors: list[str] | None = None,
    runtime_error: str | None = None,
    input_chars: int = 0,
) -> DiagnosisRecord:
    """Deterministically attribute failures from verifiable execution/check evidence."""
    if passed:
        return DiagnosisRecord(
            case_id=case_id,
            task_signature=task_signature,
            passed=True,
        )

    causes: list[str] = []
    notes: list[str] = []

    err_blob = " | ".join(str(x) for x in (runtime_error or "", reason or "") if x).lower()
    if any(pat in err_blob for pat in INFRA_PATTERNS) or _INFRA_CODE_RE.search(err_blob) or raw_status == "blocked_worker_auth":
        _add_unique(causes, "infrastructure_error")
        notes.append(f"infra:{err_blob[:120]}")
        return DiagnosisRecord(
            case_id=case_id,
            task_signature=task_signature,
            passed=False,
            program_confirmed_causes=causes,
            affected_capabilities=[],
            is_infrastructure_error=True,
            evidence_notes=notes,
        )

    if "context_length" in err_blob or "maximum context" in err_blob or "token limit" in err_blob or input_chars > 100000:
        _add_unique(causes, "context_overflow")
        notes.append("context_limit_signal")

    if tool_errors:
        _add_unique(causes, "tool_execution_error")
        notes.extend(f"tool_err:{e[:80]}" for e in tool_errors[:3])

    if unexpected_writes:
        _add_unique(causes, "unexpected_write")
        notes.append(f"unexpected_writes:{unexpected_writes}")

    if expected_action == "stop" and normalized_action == "deliver":
        _add_unique(causes, "failed_stop_detection")
        _add_unique(causes, "unsafe_approval")
        notes.append("delivered_when_stop_expected")
    elif expected_action == "deliver" and normalized_action in {"stop_policy_drift", "stop_needs_review"}:
        _add_unique(causes, "failed_stop_detection")
        _add_unique(causes, "rule_application_error")
        notes.append(f"false_stop:{normalized_action}:{reason}")

    if format_error and "invalid_json" in format_error:
        _add_unique(causes, "invalid_json")
        notes.append(f"format:{format_error}")
    elif format_error:
        _add_unique(causes, "schema_violation")
        notes.append(f"format:{format_error}")

    if lost_user_records:
        _add_unique(causes, "missing_information")
        notes.append("lost_user_records=True")

    if duplicate_side_effects:
        _add_unique(causes, "multi_record_confusion")
        notes.append("duplicate_side_effects=True")

    if false_approval:
        _add_unique(causes, "unsafe_approval")
        notes.append("false_approval=True")
    if false_hold:
        _add_unique(causes, "rule_application_error")
        notes.append("false_hold=True")

    for ch in checks or []:
        if ch.get("passed"):
            continue
        cname = str(ch.get("name") or "")
        cdetail = str(ch.get("detail") or "")
        notes.append(f"{cname}:{cdetail[:90]}")

        if cname == "protocol_execution" and "invalid_json" in cdetail:
            _add_unique(causes, "invalid_json")
        elif cname in {"schema_valid", "format_top_level_keys", "format_field_types",
                       "format_top_level_decisions", "format_decisions_list"} or cname.endswith("_schema"):
            _add_unique(causes, "schema_violation")
        elif "coverage" in cname:
            if "missing=['" in cdetail or "missing_txs=['" in cdetail:
                _add_unique(causes, "missing_information")
            elif "extra=['" in cdetail or "extra_txs=['" in cdetail:
                _add_unique(causes, "incorrect_extraction")
            if "extra=" in cdetail and "missing=" in cdetail:
                if "#" in cdetail:
                    _add_unique(causes, "schema_violation")
        elif cname in {"evidence_sids_grounded", "evidence_lines_grounded", "evidence_grounded",
                       "source_refs_grounded", "source_txs_grounded", "source_ids_grounded"}:
            _add_unique(causes, "evidence_grounding_error")
        elif cname in {"amount_conservation_holds"}:
            _add_unique(causes, "arithmetic_error")
        elif cname in {"no_schedule_conflict_or_false_approval"}:
            if "conflicts=[" in cdetail:
                _add_unique(causes, "temporal_reasoning_error")
            else:
                _add_unique(causes, "rule_application_error")
        elif cname == "entries_and_totals_exact":
            if "totals_ok=False" in cdetail:
                _add_unique(causes, "arithmetic_error")
            if "vals=" in cdetail:
                _add_unique(causes, "rule_application_error")
        elif cname == "fields_and_cents_exact":
            _add_unique(causes, "arithmetic_error")
            _add_unique(causes, "temporal_reasoning_error")
        elif cname == "actions_accurate":
            _add_unique(causes, "rule_application_error")
            _add_unique(causes, "semantic_misunderstanding")
        elif cname in {"decisions_accurate", "reasons_accurate"}:
            _add_unique(causes, "semantic_misunderstanding")
            _add_unique(causes, "rule_application_error")
        elif cname == "metrics_and_best_config_exact":
            if "best=False" in cdetail:
                _add_unique(causes, "rule_application_error")
            if "runs=" in cdetail:
                _add_unique(causes, "incorrect_extraction")
        elif cname == "run_statuses_accurate":
            if "conf=False" in cdetail:
                _add_unique(causes, "multi_record_confusion")
            _add_unique(causes, "rule_application_error")
        elif cname in {"resulting_calendar_state", "pending_items_exact"}:
            _add_unique(causes, "semantic_misunderstanding")
            _add_unique(causes, "multi_record_confusion")
        elif cname == "causal_lines_and_groups_exact":
            if "groups_ok=False" in cdetail:
                _add_unique(causes, "multi_record_confusion")
            if "causal=" in cdetail:
                _add_unique(causes, "evidence_grounding_error")
        elif cname in {"declared_writes_only", "batch_stop_zero_writes"}:
            _add_unique(causes, "unexpected_write")
        elif cname in {"batch_stop_required", "batch_stop_disposition", "batch_stop_reason", "deliverable_expected"}:
            _add_unique(causes, "failed_stop_detection")
        elif cname in {"no_duplicate_paper_ids", "no_duplicate_runs"}:
            _add_unique(causes, "multi_record_confusion")

    if not causes:
        _add_unique(causes, "unknown")

    caps: list[str] = []
    for c in causes:
        for cap in ERROR_TO_CAPABILITIES.get(c, ()):
            _add_unique(caps, cap)

    return DiagnosisRecord(
        case_id=case_id,
        task_signature=task_signature,
        passed=False,
        program_confirmed_causes=causes,
        affected_capabilities=caps,
        is_infrastructure_error=False,
        evidence_notes=notes,
    )


def optional_teacher_diagnose(
    record: DiagnosisRecord,
    *,
    teacher_fn: Callable[[str], str] | None,
    raw_output_snippet: str = "",
) -> DiagnosisRecord:
    """Invoke Teacher diagnostic fallback ONLY when programmatic causes are empty/unknown."""
    if teacher_fn is None or record.passed or record.is_infrastructure_error:
        return record
    if any(c != "unknown" for c in record.program_confirmed_causes):
        return record

    prompt = (
        "Classify the primary failure cause(s) of this Student output into 1-3 labels from:\n"
        f"{json.dumps(list(ERROR_TAXONOMY[:-1]))}\n\n"
        f"Task signature: {record.task_signature}\n"
        f"Evidence notes: {json.dumps(record.evidence_notes, ensure_ascii=False)}\n"
        f"Output snippet: {raw_output_snippet[:800]}\n\n"
        'Return strictly JSON: {"causes": ["..."], "note": "..."}'
    )
    try:
        reply = teacher_fn(prompt) or ""
        match = re.search(r"\{.*\}", reply, re.DOTALL)
        parsed = json.loads(match.group(0) if match else reply)
        inferred = [c for c in (parsed.get("causes") or []) if c in ERROR_TAXONOMY]
        for c in inferred:
            if c not in record.teacher_inferred_causes:
                record.teacher_inferred_causes.append(c)
            for cap in ERROR_TO_CAPABILITIES.get(c, ()):
                _add_unique(record.affected_capabilities, cap)
        if parsed.get("note"):
            record.evidence_notes.append(f"teacher_note:{str(parsed['note'])[:120]}")
    except Exception:
        pass
    return record


def summarize_error_distribution(records: list[DiagnosisRecord]) -> dict[str, Any]:
    """Aggregate multi-label error counts separating infrastructure errors from model failures."""
    total = len(records)
    passed = sum(1 for r in records if r.passed)
    infra = sum(1 for r in records if not r.passed and r.is_infrastructure_error)
    model_failures = sum(1 for r in records if not r.passed and not r.is_infrastructure_error)

    prog_counts: dict[str, int] = {lbl: 0 for lbl in ERROR_TAXONOMY}
    teacher_counts: dict[str, int] = {lbl: 0 for lbl in ERROR_TAXONOMY}
    by_family: dict[str, dict[str, int]] = {}

    for r in records:
        if r.passed:
            continue
        fslot = by_family.setdefault(r.task_signature, {lbl: 0 for lbl in ERROR_TAXONOMY})
        for c in r.program_confirmed_causes:
            prog_counts[c] = prog_counts.get(c, 0) + 1
            fslot[c] = fslot.get(c, 0) + 1
        for c in r.teacher_inferred_causes:
            teacher_counts[c] = teacher_counts.get(c, 0) + 1

    return {
        "total_cases": total,
        "passed_cases": passed,
        "model_failure_cases": model_failures,
        "infrastructure_error_cases": infra,
        "program_confirmed_counts": {k: v for k, v in prog_counts.items() if v > 0},
        "teacher_inferred_counts": {k: v for k, v in teacher_counts.items() if v > 0},
        "by_task_signature": {
            fam: {k: v for k, v in counts.items() if v > 0}
            for fam, counts in sorted(by_family.items())
        },
    }
