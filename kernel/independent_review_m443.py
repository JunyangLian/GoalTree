"""M4.4.3 product entry: checklist-guided verification, counter-evidence Critic, restricted local patch with
host revalidation/rollback, and at most one Teacher takeover.

Reuses M4.4.2 unified validation and prompt/grounding helpers. Product only reads public task/contract/inputs,
frozen checklist and candidate response; never verifier, answers, historical scores or case identifiers.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Callable

from .adaptive_executor_m441 import required_id_coverage
from .independent_review_m442 import (
    _diff_summary,
    _is_number_like,
    _norm_text,
    _norm_val,
    _source_grounded,
    _source_text,
    _values_equal,
    build_teacher_section,
    check_teacher_permission,
    parse_verifier_reply,
    parsed_deliverable_for_prompt,
    public_contract,
    resolve_candidate_path,
    whitelist_candidate,
)
from .unified_validation import unified_validate_response

CHECKLIST_PROMPT_VERSION = "m443-checklist-v1"
VERIFIER_PROMPT_VERSION = "m443-checklist-verifier-v1"
CRITIC_PROMPT_VERSION = "m443-counterevidence-critic-v1"
PATCH_PROMPT_VERSION = "m443-restricted-patch-v1"
RISK_POLICY_VERSION = "m443-risk-policy-v1"
PATCH_PROTOCOL = "m443-patch-v1"
RISK_POLICY: dict[str, Any] = {
    "version": RISK_POLICY_VERSION,
    "max_patch_attempts_per_candidate": 1,
    "max_teacher_takeovers_per_candidate": 1,
    "max_verifier_calls_per_candidate": 8,
    "max_records_removed_per_patch": 1,
    "auto_deliver_requires_no_program_violation": True,
    "auto_deliver_requires_no_confirmed_discrepancy": True,
    "critic_rejection_requires_grounded_counter_evidence": True,
    "verifier_parse_error_is_technical_trigger": True,
    "critical_unknown_constraints": ["stop_guard_consistency", "technical_execution"],
    "ignore_verifier_categories": ["wording", "ordering", "naming", "style", "free_text", "formatting"],
    "allowed_discrepancy_categories": [
        "value_mismatch", "missing_record", "extra_record", "scope_violation", "scope_missing",
        "enum_or_schema", "conservation", "time_conflict", "evidence_mismatch", "policy_rule",
    ],
}
_ALLOWED_CATS = set(RISK_POLICY["allowed_discrepancy_categories"])
_IGNORED_CATS = set(RISK_POLICY["ignore_verifier_categories"])
_FORBIDDEN = ("eval(", "exec(", "__import__", "subprocess", "os.system", "<script", "```python", "open(")
_CASE_ID_RE = re.compile(r"\b(?:exp|cal|log|ret|lit|led)_[a-z]+_\d+\b", re.IGNORECASE)


def _sha_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _strip_fence(raw: str) -> str:
    text = (raw or "").strip()
    m = re.fullmatch(r"```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?```", text, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else text


def _alnum(s: Any) -> str:
    return re.sub(r"[\W_]+", "", str(s or "").lower(), flags=re.UNICODE)


def _excerpt_found(excerpt: str, source_text: str) -> bool:
    ex = _alnum(excerpt)[:200]
    return len(ex) >= 6 and ex in _alnum(source_text)


# ------------------------------------------------------------------ Teacher checklist -------------------------------
def build_checklist_prompt(*, task_prompt: str, contract: dict[str, Any], demo: dict[str, Any] | None,
                           train_error_summary: dict[str, Any], input_names: list[str]) -> str:
    c = public_contract(contract)
    demo_txt = ""
    if demo:
        demo_txt = "\n[Verified demonstration (format/approach reference)]\n" + json.dumps(
            {k: demo.get(k) for k in ("prompt", "deliverable", "status", "verified_passed")}, ensure_ascii=False)[:3500] + "\n"
    return (
        "You are a Teacher writing a short REUSABLE VERIFICATION CHECKLIST for a weaker model on this office task. "
        "Use ONLY the public task, public contract, verified demonstration and sanitized training error categories below. "
        "Do not write solver code, do not hardcode answers, case ids or concrete input values that only fit one instance.\n\n"
        "Each checklist item must let a verifier check a candidate deliverable and return actionable evidence:\n"
        "- applicability conditions (which inputs/parameters make it apply)\n"
        "- input sources (public files/fields to read)\n"
        "- the constraint to verify (scope before decision before evidence before format)\n"
        "- generic locatable failure paths (e.g. <array>[i].<field> placeholders or generic field names)\n"
        "- legal exceptions (when a seeming difference is allowed)\n"
        "If a claim cannot be checked from public task/inputs, put it in unknowns instead of inventing a rule.\n\n"
        f"[Public task]\n{task_prompt}\n\n[Public contract]\n{json.dumps(c, ensure_ascii=False, sort_keys=True)}\n"
        f"{demo_txt}\n[Sanitized training error summary]\n{json.dumps(train_error_summary, ensure_ascii=False)[:1800]}\n\n"
        f"[Available public input filenames]\n{json.dumps(sorted(input_names), ensure_ascii=False)}\n\n"
        "Return ONLY one compact strict JSON object (no markdown, no prose):\n"
        '{"checklist_version":"m443-checklist-v1","items":[{"id":"C1","applies_when":"...","input_sources":["params.json"],'
        '"constraint":"...","failure_paths":["array[i].field"],"legal_exceptions":["..."]}],"unknowns":["..."]}\n'
        "At most 8 items. Keep each string under 240 characters."
    )


def parse_checklist_reply(raw: str, *, input_names: list[str], output_names: list[str] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    text = _strip_fence(raw)
    try:
        parsed = json.loads(text, strict=False)
    except Exception:
        try:
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(text[start:end + 1], strict=False)
            else:
                raise ValueError("no_json_object")
        except Exception as exc:
            return None, f"invalid_json:{str(exc)[:120]}"
    if not isinstance(parsed, dict):
        return None, "not_object"
    items = parsed.get("items")
    if not isinstance(items, list) or not items or len(items) > 8:
        return None, "items_missing_or_too_many"
    out_items = []
    ids = set()
    allowed_sources = set(input_names) | set(output_names or []) | {"task.md", "task", "prompt", "contract"}
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            return None, f"item_{idx}_not_object"
        iid = str(it.get("id") or f"C{idx+1}").strip()
        if not iid or iid in ids:
            return None, f"item_id_invalid:{iid}"
        constraint = str(it.get("constraint") or "").strip()
        applies = str(it.get("applies_when") or "").strip()
        sources = it.get("input_sources")
        paths = it.get("failure_paths")
        exceptions = it.get("legal_exceptions") if isinstance(it.get("legal_exceptions"), list) else []
        if not constraint or not applies:
            return None, f"item_{iid}_missing_constraint_or_condition"
        if not isinstance(sources, list) or not sources or not all(isinstance(x, str) and x.strip() for x in sources):
            return None, f"item_{iid}_missing_sources"
        clean_sources = []
        for s in sources:
            base = s.strip().split(":")[0]
            if base not in allowed_sources:
                return None, f"item_{iid}_unknown_source:{s[:60]}"
            clean_sources.append(s.strip())
        if not isinstance(paths, list) or not paths or not all(isinstance(x, str) and x.strip() for x in paths):
            return None, f"item_{iid}_missing_failure_paths"
        text_all = json.dumps(it, ensure_ascii=False)
        if any(tok in text_all for tok in _FORBIDDEN) or _CASE_ID_RE.search(text_all):
            return None, f"item_{iid}_forbidden_content"
        out_items.append({
            "id": iid, "applies_when": applies[:300], "input_sources": clean_sources[:6], "constraint": constraint[:400],
            "failure_paths": [str(x)[:160] for x in paths[:6]],
            "legal_exceptions": [str(x)[:240] for x in exceptions[:6]],
        })
        ids.add(iid)
    checklist = {
        "checklist_version": str(parsed.get("checklist_version") or CHECKLIST_PROMPT_VERSION),
        "items": out_items,
        "unknowns": [str(x)[:240] for x in (parsed.get("unknowns") or [])[:8]] if isinstance(parsed.get("unknowns"), list) else [],
    }
    checklist["checklist_sha256"] = _sha_text(json.dumps(checklist, sort_keys=True, ensure_ascii=False))
    return checklist, None


# ------------------------------------------------------------------ checklist verifier -----------------------------
def build_checklist_verifier_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str],
                                    checklist: dict[str, Any] | None, candidate_response: dict[str, Any],
                                    output_paths: list[str]) -> str:
    c = public_contract(contract)
    cand_view = parsed_deliverable_for_prompt(candidate_response, output_paths)
    cand_view = {"status": candidate_response.get("status"), "reason": candidate_response.get("reason"),
                 "writes": candidate_response.get("writes"), "parsed_outputs": cand_view.get("outputs")}
    cl = checklist or {"items": [], "unknowns": ["no checklist"]}
    return (
        "You are a strict independent verifier. You must ACTIVELY search for violations; never answer pass/pass/pass without "
        "checking every checklist rule against the raw inputs. If a record violates a public scope parameter, it is a "
        "scope_violation even when its internal fields look complete.\n\n"
        "Order:\n"
        "1) PARAMETER/SCOPE CHECK: read raw params.json and all input files; for every parameter that changes inclusion/exclusion, "
        "compute which records the candidate should contain and check for excluded records or omitted required records.\n"
        "2) DECISION CHECK: verify business conclusions, statuses, values, numbers, times, totals and groups against raw lines/rules.\n"
        "3) EVIDENCE CHECK: cited refs exist and support the claim; non-empty evidence where required.\n"
        "4) FORMAT/SCHEMA CHECK only last.\n\n"
        "Report ONLY provable factual discrepancies with exact candidate field path, candidate_value, verified_value, source_ref, "
        "source_excerpt copied verbatim from the cited source, category, severity, explanation (<=120 chars), checklist_item. "
        "For an out-of-scope record, do NOT set field to the whole array: set field to the offending record's field path "
        "(generic form <array>[i].<field>), candidate_value = that actual field value, verified_value = a clear marker such as "
        "\"EXCLUDED_BY_SCOPE\" (or expected value), source_ref = the public parameter file, source_excerpt = the exact parameter "
        "line. Never report free wording, whitespace, non-required array order, or allowed free-form names. Do not treat a "
        "plausible interpretation of ambiguous wording as a discrepancy; put unverifiable things in unknowns. If candidate is "
        "correct, discrepancies must be empty. At most 4 discrepancies; compact strict JSON only.\n\n"
        f"[Public task]\n{task_prompt.strip()}\n\n[Public contract]\n{json.dumps(c, ensure_ascii=False, sort_keys=True)}\n\n"
        f"[Verification checklist]\n{json.dumps(cl, ensure_ascii=False, sort_keys=True)[:6000]}\n\n"
        f"[Raw input files]\n{json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False)}\n\n"
        f"[Candidate response]\n{json.dumps(cand_view, ensure_ascii=False, sort_keys=True)}\n\n"
        'Return ONLY one JSON object with these exact top-level keys: '
        '{"scope_rule_check":[{"rule":"...","param_value":"...","candidate_observation":"...","violated":true|false}],'
        '"scope":"pass"|"fail"|"unknown","decision":"pass"|"fail"|"unknown","evidence":"pass"|"fail"|"unknown",'
        '"verdict":"consistent"|"discrepancies"|"unknown","discrepancies":[...],"unknowns":[...]}. '
        'Put every violation as a separate object in the top-level "discrepancies" list (not inside scope_rule_check). '
        'Each discrepancy must have exact keys: field, candidate_value, verified_value, source_ref, source_excerpt, '
        'category (value_mismatch|missing_record|extra_record|scope_violation|scope_missing|enum_or_schema|conservation|'
        'time_conflict|evidence_mismatch|policy_rule), severity (high|medium|low), explanation, '
        'checklist_item (checklist id or "general").'
    )


def parse_m443_verifier_reply(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    text = _strip_fence(raw or "")
    parsed = None
    err = None
    try:
        parsed = json.loads(text, strict=False)
    except Exception:
        start = text.find("{")
        if start != -1:
            try:
                parsed, _ = json.JSONDecoder().raw_decode(text, start)
            except Exception as exc:
                err = f"invalid_json:{str(exc)[:120]}"
        else:
            err = "no_json_object"
    if parsed is None:
        return None, err or "invalid_json"
    for key in ("scope", "decision", "evidence"):
        val = parsed.get(key)
        if not isinstance(val, str) or val.strip().lower() not in {"pass", "fail", "unknown"}:
            return None, f"missing_or_invalid_section:{key}"
    if not isinstance(parsed.get("discrepancies", []), list):
        return None, "discrepancies_not_list"
    if str(parsed.get("verdict") or "").strip().lower() not in {"consistent", "discrepancies", "unknown"}:
        return None, "missing_or_invalid_verdict"
    # tolerate models that place a structured violation inside scope_rule_check entries
    if not parsed.get("discrepancies"):
        extra = []
        for entry in (parsed.get("scope_rule_check") or [])[:20]:
            if isinstance(entry, dict) and entry.get("violated") is True and entry.get("field") and entry.get("category"):
                extra.append({k: entry.get(k) for k in ("field", "candidate_value", "verified_value", "source_ref", "source_excerpt",
                                                        "category", "severity", "explanation", "checklist_item") if k in entry})
        if extra:
            parsed = {**parsed, "discrepancies": extra}
    return parsed, None


def validate_m443_findings(parsed: dict[str, Any], *, candidate_response: dict[str, Any], contract: dict[str, Any],
                           inputs: dict[str, str], output_paths: list[str], task_prompt: str,
                           program_verified_paths: list[str] | None = None,
                           checklist_ids: set[str] | None = None) -> dict[str, Any]:
    deliverable = None
    writes = candidate_response.get("writes") if isinstance(candidate_response.get("writes"), dict) else {}
    path = output_paths[0] if output_paths else (contract.get("output_paths") or [None])[0]
    if path and path in writes:
        raw = writes[path]
        if isinstance(raw, dict):
            deliverable = raw
        elif isinstance(raw, str):
            try:
                deliverable = json.loads(raw)
            except Exception:
                deliverable = None
    prog_verified = set(program_verified_paths or [])
    confirmed, uncertain, ignored = [], [], []
    raw_findings = parsed.get("discrepancies") or []
    for item in raw_findings[:20]:
        if not isinstance(item, dict):
            uncertain.append({"reason": "finding_not_object", "raw": item})
            continue
        field = str(item.get("field") or item.get("path") or "").strip()
        cat = str(item.get("category") or "").strip().lower()
        if cat in _IGNORED_CATS:
            ignored.append({"field": field, "category": cat, "reason": "ignored_free_form_or_style"})
            continue
        source_ref = str(item.get("source_ref") or item.get("source") or "").strip()
        source_excerpt = str(item.get("source_excerpt") or item.get("excerpt") or item.get("quote") or item.get("evidence") or "").strip()
        cand_val = item.get("candidate_value", item.get("actual_value", item.get("candidate")))
        verified_val = item.get("verified_value", item.get("expected_value", item.get("expected", item.get("correct_value"))))
        explanation = str(item.get("explanation") or item.get("explaination") or item.get("reason") or item.get("detail") or "").strip()
        checklist_item = str(item.get("checklist_item") or item.get("checklist_id") or "general").strip()
        finding = {"field": field, "candidate_value": cand_val, "verified_value": verified_val, "source_ref": source_ref,
                   "source_excerpt": source_excerpt[:300], "category": cat, "severity": str(item.get("severity") or "medium").lower(),
                   "explanation": explanation[:500], "checklist_item": checklist_item}
        if field in prog_verified and cat in {"value_mismatch", "conservation"}:
            ignored.append({**finding, "reason": "verified_by_unified_program"})
            continue
        if _values_equal(cand_val, verified_val):
            ignored.append({**finding, "reason": "no_actual_difference"})
            continue
        if cat not in _ALLOWED_CATS:
            uncertain.append({**finding, "reason": "category_not_allowed"})
            continue
        if not field or not source_ref or verified_val is None or not explanation or len(source_excerpt) < 4:
            uncertain.append({**finding, "reason": "missing_required_concrete_fields"})
            continue
        if not _source_grounded(source_ref, inputs):
            uncertain.append({**finding, "reason": "source_ref_not_grounded"})
            continue
        src_text = _source_text(source_ref, inputs, task_prompt)
        if not _excerpt_found(source_excerpt, src_text):
            uncertain.append({**finding, "reason": "source_excerpt_not_found_in_cited_source"})
            continue
        task_rule_ref = source_ref.strip().lower() in {"task.md", "task", "prompt"} or source_ref.strip().lower().startswith("task.md:")
        if task_rule_ref and (cat in {"conservation", "time_conflict"}
                              or (cat == "value_mismatch" and _is_number_like(cand_val) and _is_number_like(verified_val))
                              or isinstance(cand_val, (list, dict)) or isinstance(verified_val, (list, dict))):
            uncertain.append({**finding, "reason": "rule_source_not_concrete_for_value_or_container_discrepancy"})
            continue
        leaf = field.split(".")[-1].split("[")[0]
        if leaf in {"root_cause_signature", "group_key"} and cat in {"value_mismatch", "evidence_mismatch"}:
            ignored.append({**finding, "reason": "free_form_name_difference"})
            continue
        if isinstance(deliverable, dict):
            found, actual = resolve_candidate_path(deliverable, field)
            if found:
                if not _values_equal(cand_val, actual):
                    uncertain.append({**finding, "reason": "reported_candidate_value_differs_from_actual", "actual_candidate_value": actual})
                    continue
            else:
                if cat not in {"missing_record", "extra_record", "scope_missing", "scope_violation", "time_conflict", "policy_rule"} and field not in {"status", "reason"}:
                    uncertain.append({**finding, "reason": "candidate_field_not_found"})
                    continue
                if field in {"status", "reason"} and not _values_equal(cand_val, candidate_response.get(field)):
                    uncertain.append({**finding, "reason": "reported_status_or_reason_mismatch", "actual_candidate_value": candidate_response.get(field)})
                    continue
        if checklist_ids and checklist_item != "general" and checklist_item not in checklist_ids:
            uncertain.append({**finding, "reason": "unknown_checklist_item"})
            continue
        confirmed.append(finding)
    return {
        "parse_error": None, "verdict": str(parsed.get("verdict") or "").lower(),
        "sections": {"scope": str(parsed.get("scope")).lower(), "decision": str(parsed.get("decision")).lower(),
                     "evidence": str(parsed.get("evidence")).lower()},
        "confirmed": confirmed, "uncertain": uncertain, "ignored": ignored,
        "unknowns": [str(x)[:300] for x in (parsed.get("unknowns") or [])[:15]] if isinstance(parsed.get("unknowns"), list) else [],
    }


# ------------------------------------------------------------------ counter-evidence Critic -------------------------
def build_m443_critic_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str],
                             candidate_response: dict[str, Any], output_paths: list[str], findings: list[dict[str, Any]]) -> str:
    c = public_contract(contract)
    cand_view = parsed_deliverable_for_prompt(candidate_response, output_paths)
    return (
        "You are a strict independent reviewer checking whether suspected discrepancies are DEFINITELY provable. "
        "For each suspected discrepancy, INDEPENDENTLY recompute from the raw inputs and explicit instructions; do NOT trust the "
        "suspected discrepancy's explanation. Decide confirm=true only if the candidate is provably wrong after your own recomputation. "
        "You may set confirm=false ONLY when you can give concrete grounded counter_evidence from the raw inputs/task showing the "
        "candidate value is correct: a field, the candidate value, source_ref (input filename or task.md), and source_excerpt copied "
        "verbatim from that source. If the candidate result matches an explicit raw instruction (e.g. a requested relative time shift, "
        "duration preserved, unit conversion, aggregation, required canonical formatting), set confirm=false and put that instruction "
        "in counter_evidence. If you cannot provide grounded counter_evidence, you MUST set confirm=true. Missing/unsupported rejection "
        "does not clear risk.\n\n"
        f"[Public task]\n{task_prompt.strip()}\n\n[Public contract]\n{json.dumps(c, ensure_ascii=False, sort_keys=True)}\n\n"
        f"[Raw input files]\n{json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False)}\n\n"
        f"[Candidate response]\n{json.dumps({'status': candidate_response.get('status'), 'reason': candidate_response.get('reason'), 'outputs': cand_view.get('outputs')}, ensure_ascii=False, sort_keys=True)}\n\n"
        f"[Suspected discrepancies]\n{json.dumps(findings, ensure_ascii=False)[:7000]}\n\n"
        'Return ONLY one compact JSON object: {"decisions":[{"field":"...","confirm":true|false,"reason":"...",'
        '"counter_evidence":null|{"field":"...","value":...,"source_ref":"...","source_excerpt":"..."}}]} '
        "with one decision per suspected field; reasons under 100 chars; no prose."
    )


def parse_m443_critic_reply(raw: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    parsed, err = parse_verifier_reply(raw or "")
    if parsed is None:
        return {}, err
    out: dict[str, dict[str, Any]] = {}
    for it in (parsed.get("decisions") or [])[:20]:
        if not isinstance(it, dict):
            continue
        field = str(it.get("field") or it.get("path") or "").strip()
        if field:
            out[field] = {"confirm": it.get("confirm") is True, "confirm_raw": it.get("confirm"),
                          "reason": str(it.get("reason") or it.get("explanation") or "")[:300],
                          "counter_evidence": it.get("counter_evidence") if isinstance(it.get("counter_evidence"), dict) else None}
    if not out:
        return {}, "critic_no_decisions"
    return out, None


def apply_m443_critic(*, findings: list[dict[str, Any]], raw: str, candidate_response: dict[str, Any],
                      contract: dict[str, Any], inputs: dict[str, str], output_paths: list[str], task_prompt: str) -> dict[str, Any]:
    decisions, err = parse_m443_critic_reply(raw)
    kept, rejected_valid, rejected_invalid = [], [], []
    if err:
        # Critic failure cannot clear any existing risk.
        return {"critic_parse_error": err, "confirmed": list(findings), "rejected_valid": [], "rejected_invalid": [],
                "decisions": {}, "rejection_cleared": 0}
    for f in findings:
        dec = decisions.get(f.get("field"))
        if dec is None:
            kept.append({**f, "critic": "missing_decision_keeps_risk"})
            continue
        if dec.get("confirm") is True:
            kept.append({**f, "critic": "confirmed", "critic_reason": dec.get("reason")})
            continue
        # confirm false -> require valid counter evidence
        ce = dec.get("counter_evidence")
        ok = False; why = "missing_counter_evidence"
        if isinstance(ce, dict):
            src = str(ce.get("source_ref") or "").strip()
            exc = str(ce.get("source_excerpt") or "").strip()
            field_ce = str(ce.get("field") or f.get("field") or "").strip()
            val_ce = ce.get("value", ce.get("candidate_value"))
            if not src or not _source_grounded(src, inputs):
                why = "counter_source_not_grounded"
            elif not _excerpt_found(exc, _source_text(src, inputs, task_prompt)):
                why = "counter_excerpt_not_found"
            elif val_ce is None and ce.get("value", ce.get("candidate_value")) is None and "value" not in ce and "candidate_value" not in ce:
                why = "counter_value_missing"
            else:
                # actual candidate value must match the counter-evidence value when field resolves
                deliverable = None
                writes = candidate_response.get("writes") if isinstance(candidate_response.get("writes"), dict) else {}
                pth = output_paths[0] if output_paths else (contract.get("output_paths") or [None])[0]
                if pth in writes:
                    rv = writes[pth]
                    try:
                        deliverable = rv if isinstance(rv, dict) else json.loads(rv)
                    except Exception:
                        deliverable = None
                if isinstance(deliverable, dict):
                    found, actual = resolve_candidate_path(deliverable, field_ce)
                    if found and not _values_equal(val_ce, actual):
                        why = "counter_value_differs_from_candidate"
                    else:
                        ok = True
                else:
                    ok = True
        if ok:
            rejected_valid.append({**f, "critic": "rejected_with_grounded_counter_evidence",
                                   "critic_reason": dec.get("reason"), "counter_evidence": ce})
        else:
            rejected_invalid.append({**f, "critic": "rejection_invalid_keeps_risk", "why": why,
                                     "critic_reason": dec.get("reason"), "counter_evidence": ce})
            kept.append({**f, "critic": "rejection_invalid_keeps_risk", "why": why})
    return {"critic_parse_error": None, "confirmed": kept, "rejected_valid": rejected_valid,
            "rejected_invalid": rejected_invalid, "decisions": decisions, "rejection_cleared": len(rejected_valid)}


# ------------------------------------------------------------------ risk decision ------------------------------------
def decide_risk_m443(*, program: dict[str, Any], verifier: dict[str, Any] | None, critic: dict[str, Any] | None = None,
                     policy_config: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = RISK_POLICY if policy_config is None else policy_config
    violations = list(program.get("violations") or [])
    ver = verifier or {}
    val = ver.get("validated") or {}
    ver_parse_error = ver.get("parse_error") or val.get("parse_error")
    confirmed = list((critic or {}).get("confirmed") if critic is not None else (val.get("confirmed") or []))
    targets: list[dict[str, Any]] = []
    out: dict[str, Any] = {
        "risk_level": "none", "risk_sources": [], "program_violations": violations,
        "verifier_discrepancies": confirmed, "before_critic_confirmed": list(val.get("confirmed") or []),
        "critic_rejected_valid": list((critic or {}).get("rejected_valid") or []),
        "critic_rejected_invalid": list((critic or {}).get("rejected_invalid") or []),
        "technical_trigger": bool(ver_parse_error),
        "verifier_parse_error": ver_parse_error, "targets": targets, "policy_version": cfg.get("version"),
        "business_detected": False,
    }
    if violations:
        out["risk_level"] = "confirmed_violation"
        out["business_detected"] = True
        out["risk_sources"].append("unified_program")
        for v in violations:
            targets.append({"source": "program", "name": v.get("name"), "detail": v.get("detail")})
        for d in confirmed:
            targets.append({"source": "new_checklist_verifier", **d})
    if confirmed:
        out["risk_level"] = "confirmed_violation"
        out["business_detected"] = True
        if "new_checklist_verifier" not in out["risk_sources"]:
            out["risk_sources"].append("new_checklist_verifier")
        if not violations:
            for d in confirmed:
                targets.append({"source": "new_checklist_verifier", **d})
    if violations or confirmed:
        return out
    if ver_parse_error and cfg.get("verifier_parse_error_is_technical_trigger", True):
        out["risk_level"] = "unverifiable"
        out["risk_sources"].append("verifier_parse_error")
        return out
    critical = set(cfg.get("critical_unknown_constraints") or [])
    crit_unknowns = [u for u in (program.get("unknowns") or []) if u.get("name") in critical]
    if crit_unknowns:
        out["risk_level"] = "unverifiable"
        out["risk_sources"].append("program_unknown_constraint")
        out["targets"] = [{"source": "program_unknown", "name": u.get("name"), "detail": u.get("detail")} for u in crit_unknowns]
        return out
    if str(val.get("verdict") or "").lower() == "unknown" and val.get("unknowns") and not confirmed:
        out["risk_level"] = "unverifiable"
        out["risk_sources"].append("verifier_unknown_verdict")
    return out


# ------------------------------------------------------------------ restricted patch --------------------------------
def build_patch_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str], checklist: dict[str, Any] | None,
                       candidate_response: dict[str, Any], output_paths: list[str], risk: dict[str, Any]) -> str:
    c = public_contract(contract)
    cand_view = parsed_deliverable_for_prompt(candidate_response, output_paths)
    return (
        "You are fixing a candidate deliverable with ONE minimal restricted patch, NOT a full rewrite. "
        "FIRST check delivery scope using the public task/raw params/checklist: if the candidate contains records that public "
        "rules or parameters exclude (for example a scope parameter is false), prefer removing the out-of-scope record rather "
        "than patching its fields. THEN check decision/evidence, then format. Never modify unrelated records or stable IDs.\n\n"
        f"[Public task]\n{task_prompt.strip()}\n\n[Public contract]\n{json.dumps(c, ensure_ascii=False, sort_keys=True)}\n\n"
        f"[Verification checklist]\n{json.dumps(checklist or {'items': []}, ensure_ascii=False, sort_keys=True)[:6000]}\n\n"
        f"[Raw input files]\n{json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False)}\n\n"
        f"[Candidate response]\n{json.dumps({'status': candidate_response.get('status'), 'reason': candidate_response.get('reason'), 'outputs': cand_view.get('outputs')}, ensure_ascii=False, sort_keys=True)}\n\n"
        f"[Verified issues]\n{json.dumps({'program_violations': risk.get('program_violations'), 'verifier_discrepancies': risk.get('verifier_discrepancies')}, ensure_ascii=False)[:6000]}\n\n"
        "Allowed operations:\n"
        "- replace_field: replace one scalar/list-of-scalars field at target_path (e.g. 'runs[0].config_key'). Never change IDs.\n"
        "- remove_record: remove ONE record at list index target_path (e.g. 'array[0]') because public rules/params exclude it; "
        "require scope_proof where condition_field is a FIELD NAME INSIDE THE REMOVED RECORD (NOT the parameter name), "
        "condition_value is the exact value of that record field that triggers exclusion (e.g. condition_field='<record field>', "
        "condition_value='<record value>'), param_file, param_path, param_expected describe the public parameter in a raw input "
        "file that proves the exclusion, and rule_source ('task.md' or input filename) + rule_excerpt is copied verbatim from "
        "that source. Set scope_proof.condition_field to the record field, never to the parameter name.\n"
        "Do not propose insert_record (unsupported; use pending review instead).\n\n"
        "Return ONLY one compact JSON object:\n"
        '{"operation":"replace_field"|"remove_record","target_path":"...","old_value_summary":"...",'
        '"proposed_value":<value or null>,"reason":"...","source_ref":"...","source_excerpt":"...",'
        '"scope_proof":null|{"condition_field":"...","condition_value":...,"param_file":"...","param_path":"...",'
        '"param_expected":...,"rule_source":"task.md","rule_excerpt":"..."}}\n'
        "source_ref/source_excerpt must support the proposed change; target old value must match the candidate."
    )


def parse_patch_reply(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    text = _strip_fence(raw)
    try:
        parsed = json.loads(text, strict=False)
    except Exception:
        try:
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(text[start:end + 1], strict=False)
            else:
                raise ValueError("no_json_object")
        except Exception as exc:
            return None, f"invalid_json:{str(exc)[:120]}"
    if not isinstance(parsed, dict):
        return None, "not_object"
    op = str(parsed.get("operation") or "").strip()
    if op not in {"replace_field", "remove_record", "insert_record"}:
        return None, f"invalid_operation:{op}"
    for key in ("target_path", "old_value_summary", "reason", "source_ref", "source_excerpt"):
        if key not in parsed or (isinstance(parsed[key], str) and not parsed[key].strip()):
            return None, f"missing_field:{key}"
    patch = {
        "protocol": PATCH_PROTOCOL, "operation": op, "target_path": str(parsed["target_path"]).strip(),
        "old_value_summary": str(parsed["old_value_summary"]).strip()[:300],
        "proposed_value": parsed.get("proposed_value"), "reason": str(parsed["reason"]).strip()[:400],
        "source_ref": str(parsed["source_ref"]).strip()[:200], "source_excerpt": str(parsed["source_excerpt"]).strip()[:300],
        "scope_proof": parsed.get("scope_proof") if isinstance(parsed.get("scope_proof"), dict) else None,
    }
    patch["patch_sha256"] = _sha_text(json.dumps(patch, sort_keys=True, ensure_ascii=False))
    return patch, None


_PATH_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def _path_tokens(path: str) -> list[Any] | None:
    if not isinstance(path, str) or not path.strip():
        return None
    out = []
    pos = 0
    p = path.strip()
    while pos < len(p):
        ch = p[pos]
        if ch == ".":
            pos += 1
            continue
        m = _PATH_TOKEN.match(p, pos)
        if not m:
            return None
        out.append(m.group(1) if m.group(1) is not None else int(m.group(2)))
        pos = m.end()
    return out


def _set_path(obj: Any, tokens: list[Any], value: Any) -> bool:
    if not tokens:
        return False
    cur = obj
    for tok in tokens[:-1]:
        if isinstance(tok, int):
            if not isinstance(cur, list) or tok >= len(cur):
                return False
            cur = cur[tok]
        else:
            if not isinstance(cur, dict) or tok not in cur:
                return False
            cur = cur[tok]
    last = tokens[-1]
    if isinstance(last, int):
        if not isinstance(cur, list) or last >= len(cur):
            return False
        cur[last] = value
    else:
        if not isinstance(cur, dict):
            return False
        cur[last] = value
    return True


def _actual_deliverable(response: dict[str, Any], contract: dict[str, Any], output_paths: list[str]) -> tuple[Any, str | None]:
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    path = output_paths[0] if output_paths else (contract.get("output_paths") or [None])[0]
    if not path or path not in writes:
        return None, None
    raw = writes[path]
    if isinstance(raw, dict):
        return copy.deepcopy(raw), path
    if isinstance(raw, str):
        try:
            return json.loads(raw), path
        except Exception:
            return None, path
    return None, path


def _changed_paths(a: Any, b: Any, path: str = "") -> list[str]:
    out: list[str] = []
    if len(out) > 60:
        return out
    if type(a) is not type(b):
        if not _values_equal(a, b):
            out.append(path or "$")
        return out
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            p = f"{path}.{k}".strip(".")
            if k not in a or k not in b:
                out.append(p)
            else:
                out.extend(_changed_paths(a[k], b[k], p))
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}:len")
        for i in range(min(len(a), len(b))):
            out.extend(_changed_paths(a[i], b[i], f"{path}[{i}]"))
    elif not _values_equal(a, b):
        out.append(path or "$")
    return out


def _summary_matches(summary: str, actual: Any) -> bool:
    s = re.sub(r"\s+", " ", summary or "").strip().lower()
    if not s:
        return False
    if actual is None:
        return any(tok in s for tok in ("null", "none", "empty", "[]", "{}"))
    if isinstance(actual, (str, int, float, bool)):
        a = str(actual).strip().lower()
        return a in s or s in a or (isinstance(actual, float) and str(round(actual, 6)) in s)
    # containers: accept if any scalar leaf appears in summary or summary is substring of compact JSON
    vals = []

    def _walk(x: Any) -> None:
        if isinstance(x, dict):
            for v in x.values(): _walk(v)
        elif isinstance(x, list):
            for v in x: _walk(v)
        else:
            vals.append(str(x).strip().lower())
    _walk(actual)
    return any(v and len(v) >= 2 and v in s for v in vals) or re.sub(r"\s+", "", json.dumps(actual, ensure_ascii=False)).lower()[:40] in re.sub(r"\s+", "", s)


def _proof_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) and isinstance(b, str) and b.strip().lower() in {"true", "false"}:
        return a is (b.strip().lower() == "true")
    if isinstance(b, bool) and isinstance(a, str) and a.strip().lower() in {"true", "false"}:
        return b is (a.strip().lower() == "true")
    return _values_equal(a, b)


def _validate_scope_proof(proof: Any, *, removed: dict[str, Any], remaining: list[dict[str, Any]], inputs: dict[str, str], task_prompt: str) -> tuple[bool, str]:
    if not isinstance(proof, dict):
        return False, "scope_proof_missing"
    field = str(proof.get("condition_field") or proof.get("record_field") or proof.get("target_field") or "").strip()
    if not field or field not in removed:
        return False, "scope_condition_field_missing_in_removed_record"
    cond_val = proof.get("condition_value", proof.get("record_value"))
    if not _proof_equal(removed.get(field), cond_val):
        return False, "scope_removed_record_does_not_match_condition"
    pfile = str(proof.get("param_file") or "").strip()
    ppath = str(proof.get("param_path") or "").strip()
    if pfile not in inputs or not ppath:
        return False, "scope_param_file_or_path_missing"
    try:
        pdoc = json.loads(inputs[pfile])
    except Exception:
        return False, "scope_param_file_not_json"
    if not isinstance(pdoc, dict):
        return False, "scope_param_doc_not_object"
    found, actual = resolve_candidate_path(pdoc, ppath)
    if not found or not _proof_equal(actual, proof.get("param_expected")):
        return False, "scope_param_expected_mismatch"
    rsrc = str(proof.get("rule_source") or "task.md").strip()
    rex = str(proof.get("rule_excerpt") or "").strip()
    if len(rex) < 4:
        return False, "scope_rule_excerpt_missing"
    if rsrc not in inputs and rsrc != "task.md":
        return False, "scope_rule_source_invalid"
    src_text = task_prompt if rsrc == "task.md" else inputs.get(rsrc, "")
    if not _excerpt_found(rex, src_text):
        return False, "scope_rule_excerpt_not_found"
    # the exclusion must be complete for this condition: no remaining sibling still matches
    if any(isinstance(r, dict) and _values_equal(r.get(field), cond_val) for r in remaining):
        return False, "scope_removal_incomplete"
    return True, "scope_proof_verified"


def apply_restricted_patch(*, candidate_response: dict[str, Any], patch: dict[str, Any], contract: dict[str, Any],
                           inputs: dict[str, str], output_paths: list[str], task_prompt: str) -> dict[str, Any]:
    audit: dict[str, Any] = {"protocol": PATCH_PROTOCOL, "patch_sha256": patch.get("patch_sha256"), "operation": patch.get("operation"),
                             "target_path": patch.get("target_path"), "old_value_summary": patch.get("old_value_summary"),
                             "proposed_value": patch.get("proposed_value"), "applied": False, "status": "rejected",
                             "reason": None, "diff": None, "patched_response": None}
    if patch.get("operation") == "insert_record":
        audit["reason"] = "insert_record_not_supported_requires_independent_proof"
        return audit
    if not _source_grounded(str(patch.get("source_ref") or ""), inputs):
        audit["reason"] = "patch_source_ref_not_grounded"
        return audit
    src_txt = _source_text(str(patch.get("source_ref") or ""), inputs, task_prompt)
    if not _excerpt_found(str(patch.get("source_excerpt") or ""), src_txt):
        audit["reason"] = "patch_source_excerpt_not_found"
        return audit
    doc, path = _actual_deliverable(candidate_response, contract, output_paths)
    if not isinstance(doc, dict) or not path:
        audit["reason"] = "patch_no_parseable_deliverable"
        return audit
    tokens = _path_tokens(str(patch.get("target_path") or ""))
    if not tokens:
        audit["reason"] = "patch_invalid_target_path"
        return audit
    op = patch.get("operation")
    if op == "replace_field":
        found, old_val = resolve_candidate_path(doc, str(patch.get("target_path")))
        if not found:
            audit["reason"] = "patch_target_not_found"
            return audit
        audit["actual_old_value"] = old_val
        if not _summary_matches(str(patch.get("old_value_summary") or ""), old_val):
            audit["reason"] = "patch_old_value_summary_mismatch"
            return audit
        leaf = str(tokens[-1])
        if leaf.endswith("_id") or leaf == "id":
            audit["reason"] = "stable_id_change_forbidden"
            return audit
        new_val = patch.get("proposed_value")
        if isinstance(new_val, dict) or isinstance(old_val, dict):
            audit["reason"] = "patch_target_container_too_broad"
            return audit
        if isinstance(new_val, list) and not all(not isinstance(x, (dict, list)) for x in new_val):
            audit["reason"] = "patch_list_container_too_broad"
            return audit
        if _values_equal(old_val, new_val):
            audit["reason"] = "patch_no_effective_change"
            return audit
        patched = copy.deepcopy(doc)
        if not _set_path(patched, tokens, new_val):
            audit["reason"] = "patch_apply_failed"
            return audit
        changes = _changed_paths(doc, patched)
        target_canon = str(patch.get("target_path")).strip()
        unrelated = [c for c in changes if not (c == target_canon or c.startswith(target_canon + ".") or c.startswith(target_canon + "["))]
        if unrelated:
            audit["reason"] = f"unrelated_fields_changed:{unrelated[:4]}"
            return audit
        audit.update({"applied": True, "status": "applied", "diff": {"changed_paths": changes, "change_count": len(changes)}})
        patched_response = copy.deepcopy(candidate_response)
        writes = dict(patched_response.get("writes") or {})
        writes[path] = json.dumps(patched, ensure_ascii=False)
        patched_response["writes"] = writes
        audit["patched_response"] = patched_response
        return audit
    if op == "remove_record":
        if not tokens or not isinstance(tokens[-1], int):
            audit["reason"] = "remove_record_target_must_be_list_index"
            return audit
        idx = tokens[-1]
        parent_tokens = tokens[:-1]
        parent_found, parent = resolve_candidate_path(doc, ".".join(str(t) for t in parent_tokens)) if parent_tokens else (True, doc)
        if not parent_found or not isinstance(parent, list) or idx >= len(parent) or not isinstance(parent[idx], dict):
            audit["reason"] = "remove_record_target_not_found"
            return audit
        removed = parent[idx]
        audit["actual_old_value"] = removed
        if not _summary_matches(str(patch.get("old_value_summary") or ""), removed):
            audit["reason"] = "patch_old_value_summary_mismatch"
            return audit
        remaining = [r for i, r in enumerate(parent) if i != idx]
        ok, why = _validate_scope_proof(patch.get("scope_proof"), removed=removed, remaining=remaining, inputs=inputs, task_prompt=task_prompt)
        audit["scope_proof_check"] = {"ok": ok, "reason": why}
        if not ok:
            audit["reason"] = f"scope_proof_invalid:{why}"
            return audit
        patched = copy.deepcopy(doc)
        target_parent_found, target_parent = resolve_candidate_path(patched, ".".join(str(t) for t in parent_tokens)) if parent_tokens else (True, patched)
        if not target_parent_found or not isinstance(target_parent, list):
            audit["reason"] = "patch_apply_failed"
            return audit
        del target_parent[idx]
        # stable IDs of remaining records must be unchanged; removed IDs must not stay referenced elsewhere
        removed_ids = [str(v) for k, v in removed.items() if isinstance(k, str) and (k.endswith("_id") or k == "id") and v not in (None, "")]
        rest_text = json.dumps(patched, ensure_ascii=False)
        if any(rid in rest_text for rid in removed_ids):
            audit["reason"] = "removed_record_id_still_referenced_elsewhere"
            return audit
        # only the target list may change; all other top-level keys identical
        for k in set(doc) | set(patched):
            if parent_tokens and k == parent_tokens[0]:
                continue
            if not _values_equal(doc.get(k), patched.get(k)):
                audit["reason"] = f"unrelated_top_level_changed:{k}"
                return audit
        if len(patched.get(parent_tokens[0])) != len(parent) - 1:
            audit["reason"] = "patch_apply_failed"
            return audit
        audit.update({"applied": True, "status": "applied", "diff": {"removed_index": idx, "removed_id_values": removed_ids, "change_count": 1}})
        patched_response = copy.deepcopy(candidate_response)
        writes = dict(patched_response.get("writes") or {})
        writes[path] = json.dumps(patched, ensure_ascii=False)
        patched_response["writes"] = writes
        audit["patched_response"] = patched_response
        return audit
    audit["reason"] = f"unsupported_operation:{op}"
    return audit


# ------------------------------------------------------------------ orchestration -----------------------------------
def _make_result(*, original, final, route, decision_label, engineering_status, program_initial, verifier_initial, critic_initial,
                 risk_initial, patch_audit, patched_response, program_patched, verifier_patched, critic_patched, risk_patched,
                 program_teacher, verifier_teacher, critic_teacher, risk_teacher, teacher_response,
                 call_records, trace, pending_reason, checklist, output_paths) -> dict[str, Any]:
    call_ids = []
    for c in call_records:
        if isinstance(c, dict) and c.get("call_id"):
            call_ids.append(str(c["call_id"]))
    call_ids = list(dict.fromkeys(call_ids))
    decision_record = {
        "route": route, "decision_label": decision_label, "engineering_status": engineering_status,
        "risk_policy_version": RISK_POLICY_VERSION, "verifier_prompt_version": VERIFIER_PROMPT_VERSION,
        "critic_prompt_version": CRITIC_PROMPT_VERSION, "patch_prompt_version": PATCH_PROMPT_VERSION,
        "checklist_sha256": (checklist or {}).get("checklist_sha256"),
        "initial_risk": risk_initial,
        "initial_program": program_initial,
        "initial_verifier": {k: v for k, v in (verifier_initial or {}).items() if k not in {"parsed"}} if isinstance(verifier_initial, dict) else None,
        "initial_critic": critic_initial,
        "patch": {k: v for k, v in (patch_audit or {}).items() if k != "patched_response"} if patch_audit else None,
        "patched_risk": risk_patched,
        "patched_program": program_patched,
        "patched_verifier": {k: v for k, v in (verifier_patched or {}).items() if k not in {"parsed"}} if isinstance(verifier_patched, dict) else None,
        "patched_critic": critic_patched,
        "teacher": {"risk": risk_teacher, "program": program_teacher,
                    "verifier": {k: v for k, v in (verifier_teacher or {}).items() if k not in {"parsed"}} if isinstance(verifier_teacher, dict) else None,
                    "critic": critic_teacher} if teacher_response is not None else None,
        "pending_reason": pending_reason, "call_ids": call_ids,
        "phases": [{"phase": p.get("phase"), "decision": p.get("decision"), "risk_level": (p.get("risk") or {}).get("risk_level"),
                    "risk_sources": (p.get("risk") or {}).get("risk_sources"),
                    "program_valid": (p.get("program") or {}).get("valid"),
                    "verifier_confirmed": len((p.get("critic") or {}).get("confirmed") or ((p.get("verifier") or {}).get("validated") or {}).get("confirmed") or []),
                    "technical_trigger": (p.get("risk") or {}).get("technical_trigger")} for p in trace],
    }
    return {
        "route": route, "decision_label": decision_label, "engineering_status": engineering_status,
        "original_response": original, "final_response": final,
        "program_initial": program_initial, "verifier_initial": verifier_initial, "critic_initial": critic_initial, "risk_initial": risk_initial,
        "patch_audit": {k: v for k, v in (patch_audit or {}).items() if k != "patched_response"} if patch_audit else None,
        "patched_response": patched_response, "program_patched": program_patched, "verifier_patched": verifier_patched,
        "critic_patched": critic_patched, "risk_patched": risk_patched,
        "teacher_response": teacher_response, "program_teacher": program_teacher, "verifier_teacher": verifier_teacher,
        "critic_teacher": critic_teacher, "risk_teacher": risk_teacher,
        "pending_review": route == "pending_review", "pending_reason": pending_reason,
        "repair_attempted": bool(patch_audit is not None), "patch_applied": bool(patch_audit and patch_audit.get("applied")),
        "teacher_used": bool(teacher_response is not None), "teacher_escalated": bool(teacher_response is not None),
        "checklist": checklist, "call_records": call_records, "call_ids": call_ids, "decision_record": decision_record,
        "diff": _build_diffs(original, final, patched_response, teacher_response, output_paths),
    }


def _build_diffs(original, final, patched, teacher, output_paths) -> list[dict[str, Any]]:
    diffs = []
    if patched is not None:
        d = _diff_summary(original, patched, output_paths)
        diffs.append({"stage": "patch", **d})
    if teacher is not None:
        base = patched if patched is not None else original
        d = _diff_summary(base, teacher, output_paths)
        diffs.append({"stage": "teacher", **d})
    return diffs


def run_checklist_review_m443(*, candidate_response: dict[str, Any], request: dict[str, Any], checklist: dict[str, Any] | None,
                              policy: dict[str, Any] | None, runtimes: dict[str, Callable[..., Any]],
                              budget: dict[str, Any] | None = None, policy_config: dict[str, Any] | None = None,
                              candidate_label: str = "candidate") -> dict[str, Any]:
    cfg = dict(RISK_POLICY if policy_config is None else policy_config)
    b = {
        "max_patches": int(cfg.get("max_patch_attempts_per_candidate", 1)),
        "max_teachers": int(cfg.get("max_teacher_takeovers_per_candidate", 1)),
        "max_verifications": int(cfg.get("max_verifier_calls_per_candidate", 8)),
    }
    if budget:
        b.update({k: v for k, v in budget.items() if v is not None})
    contract = dict(request.get("contract") or {})
    inputs = dict(request.get("inputs") or {})
    output_paths = list(request.get("output_paths") or contract.get("output_paths") or [])
    task_prompt = str(request.get("prompt") or "")
    public_request = {"prompt": task_prompt, "inputs": inputs, "contract": contract, "output_paths": output_paths}
    checklist_ids = {it["id"] for it in (checklist or {}).get("items", []) if isinstance(it, dict) and it.get("id")}
    call_records: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    verifier_calls = 0

    def _verify_and_critic(cand: dict[str, Any], stage: str, program: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        nonlocal verifier_calls
        verifier_calls += 1
        prompt = build_checklist_verifier_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs, checklist=checklist,
                                                 candidate_response=cand, output_paths=output_paths)
        if not runtimes.get("verify_fn") or verifier_calls > int(b["max_verifications"]):
            return ({"stage": stage, "prompt_sha256": _sha_text(prompt), "parse_error": "verifier_budget_or_runtime_missing",
                     "validated": None, "model": None, "call_id": None, "raw_excerpt": ""}, None, program)
        res = runtimes["verify_fn"](prompt, {"stage": stage, "candidate_label": candidate_label})
        raw = str(res.get("raw") or "")
        meta = res.get("call_meta") or {}
        if meta:
            call_records.append({**meta, "_role_override": "verify"})
        parsed, err = parse_m443_verifier_reply(raw)
        if parsed is None:
            return ({"stage": stage, "verifier_prompt_version": VERIFIER_PROMPT_VERSION, "prompt_sha256": _sha_text(prompt),
                     "raw_sha256": _sha_text(raw), "raw_excerpt": raw[:1200], "parse_error": err, "parsed": None,
                     "validated": None, "model": meta.get("model"), "call_id": meta.get("call_id")}, None, program)
        validated = validate_m443_findings(parsed, candidate_response=cand, contract=contract, inputs=inputs, output_paths=output_paths,
                                           task_prompt=task_prompt, program_verified_paths=program.get("verified_numeric_paths") or [],
                                           checklist_ids=checklist_ids)
        ver = {"stage": stage, "verifier_prompt_version": VERIFIER_PROMPT_VERSION, "prompt_sha256": _sha_text(prompt),
               "raw_sha256": _sha_text(raw), "raw_excerpt": raw[:1200], "parse_error": None, "parsed": parsed,
               "validated": validated, "model": meta.get("model"), "call_id": meta.get("call_id")}
        critic = None
        confirmed = list(validated.get("confirmed") or [])
        if confirmed and runtimes.get("verify_fn"):
            verifier_calls += 1
            if verifier_calls <= int(b["max_verifications"]):
                cprompt = build_m443_critic_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs,
                                                   candidate_response=cand, output_paths=output_paths, findings=confirmed)
                cres = runtimes["verify_fn"](cprompt, {"stage": f"critic_{stage}", "candidate_label": candidate_label})
                craw = str(cres.get("raw") or "")
                cmeta = cres.get("call_meta") or {}
                if cmeta:
                    call_records.append({**cmeta, "_role_override": "critic"})
                critic = apply_m443_critic(findings=confirmed, raw=craw, candidate_response=cand, contract=contract, inputs=inputs,
                                           output_paths=output_paths, task_prompt=task_prompt)
                critic.update({"prompt_sha256": _sha_text(cprompt), "raw_sha256": _sha_text(craw), "raw_excerpt": craw[:800],
                               "model": cmeta.get("model"), "call_id": cmeta.get("call_id")})
            else:
                critic = {"critic_parse_error": "critic_budget_exhausted", "confirmed": confirmed, "rejected_valid": [],
                          "rejected_invalid": [], "decisions": {}}
        return ver, critic, program

    # ---------- initial: program -> new checklist verifier -> counter-evidence critic ----------
    prog0 = unified_validate_response(response=candidate_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
    ver0, critic0, _ = _verify_and_critic(candidate_response, "initial", prog0)
    risk0 = decide_risk_m443(program=prog0, verifier=ver0, critic=critic0, policy_config=cfg)
    trace.append({"phase": "initial", "program": prog0, "verifier": ver0, "critic": critic0, "risk": risk0,
                  "decision": "auto_deliver" if risk0["risk_level"] == "none" else "review"})
    explicit_review = bool(request.get("user_review_required") or contract.get("user_review_required"))
    eng_base = {"attempted": False, "host_revalidation_passed": False, "rolled_back": False, "pending_review": False}
    if risk0["risk_level"] == "none":
        if explicit_review:
            return _make_result(original=candidate_response, final=candidate_response, route="pending_review", decision_label="approval_required",
                                engineering_status={**eng_base, "pending_review": True, "status": "pending_review"},
                                program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                                patch_audit=None, patched_response=None, program_patched=None, verifier_patched=None, critic_patched=None,
                                risk_patched=None, program_teacher=None, verifier_teacher=None, critic_teacher=None, risk_teacher=None,
                                teacher_response=None, call_records=call_records, trace=trace, pending_reason="explicit_user_review_required",
                                checklist=checklist, output_paths=output_paths)
        return _make_result(original=candidate_response, final=candidate_response, route="auto_deliver", decision_label="no_risk_detected",
                            engineering_status={**eng_base, "status": "auto_delivered"},
                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                            patch_audit=None, patched_response=None, program_patched=None, verifier_patched=None, critic_patched=None,
                            risk_patched=None, program_teacher=None, verifier_teacher=None, critic_teacher=None, risk_teacher=None,
                            teacher_response=None, call_records=call_records, trace=trace, pending_reason=None,
                            checklist=checklist, output_paths=output_paths)

    # ---------- restricted local patch (at most one attempt) ----------
    patch_audit = None
    patched_response = None
    prog1 = ver1 = critic1 = risk1 = None
    final_after_patch = candidate_response
    risk_for_teacher = risk0
    if risk0["risk_level"] == "confirmed_violation" and int(b["max_patches"]) > 0 and runtimes.get("patch_fn") and risk0.get("targets"):
        eng_base["attempted"] = True
        pprompt = build_patch_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs, checklist=checklist,
                                     candidate_response=candidate_response, output_paths=output_paths, risk=risk0)
        pres = runtimes["patch_fn"](pprompt, {"stage": "patch", "candidate_label": candidate_label})
        praw = str(pres.get("raw") or "")
        pmeta = pres.get("call_meta") or {}
        if pmeta:
            call_records.append({**pmeta, "_role_override": "patch"})
        patch, perr = parse_patch_reply(praw)
        if patch is None:
            patch_audit = {"status": "rejected", "applied": False, "reason": f"patch_parse_error:{perr}",
                           "patch_prompt_sha256": _sha_text(pprompt), "raw_excerpt": praw[:600], "call_id": pmeta.get("call_id")}
            trace.append({"phase": "patch", "decision": "patch_rejected_parse", "status": patch_audit})
        else:
            apply_res = apply_restricted_patch(candidate_response=candidate_response, patch=patch, contract=contract, inputs=inputs,
                                               output_paths=output_paths, task_prompt=task_prompt)
            patch_audit = {**apply_res, "patch_prompt_sha256": _sha_text(pprompt), "raw_excerpt": praw[:600], "call_id": pmeta.get("call_id"),
                           "target_path": patch.get("target_path"), "operation": patch.get("operation"),
                           "old_value_summary": patch.get("old_value_summary"), "proposed_value": patch.get("proposed_value"),
                           "reason_text": patch.get("reason"), "source_ref": patch.get("source_ref"),
                           "source_excerpt": patch.get("source_excerpt"), "scope_proof": patch.get("scope_proof")}
            if not apply_res.get("applied"):
                patch_audit["status"] = "rejected"
                trace.append({"phase": "patch", "decision": "patch_rejected_host", "reason": apply_res.get("reason"), "status": patch_audit["status"]})
            else:
                patched_response = apply_res.get("patched_response")
                prog1 = unified_validate_response(response=patched_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
                ver1, critic1, _ = _verify_and_critic(patched_response, "post_patch", prog1)
                risk1 = decide_risk_m443(program=prog1, verifier=ver1, critic=critic1, policy_config=cfg)
                patch_ok = risk1["risk_level"] == "none" and prog1.get("valid") is True
                if patch_ok:
                    patch_audit["status"] = "revalidation_passed"
                    trace.append({"phase": "post_patch", "program": prog1, "verifier": ver1, "critic": critic1, "risk": risk1, "decision": "patch_accepted"})
                    if explicit_review:
                        return _make_result(original=candidate_response, final=patched_response, route="pending_review", decision_label="approval_required",
                                            engineering_status={**eng_base, "host_revalidation_passed": True, "pending_review": True, "status": "pending_review"},
                                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                                            patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                                            critic_patched=critic1, risk_patched=risk1, program_teacher=None, verifier_teacher=None,
                                            critic_teacher=None, risk_teacher=None, teacher_response=None, call_records=call_records,
                                            trace=trace, pending_reason="explicit_user_review_required", checklist=checklist, output_paths=output_paths)
                    return _make_result(original=candidate_response, final=patched_response, route="patched", decision_label="patch_host_revalidation_passed",
                                        engineering_status={**eng_base, "host_revalidation_passed": True, "status": "host_revalidation_passed"},
                                        program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                                        patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                                        critic_patched=critic1, risk_patched=risk1, program_teacher=None, verifier_teacher=None,
                                        critic_teacher=None, risk_teacher=None, teacher_response=None, call_records=call_records,
                                        trace=trace, pending_reason=None, checklist=checklist, output_paths=output_paths)
                # rollback: keep original, retain diff, block dangerous write
                patch_audit["status"] = "rolled_back"
                patch_audit["rollback_reason"] = {"program_valid": prog1.get("valid"), "risk_level": risk1["risk_level"],
                                                  "risk_sources": risk1.get("risk_sources")}
                eng_base["rolled_back"] = True
                trace.append({"phase": "post_patch", "program": prog1, "verifier": ver1, "critic": critic1, "risk": risk1,
                              "decision": "patch_rolled_back"})
                final_after_patch = candidate_response
                risk_for_teacher = risk0
        if patch_audit is not None:
            patch_audit.pop("patched_response", None)

    # ---------- at most one Teacher takeover if risk remains ----------
    teacher_response = None
    prog_t = ver_t = critic_t = risk_t = None
    allowed, blocked = check_teacher_permission(request, policy)
    if not allowed:
        return _make_result(original=candidate_response, final=final_after_patch, route="pending_review", decision_label="teacher_blocked_permission",
                            engineering_status={**eng_base, "pending_review": True, "status": "pending_review"},
                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                            patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                            critic_patched=critic1, risk_patched=risk1, program_teacher=None, verifier_teacher=None, critic_teacher=None,
                            risk_teacher=None, teacher_response=None, call_records=call_records, trace=trace,
                            pending_reason=blocked or "teacher_sharing_not_permitted", checklist=checklist, output_paths=output_paths)
    if not runtimes.get("teacher_fn"):
        return _make_result(original=candidate_response, final=final_after_patch, route="pending_review", decision_label="teacher_not_configured",
                            engineering_status={**eng_base, "pending_review": True, "status": "pending_review"},
                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                            patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                            critic_patched=critic1, risk_patched=risk1, program_teacher=None, verifier_teacher=None, critic_teacher=None,
                            risk_teacher=None, teacher_response=None, call_records=call_records, trace=trace,
                            pending_reason="teacher_not_configured", checklist=checklist, output_paths=output_paths)
    if int(b["max_teachers"]) <= 0:
        return _make_result(original=candidate_response, final=final_after_patch, route="pending_review", decision_label="teacher_budget_exhausted",
                            engineering_status={**eng_base, "pending_review": True, "status": "pending_review"},
                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                            patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                            critic_patched=critic1, risk_patched=risk1, program_teacher=None, verifier_teacher=None, critic_teacher=None,
                            risk_teacher=None, teacher_response=None, call_records=call_records, trace=trace,
                            pending_reason="teacher_budget_exhausted", checklist=checklist, output_paths=output_paths)
    section = build_teacher_section(evidence={"parsed": {"checklist": checklist}}, risk=risk_for_teacher,
                                    program_result=prog0, verifier_result=ver0)
    if checklist:
        section += "\n\nChecklist:\n" + json.dumps(checklist, ensure_ascii=False)[:4000]
    if patch_audit is not None:
        section += "\n\nRestricted patch attempt (rolled back/rejected):\n" + json.dumps(patch_audit, ensure_ascii=False)[:2500]
    t_out = runtimes["teacher_fn"](public_request, section, {"stage": "teacher", "candidate_label": candidate_label})
    teacher_response = t_out.get("response") or {"status": "error", "reason": "teacher_no_response", "writes": {}}
    for c in t_out.get("call_records") or []:
        call_records.append({**c, "_role_override": "teacher"})
    prog_t = unified_validate_response(response=teacher_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
    ver_t, critic_t, _ = _verify_and_critic(teacher_response, "post_teacher", prog_t)
    risk_t = decide_risk_m443(program=prog_t, verifier=ver_t, critic=critic_t, policy_config=cfg)
    trace.append({"phase": "post_teacher", "program": prog_t, "verifier": ver_t, "critic": critic_t, "risk": risk_t,
                  "decision": "teacher_resolved" if (risk_t["risk_level"] == "none" and not explicit_review) else "pending_review"})
    if risk_t["risk_level"] == "none" and not explicit_review:
        return _make_result(original=candidate_response, final=teacher_response, route="teacher_resolved", decision_label="teacher_resolved",
                            engineering_status={**eng_base, "status": "teacher_resolved"},
                            program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                            patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                            critic_patched=critic1, risk_patched=risk1, program_teacher=prog_t, verifier_teacher=ver_t,
                            critic_teacher=critic_t, risk_teacher=risk_t, teacher_response=teacher_response, call_records=call_records,
                            trace=trace, pending_reason=None, checklist=checklist, output_paths=output_paths)
    pending_reason = "explicit_user_review_required" if (risk_t["risk_level"] == "none" and explicit_review) else f"unresolved_after_teacher:{risk_t['risk_level']}"
    return _make_result(original=candidate_response, final=teacher_response, route="pending_review", decision_label="pending_review",
                        engineering_status={**eng_base, "pending_review": True, "status": "pending_review"},
                        program_initial=prog0, verifier_initial=ver0, critic_initial=critic0, risk_initial=risk0,
                        patch_audit=patch_audit, patched_response=patched_response, program_patched=prog1, verifier_patched=ver1,
                        critic_patched=critic1, risk_patched=risk1, program_teacher=prog_t, verifier_teacher=ver_t,
                        critic_teacher=critic_t, risk_teacher=risk_t, teacher_response=teacher_response, call_records=call_records,
                        trace=trace, pending_reason=pending_reason, checklist=checklist, output_paths=output_paths)


__all__ = [
    "CHECKLIST_PROMPT_VERSION", "VERIFIER_PROMPT_VERSION", "CRITIC_PROMPT_VERSION", "PATCH_PROMPT_VERSION",
    "RISK_POLICY_VERSION", "PATCH_PROTOCOL", "RISK_POLICY", "build_checklist_prompt", "parse_checklist_reply",
    "build_checklist_verifier_prompt", "parse_m443_verifier_reply", "validate_m443_findings",
    "build_m443_critic_prompt", "parse_m443_critic_reply", "apply_m443_critic", "decide_risk_m443",
    "build_patch_prompt", "parse_patch_reply", "apply_restricted_patch", "run_checklist_review_m443",
]
