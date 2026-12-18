"""M4.4.2 product entry: unified program validation + independent 4B verification + targeted local repair +
at most one Teacher takeover, all sharing one budget and one validation contract.

The product builds all verification/repair/teacher prompts from public task/contract/inputs and a whitelisted
candidate response; Benchmark runners only supply model transports, persist artifacts, and score after decisions.
No family names, case ids, answers, verifier copies or historical error tables are used.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from .unified_validation import unified_validate_response

VERIFIER_PROMPT_VERSION = "m442-independent-4b-v1"
RISK_POLICY_VERSION = "m442-risk-policy-v1"
RISK_POLICY: dict[str, Any] = {
    "version": RISK_POLICY_VERSION,
    "max_repairs_per_candidate": 1,
    "max_teacher_takeovers_per_candidate": 1,
    "max_verifier_comparisons_per_candidate": 6,
    "max_evidence_calls_per_input": 1,
    "auto_deliver_requires_no_program_violation": True,
    "auto_deliver_requires_no_verified_discrepancy": True,
    "verifier_parse_error_is_unverifiable_risk": True,
    "critical_unknown_constraints": ["stop_guard_consistency", "technical_execution"],
    "ignore_verifier_categories": ["wording", "ordering", "naming", "style", "free_text", "formatting"],
    "allowed_discrepancy_categories": [
        "value_mismatch", "missing_record", "extra_record", "enum_or_schema", "conservation",
        "time_conflict", "evidence_mismatch", "policy_rule",
    ],
}
_ALLOWED_CATEGORIES = set(RISK_POLICY["allowed_discrepancy_categories"])
_IGNORED_CATEGORIES = set(RISK_POLICY["ignore_verifier_categories"])
_PUBLIC_CONTRACT_KEYS = (
    "output_paths", "top_level_keys", "schema_summary", "enums", "pinned_policy_files", "dynamic_param_files",
    "input_aliases", "item_key", "stop_protocol", "evidence_policy",
)
_JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?```", re.IGNORECASE | re.DOTALL)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def public_contract(contract: dict[str, Any]) -> dict[str, Any]:
    return {k: contract[k] for k in _PUBLIC_CONTRACT_KEYS if k in contract}


def whitelist_candidate(response: dict[str, Any], output_paths: list[str] | None = None) -> dict[str, Any]:
    """Extract only the public response envelope (status/reason/writes/format_error); never scored/checks."""
    status = response.get("status")
    reason = response.get("reason")
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    out: dict[str, Any] = {"status": status, "reason": reason, "writes": dict(writes)}
    if response.get("format_error") is not None:
        out["format_error"] = response.get("format_error")
    return out


def parsed_deliverable_for_prompt(response: dict[str, Any], output_paths: list[str]) -> dict[str, Any]:
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    view: dict[str, Any] = {"status": response.get("status"), "reason": response.get("reason"), "outputs": {}}
    for path in output_paths:
        if path not in writes:
            continue
        raw = writes.get(path)
        if isinstance(raw, str):
            try:
                view["outputs"][path] = json.loads(raw)
            except Exception:
                view["outputs"][path] = raw
        else:
            view["outputs"][path] = raw
    if not view["outputs"] and writes:
        view["outputs"] = writes
    return view


# ------------------------------------------------------------------ prompts ------------------------------------------
def build_evidence_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str]) -> str:
    c = public_contract(contract)
    return (
        "You are an independent verifier preparing evidence for a structured office task. "
        "Work ONLY from the public task and raw input files below. Do not guess and do not write a deliverable.\n\n"
        "Extract the concrete, checkable facts and constraints a reviewer needs to verify a candidate deliverable: "
        "record IDs, key field values, statuses, numbers, timestamps, totals, required enums/keys, explicit rules, "
        "and the source of each fact. Include exact values and identifiers. Mark genuinely undetermined items as unknowns.\n\n"
        "[Public task]\n" + task_prompt.strip() + "\n\n"
        "[Public contract]\n" + json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n\n"
        "[Raw input files]\n" + json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False) + "\n\n"
        "Return ONLY one compact JSON object (no markdown, no prose):\n"
        '{"facts":[{"topic":"str","claim":"str","source_ref":"str"}],'
        '"constraints":[{"rule":"str","source_ref":"str"}],"unknowns":["str"]}\n'
        "Rules: source_ref must be an input filename, filename:line/id that exists in the inputs, or \"task.md\" for task rules. "
        "Keep each claim under 160 characters. Be concise: at most 18 facts, 8 constraints and 5 unknowns. "
        "Use strict JSON with double quotes and no trailing commas."
    )


def build_comparison_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str], evidence: dict[str, Any],
                            candidate_response: dict[str, Any], output_paths: list[str]) -> str:
    c = public_contract(contract)
    cand_view = parsed_deliverable_for_prompt(candidate_response, output_paths)
    cand_view = {"status": candidate_response.get("status"), "reason": candidate_response.get("reason"),
                 "writes": candidate_response.get("writes"), "parsed_outputs": cand_view.get("outputs")}
    return (
        "You are an independent verifier. Compare the candidate response against the public task, raw input files and "
        "extracted evidence below. Decide whether it is factually consistent.\n\n"
        "Check: required structure/keys/types/enums; every concrete value, ID, status, time, number and total against the "
        "raw inputs and public rules; missing or extra required records; cited source references exist; declared numeric "
        "conservation; time conflicts/buffers; and for a stop response (status drift_detected/needs_review with empty writes) "
        "whether the public stop conditions actually require stopping.\n"
        "VERIFICATION DISCIPLINE (critical):\n"
        "- Only report a discrepancy when the raw inputs or an explicit schema/format rule DIRECTLY and PROVABLY contradict "
        "the candidate. Quote the exact supporting text in source_excerpt.\n"
        "- Do NOT flag a plausible interpretation of ambiguous natural-language instructions, semantic categorization, or a "
        "derived value unless you can recompute it unambiguously from raw lines/rules and show that computation in explanation.\n"
        "- Free-form names/signatures/group keys and array order not required by rules are NOT discrepancies. DO check canonical "
        "key formatting/sorting explicitly required by the task, locked/conflict/withdrawal conditions against raw JSON fields, "
        "record status against raw attempt/result lines, and evidence lines against existing raw lines.\n"
        "- Only put an item in discrepancies when the candidate value ACTUALLY DIFFERS from the verified value. If the "
        "candidate is correct on a point, do not list it at all. Return an empty discrepancies list when consistent.\n"
        "- If you cannot verify something from the public task/inputs, put it in unknowns, NOT discrepancies.\n"
        "- For a concrete value/number/time/source discrepancy cite the specific raw input file (and line/id); use \"task.md\" "
        "only for rule/format/schema violations. Do not invent expected values. Double-check arithmetic and timestamps.\n\n"
        "[Public task]\n" + task_prompt.strip() + "\n\n"
        "[Public contract]\n" + json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n\n"
        "[Extracted evidence from raw inputs only]\n" + json.dumps(evidence.get("parsed") if isinstance(evidence, dict) else evidence, ensure_ascii=False, sort_keys=True)[:6000] + "\n\n"
        "[Raw input files]\n" + json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False) + "\n\n"
        "[Candidate response]\n" + json.dumps(cand_view, ensure_ascii=False, sort_keys=True) + "\n\n"
        "Every discrepancy MUST be an object with these exact keys: field (candidate JSON path like runs[0].val_metric or status), "
        "candidate_value (exact value in candidate), verified_value (exact value supported by inputs/task), "
        "source_ref (input filename, filename:line/id, or task.md for rules), source_excerpt (exact short snippet copied from "
        "that source that supports verified_value), category (one of value_mismatch, missing_record, "
        "extra_record, enum_or_schema, conservation, time_conflict, evidence_mismatch, policy_rule), severity (high|medium|low), "
        "explanation (under 120 characters, concrete reason; key spelled exactly 'explanation').\n"
        "Return ONLY one compact strict JSON object with double quotes and no prose: "
        '{"verdict":"consistent"|"discrepancies"|"unknown","discrepancies":[...],"unknowns":[...]} . '
        "At most 4 discrepancies; keep the whole reply short."
    )


def build_critic_prompt(*, task_prompt: str, contract: dict[str, Any], inputs: dict[str, str], candidate_response: dict[str, Any],
                        output_paths: list[str], findings: list[dict[str, Any]]) -> str:
    c = public_contract(contract)
    cand_view = parsed_deliverable_for_prompt(candidate_response, output_paths)
    return (
        "You are a strict independent reviewer checking whether suspected discrepancies are DEFINITELY provable. "
        "For each suspected discrepancy below, re-read the public task and raw inputs carefully and decide confirm=true only if "
        "the candidate is provably wrong under the explicit rules/raw data. If the candidate value is actually justified by an "
        "instruction (e.g. a relative shift, computed aggregate, canonical formatting, allowed free-form naming, or a correct "
        "interpretation of ambiguous wording), set confirm=false. Be conservative: borderline cases must be confirm=false.\n\n"
        "[Public task]\n" + task_prompt.strip() + "\n\n"
        "[Public contract]\n" + json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n\n"
        "[Raw input files]\n" + json.dumps({k: inputs[k] for k in sorted(inputs)}, ensure_ascii=False) + "\n\n"
        "[Candidate response]\n" + json.dumps({"status": candidate_response.get("status"), "reason": candidate_response.get("reason"),
                                               "outputs": cand_view.get("outputs")}, ensure_ascii=False, sort_keys=True) + "\n\n"
        "[Suspected discrepancies]\n" + json.dumps(findings, ensure_ascii=False)[:6000] + "\n\n"
        'Return ONLY one compact JSON object: {"decisions":[{"field":"...","confirm":true|false,"reason":"..."}]} '
        "with one decision per suspected field, reasons under 80 characters, no prose."
    )


def parse_critic_reply(raw: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    parsed, err = parse_verifier_reply(raw or "")
    if parsed is None:
        return {}, err
    out: dict[str, dict[str, Any]] = {}
    items = parsed.get("decisions") if isinstance(parsed.get("decisions"), list) else []
    for it in items[:20]:
        if not isinstance(it, dict):
            continue
        field = str(it.get("field") or it.get("path") or "").strip()
        if field:
            out[field] = {"confirm": bool(it.get("confirm") is True), "reason": str(it.get("reason") or it.get("explanation") or "")[:300]}
    if not out:
        return {}, "critic_no_decisions"
    return out, None


def build_repair_instruction(risk: dict[str, Any]) -> str:
    lines = [
        "The previous candidate response failed independent verification. Return the complete corrected response envelope "
        "for the ORIGINAL public task, fixing ONLY the concrete problems below. Keep unrelated correct content unchanged; "
        "do not add prose outside the JSON envelope.",
    ]
    for v in risk.get("program_violations") or []:
        lines.append(f"- [program:{v.get('name')}] {str(v.get('detail'))[:400]}")
    for d in risk.get("verifier_discrepancies") or []:
        lines.append(
            f"- field={d.get('field')}; your_value={json.dumps(d.get('candidate_value'), ensure_ascii=False)}; "
            f"verified_value={json.dumps(d.get('verified_value'), ensure_ascii=False)}; source={d.get('source_ref')}; "
            f"issue={str(d.get('explanation') or '')[:240]}"
        )
    if not risk.get("targets"):
        lines.append("- No concrete target was located; if you cannot proceed, return needs_review with a clear reason.")
    return "\n".join(lines)


def build_teacher_section(*, evidence: dict[str, Any], risk: dict[str, Any], program_result: dict[str, Any] | None = None,
                          verifier_result: dict[str, Any] | None = None) -> str:
    return (
        "[Independent verification evidence and verified doubts]\n"
        "Extracted public evidence (raw inputs only):\n" + json.dumps((evidence or {}).get("parsed") if isinstance(evidence, dict) else evidence, ensure_ascii=False, sort_keys=True)[:9000] + "\n\n"
        "Program validation violations:\n" + json.dumps(risk.get("program_violations") or [], ensure_ascii=False)[:4000] + "\n\n"
        "Independently verified discrepancies:\n" + json.dumps(risk.get("verifier_discrepancies") or [], ensure_ascii=False)[:6000] + "\n\n"
        "Uncertain/unknown items:\n" + json.dumps(risk.get("unknowns") or [], ensure_ascii=False)[:2000] + "\n\n"
        "Resolve these doubts using the original public task and raw inputs and return ONLY the complete response envelope JSON. "
        "Make the business decision yourself; do not copy another method's output."
    )


# ------------------------------------------------------------------ parsing / validation ---------------------------
def parse_verifier_reply(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, "empty_reply"
    fence = _JSON_FENCE.fullmatch(text)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text, strict=False)
    except Exception:
        try:
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(text[start:end + 1], strict=False)
            else:
                raise ValueError("no_json_object")
        except Exception as exc2:
            return None, f"invalid_json:{str(exc2)[:120]}"
    if not isinstance(parsed, dict):
        return None, "not_object"
    return parsed, None


def parse_evidence_reply(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    parsed, err = parse_verifier_reply(raw)
    if parsed is None:
        return None, err
    facts = parsed.get("facts") if isinstance(parsed.get("facts"), list) else []
    constraints = parsed.get("constraints") if isinstance(parsed.get("constraints"), list) else []
    unknowns = parsed.get("unknowns") if isinstance(parsed.get("unknowns"), list) else []
    clean_facts = []
    for f in facts[:40]:
        if isinstance(f, dict):
            clean_facts.append({"topic": str(f.get("topic") or "")[:120], "claim": str(f.get("claim") or f.get("value") or "")[:500],
                                "source_ref": str(f.get("source_ref") or "")[:200]})
    clean_constraints = []
    for c in constraints[:20]:
        if isinstance(c, dict):
            clean_constraints.append({"rule": str(c.get("rule") or c.get("text") or "")[:500], "source_ref": str(c.get("source_ref") or "")[:200]})
    return {"facts": clean_facts, "constraints": clean_constraints, "unknowns": [str(x)[:300] for x in unknowns[:15]]}, None


_PATH_TOKEN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def resolve_candidate_path(obj: Any, path: str) -> tuple[bool, Any]:
    if not isinstance(path, str) or not path.strip():
        return False, None
    p = path.strip()
    for prefix in ("writes.", "parsed_outputs.", "deliverable."):
        if p.startswith(prefix):
            p = p[len(prefix):]
            break
    tokens = []
    pos = 0
    while pos < len(p):
        ch = p[pos]
        if ch == ".":
            pos += 1
            continue
        m = _PATH_TOKEN.match(p, pos)
        if not m:
            return False, None
        tokens.append(m.group(1) if m.group(1) is not None else int(m.group(2)))
        pos = m.end()
    cur = obj
    for tok in tokens:
        if isinstance(tok, int):
            if not isinstance(cur, list) or tok >= len(cur):
                return False, None
            cur = cur[tok]
        else:
            if not isinstance(cur, dict) or tok not in cur:
                return False, None
            cur = cur[tok]
    return True, cur


def _norm_val(v: Any) -> Any:
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    if isinstance(v, str):
        s = v.strip()
        if s.lower() == "null":
            return None
        try:
            if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
                return round(float(s), 6)
        except Exception:
            pass
        return s
    if isinstance(v, list):
        return [_norm_val(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _norm_val(val) for k, val in v.items()}
    return v


def _values_equal(a: Any, b: Any) -> bool:
    return _norm_val(a) == _norm_val(b)


def _candidate_deliverable(response: dict[str, Any], contract: dict[str, Any], output_paths: list[str]) -> Any:
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    path = output_paths[0] if output_paths else (contract.get("output_paths") or [None])[0]
    if not path or path not in writes:
        return None
    raw = writes[path]
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def _source_grounded(source_ref: str, inputs: dict[str, str]) -> bool:
    if not isinstance(source_ref, str) or not source_ref.strip():
        return False
    s = source_ref.strip()
    low = s.lower()
    if low in {"task.md", "task", "prompt"} or low.startswith("task.md:") or low.startswith("task.md#"):
        return True
    for fn in inputs:
        if s == fn or s.startswith(fn + ":") or s.startswith(fn + "#") or s.startswith(fn + "["):
            return True
    return False


def _is_number_like(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return True
    if isinstance(v, str):
        return bool(re.fullmatch(r"-?\d+(?:\.\d+)?", v.strip()))
    return False


def _source_text(source_ref: str, inputs: dict[str, str], task_prompt: str) -> str:
    low = source_ref.strip().lower()
    if low in {"task.md", "task", "prompt"} or low.startswith("task.md:") or low.startswith("task.md#"):
        return task_prompt
    best = None
    for fn in inputs:
        if source_ref.strip() == fn or source_ref.strip().startswith(fn + ":") or source_ref.strip().startswith(fn + "#") or source_ref.strip().startswith(fn + "["):
            if best is None or len(fn) > len(best):
                best = fn
    return inputs.get(best, "") if best else ""


def _norm_text(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def validate_verifier_payload(parsed: dict[str, Any] | None, *, candidate_response: dict[str, Any], contract: dict[str, Any],
                              inputs: dict[str, str], output_paths: list[str], parse_error: str | None = None,
                              program_verified_paths: list[str] | None = None, task_prompt: str = "") -> dict[str, Any]:
    """Validate verifier findings: require concrete field/value/source; filter free wording/order/naming; check candidate value."""
    if parsed is None:
        return {"parse_error": parse_error or "missing_payload", "confirmed": [], "uncertain": [], "ignored": [],
                "verdict": None, "unknowns": []}
    deliverable = _candidate_deliverable(candidate_response, contract, output_paths)
    prog_verified = set(program_verified_paths or [])
    confirmed: list[dict[str, Any]] = []
    uncertain: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    raw_findings = parsed.get("discrepancies") if isinstance(parsed.get("discrepancies"), list) else []
    for item in raw_findings[:20]:
        if not isinstance(item, dict):
            uncertain.append({"reason": "finding_not_object", "raw": item})
            continue
        field = str(item.get("field") or item.get("path") or item.get("location") or "").strip()
        cat = str(item.get("category") or "").strip().lower()
        if cat in _IGNORED_CATEGORIES:
            ignored.append({"category": cat, "field": field, "reason": "ignored_free_form_or_style"})
            continue
        source_ref = str(item.get("source_ref") or item.get("source") or "").strip()
        source_excerpt = str(item.get("source_excerpt") or item.get("excerpt") or item.get("quote") or item.get("evidence") or "").strip()
        cand_val = item.get("candidate_value", item.get("actual_value", item.get("candidate")))
        verified_val = item.get("verified_value", item.get("expected_value", item.get("expected", item.get("correct_value"))))
        explanation = str(item.get("explanation") or item.get("explaination") or item.get("reason") or item.get("detail") or item.get("description") or "").strip()
        finding = {"field": field, "candidate_value": cand_val, "verified_value": verified_val, "source_ref": source_ref,
                   "source_excerpt": source_excerpt[:300], "category": cat,
                   "severity": str(item.get("severity") or "medium").lower(), "explanation": explanation[:500]}
        if field in prog_verified and cat in {"value_mismatch", "conservation"}:
            ignored.append({**finding, "reason": "verified_by_unified_program_aggregate"})
            continue
        if _values_equal(cand_val, verified_val):
            ignored.append({**finding, "reason": "no_actual_difference"})
            continue
        if cat not in _ALLOWED_CATEGORIES:
            uncertain.append({**finding, "reason": "category_not_allowed"})
            continue
        if not field or not source_ref or verified_val is None or not explanation or not source_excerpt or len(source_excerpt) < 4:
            uncertain.append({**finding, "reason": "missing_required_concrete_fields"})
            continue
        if not _source_grounded(source_ref, inputs):
            uncertain.append({**finding, "reason": "source_ref_not_grounded"})
            continue
        src_text = re.sub(r"\s+", "", _source_text(source_ref, inputs, task_prompt)).lower()
        excerpt_norm = re.sub(r"\s+", "", source_excerpt).lower()[:160]
        if not excerpt_norm or excerpt_norm not in src_text:
            uncertain.append({**finding, "reason": "source_excerpt_not_found_in_cited_source"})
            continue
        leaf = field.split(".")[-1].split("[")[0]
        if leaf in {"root_cause_signature", "group_key"} and cat in {"value_mismatch", "evidence_mismatch"}:
            ignored.append({**finding, "reason": "free_form_name_difference"})
            continue
        task_rule_ref = (source_ref.strip().lower() in {"task.md", "task", "prompt"}
                         or source_ref.strip().lower().startswith("task.md:"))
        if task_rule_ref and (cat in {"conservation", "time_conflict"}
                              or (cat == "value_mismatch" and _is_number_like(cand_val) and _is_number_like(verified_val))
                              or isinstance(cand_val, (list, dict)) or isinstance(verified_val, (list, dict))):
            uncertain.append({**finding, "reason": "rule_source_not_concrete_for_structural_or_numeric_discrepancy"})
            continue
        # check the reported candidate value against the actual candidate deliverable/path
        if isinstance(deliverable, dict):
            found, actual = resolve_candidate_path(deliverable, field)
            if found:
                if not _values_equal(cand_val, actual):
                    uncertain.append({**finding, "reason": "reported_candidate_value_differs_from_actual",
                                      "actual_candidate_value": actual})
                    continue
            else:
                if cat not in {"missing_record", "extra_record", "time_conflict", "policy_rule"} and field not in {"status", "reason"}:
                    uncertain.append({**finding, "reason": "candidate_field_not_found"})
                    continue
                if field in {"status", "reason"} and not _values_equal(cand_val, candidate_response.get(field)):
                    uncertain.append({**finding, "reason": "reported_status_or_reason_mismatch",
                                      "actual_candidate_value": candidate_response.get(field)})
                    continue
        confirmed.append(finding)
    return {
        "parse_error": None,
        "verdict": str(parsed.get("verdict") or "") or None,
        "confirmed": confirmed,
        "uncertain": uncertain,
        "ignored": ignored,
        "unknowns": [str(x)[:300] for x in (parsed.get("unknowns") or [])[:15]] if isinstance(parsed.get("unknowns"), list) else [],
    }


def decide_risk_m442(*, program: dict[str, Any], verifier: dict[str, Any] | None, policy_config: dict[str, Any] | None = None,
                     request: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(RISK_POLICY if policy_config is None else policy_config)
    violations = list(program.get("violations") or [])
    unknowns_p = list(program.get("unknowns") or [])
    ver = verifier or {}
    val = ver.get("validated") or {}
    confirmed = list(val.get("confirmed") or [])
    parse_error = ver.get("parse_error") or val.get("parse_error")
    unknown_items: list[Any] = list(val.get("unknowns") or [])
    targets: list[dict[str, Any]] = []
    out: dict[str, Any] = {
        "risk_level": "none", "risk_sources": [], "program_violations": violations,
        "verifier_discrepancies": confirmed, "uncertain_findings": list(val.get("uncertain") or []),
        "ignored_findings": list(val.get("ignored") or []), "unknowns": unknown_items, "targets": targets,
        "verifier_parse_error": parse_error, "policy_version": cfg.get("version"),
    }
    if violations:
        out["risk_level"] = "confirmed_violation"
        out["risk_sources"].append("unified_program")
        for v in violations:
            targets.append({"source": "program", "name": v.get("name"), "detail": v.get("detail")})
        # program has real errors; verifier findings add targeted detail if present
        for d in confirmed:
            targets.append({"source": "independent_4b_verifier", **d})
        return out
    if confirmed:
        out["risk_level"] = "confirmed_violation"
        out["risk_sources"].append("independent_4b_verifier")
        for d in confirmed:
            targets.append({"source": "independent_4b_verifier", **d})
        return out
    if parse_error and cfg.get("verifier_parse_error_is_unverifiable_risk"):
        out["risk_level"] = "unverifiable"
        out["risk_sources"].append("verifier_parse_error")
        return out
    critical = set(cfg.get("critical_unknown_constraints") or [])
    crit_unknowns = [u for u in unknowns_p if u.get("name") in critical]
    if crit_unknowns:
        out["risk_level"] = "unverifiable"
        out["risk_sources"].append("program_unknown_constraint")
        out["targets"] = [{"source": "program_unknown", "name": u.get("name"), "detail": u.get("detail")} for u in crit_unknowns]
        return out
    if str(val.get("verdict") or "").lower() == "unknown" and not confirmed:
        # The verifier explicitly could not verify the candidate; keep as unverifiable risk only if it named unknowns.
        if unknown_items:
            out["risk_level"] = "unverifiable"
            out["risk_sources"].append("verifier_unknown_verdict")
            return out
    return out


# ------------------------------------------------------------------ orchestration ------------------------------------
def _diff_summary(a: dict[str, Any] | None, b: dict[str, Any] | None, output_paths: list[str]) -> dict[str, Any]:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return {"changed": True}
    da = _candidate_deliverable(a, {}, output_paths)
    db = _candidate_deliverable(b, {}, output_paths)
    changes: list[dict[str, Any]] = []

    def _walk(x: Any, y: Any, path: str) -> None:
        if len(changes) >= 40:
            return
        if type(x) is not type(y) and not (_norm_val(x) == _norm_val(y)):
            changes.append({"path": path or "$", "before": x, "after": y})
            return
        if isinstance(x, dict):
            for k in sorted(set(x) | set(y)):
                if k not in x:
                    changes.append({"path": f"{path}.{k}".strip("."), "before": None, "after": y[k]})
                elif k not in y:
                    changes.append({"path": f"{path}.{k}".strip("."), "before": x[k], "after": None})
                else:
                    _walk(x[k], y[k], f"{path}.{k}".strip("."))
        elif isinstance(x, list):
            if len(x) != len(y):
                changes.append({"path": path, "before_len": len(x), "after_len": len(y)})
            for i in range(min(len(x), len(y))):
                _walk(x[i], y[i], f"{path}[{i}]")
        elif not _values_equal(x, y):
            changes.append({"path": path or "$", "before": x, "after": y})
    _walk(da, db, "")
    status_changed = a.get("status") != b.get("status") or a.get("reason") != b.get("reason")
    return {"status_before": a.get("status"), "status_after": b.get("status"),
            "reason_before": a.get("reason"), "reason_after": b.get("reason"),
            "field_changes": changes[:40], "change_count": len(changes), "status_changed": status_changed}


def check_teacher_permission(request: dict[str, Any], policy: dict[str, Any] | None) -> tuple[bool, str | None]:
    contract = request.get("contract") or {}
    if request.get("allow_teacher") is False or contract.get("allow_teacher") is False:
        return False, "teacher_sharing_not_permitted"
    sp = str(request.get("teacher_share_policy") or contract.get("teacher_share_policy") or "").lower()
    if sp in {"deny", "local_only", "no_external"}:
        return False, "teacher_sharing_not_permitted"
    perms = list((policy or {}).get("permission_restrictions") or []) + list(request.get("permission_restrictions") or [])
    if "no_teacher_takeover" in perms:
        return False, "teacher_sharing_not_permitted"
    return True, None


def run_independent_review_m442(
    *,
    candidate_response: dict[str, Any],
    request: dict[str, Any],
    policy: dict[str, Any] | None,
    runtimes: dict[str, Callable[..., Any]],
    shared_evidence: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
    policy_config: dict[str, Any] | None = None,
    candidate_label: str = "candidate",
) -> dict[str, Any]:
    """Run unified program check -> shared evidence -> independent 4B compare -> repair -> Teacher -> final route."""
    cfg = dict(RISK_POLICY if policy_config is None else policy_config)
    b = {"max_repairs": int(cfg["max_repairs_per_candidate"]), "max_teachers": int(cfg["max_teacher_takeovers_per_candidate"]),
         "max_verifications": int(cfg.get("max_verifier_comparisons_per_candidate", 3))}
    if budget:
        b.update({k: v for k, v in budget.items() if v is not None})
    contract = dict(request.get("contract") or {})
    inputs = dict(request.get("inputs") or {})
    output_paths = list(request.get("output_paths") or contract.get("output_paths") or [])
    task_prompt = str(request.get("prompt") or "")
    public_request = {"prompt": task_prompt, "inputs": inputs, "contract": contract, "output_paths": output_paths}

    verifications = 0
    call_records: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []

    # ---------- stage 0: program validation + shared raw-input evidence + verifier compare ----------
    prog0 = unified_validate_response(response=candidate_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
    evidence = shared_evidence
    evidence_meta: dict[str, Any] = {"shared": shared_evidence is not None}
    if shared_evidence is not None:
        evidence_meta.update({k: shared_evidence.get(k) for k in ("prompt_sha256", "raw_sha256", "parse_error", "call_id", "model")})
    if evidence is None:
        prompt_ev = build_evidence_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs)
        ev_res = runtimes["evidence_fn"](prompt_ev, {"stage": "evidence", "candidate_label": candidate_label}) if runtimes.get("evidence_fn") else {"raw": "", "call_meta": None}
        raw_ev = str(ev_res.get("raw") or "")
        parsed_ev, ev_err = parse_evidence_reply(raw_ev)
        evidence = {"parsed": parsed_ev if parsed_ev is not None else {"facts": [], "constraints": [], "unknowns": [], "parse_error": ev_err},
                    "parse_error": ev_err, "prompt_sha256": _sha256_text(prompt_ev), "raw_sha256": _sha256_text(raw_ev),
                    "raw_excerpt": raw_ev[:1000], "model": (ev_res.get("call_meta") or {}).get("model"),
                    "call_id": (ev_res.get("call_meta") or {}).get("call_id")}
        evidence_meta = {"shared": False, **{k: evidence[k] for k in ("prompt_sha256", "raw_sha256", "parse_error", "call_id", "model")}}
        if ev_res.get("call_meta"):
            call_records.append({**ev_res["call_meta"], "_stage_override": "evidence"})

    def _verify(cand: dict[str, Any], stage: str, program: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal verifications
        verifications += 1
        prompt = build_comparison_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs, evidence=evidence,
                                         candidate_response=cand, output_paths=output_paths)
        if not runtimes.get("verify_fn"):
            return {"prompt_sha256": _sha256_text(prompt), "parse_error": "verifier_not_configured", "validated": None,
                    "raw_excerpt": "", "call_meta": None, "stage": stage}
        res = runtimes["verify_fn"](prompt, {"stage": stage, "candidate_label": candidate_label})
        raw = str(res.get("raw") or "")
        parsed, err = parse_verifier_reply(raw)
        validated = validate_verifier_payload(parsed, candidate_response=cand, contract=contract, inputs=inputs,
                                              output_paths=output_paths, parse_error=err,
                                              program_verified_paths=(program or {}).get("verified_numeric_paths") or [],
                                              task_prompt=task_prompt)
        meta = res.get("call_meta") or None
        if meta:
            call_records.append({**meta, "_stage_override": f"verify_{stage}"})
        return {
            "stage": stage, "verifier_prompt_version": VERIFIER_PROMPT_VERSION, "prompt_sha256": _sha256_text(prompt),
            "raw_sha256": _sha256_text(raw), "raw_excerpt": raw[:1200], "parse_error": err, "parsed": parsed,
            "validated": validated, "model": (meta or {}).get("model"), "call_id": (meta or {}).get("call_id"),
        }

    def _critic(cand: dict[str, Any], ver: dict[str, Any], stage: str, program: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal verifications
        val = (ver or {}).get("validated") or {}
        confirmed = list(val.get("confirmed") or [])
        if not confirmed or (program is not None and not program.get("valid")):
            return ver
        if verifications >= int(b["max_verifications"]) or not runtimes.get("verify_fn"):
            return ver
        verifications += 1
        prompt = build_critic_prompt(task_prompt=task_prompt, contract=contract, inputs=inputs, candidate_response=cand,
                                     output_paths=output_paths, findings=confirmed)
        res = runtimes["verify_fn"](prompt, {"stage": f"critic_{stage}", "candidate_label": candidate_label})
        raw = str(res.get("raw") or "")
        decisions, err = parse_critic_reply(raw)
        meta = res.get("call_meta") or None
        if meta:
            call_records.append({**meta, "_stage_override": f"critic_{stage}"})
        kept = []
        rejected = []
        for d in confirmed:
            dec = decisions.get(d.get("field"))
            if dec and dec.get("confirm") is True:
                kept.append({**d, "critic_confirmed": True, "critic_reason": dec.get("reason")})
            else:
                rejected.append({**d, "critic_confirmed": False, "critic_reason": (dec or {}).get("reason"), "critic_parse_error": err})
        val2 = dict(val)
        val2["confirmed"] = kept
        val2["critic_rejected"] = rejected
        val2["critic_parse_error"] = err
        val2["uncertain"] = list(val.get("uncertain") or []) + rejected
        out = dict(ver)
        out["validated"] = val2
        out["critic"] = {"prompt_sha256": _sha256_text(prompt), "raw_sha256": _sha256_text(raw), "raw_excerpt": raw[:800],
                         "parse_error": err, "call_id": (meta or {}).get("call_id"), "model": (meta or {}).get("model"),
                         "decisions": decisions}
        return out

    ver0 = _verify(candidate_response, "initial", prog0) if verifications < int(b["max_verifications"]) else {
        "stage": "initial", "parse_error": "verification_budget_exhausted", "validated": None,
        "prompt_sha256": None, "raw_excerpt": "", "model": None, "call_id": None,
    }
    ver0 = _critic(candidate_response, ver0, "initial", prog0)
    risk0 = decide_risk_m442(program=prog0, verifier=ver0, policy_config=cfg, request=request)
    trace.append({"phase": "initial", "program": prog0, "verifier": ver0, "risk": risk0, "decision": "auto_deliver" if risk0["risk_level"] == "none" else "review"})

    # explicit user/workspace review requirement is a hard approval constraint (not auto-delivered)
    explicit_review = bool(request.get("user_review_required") or contract.get("user_review_required"))
    if risk0["risk_level"] == "none" and explicit_review:
        return _result(
            candidate_response, candidate_response, "pending_review", "approval_required", trace, call_records, evidence,
            evidence_meta, prog0, ver0, risk0, None, None, None, None, None, None, None, None,
            repairs=0, teachers=0, verifications=verifications, pending_reason="explicit_user_review_required",
            output_paths=output_paths, candidate_label=candidate_label,
        )
    if risk0["risk_level"] == "none":
        return _result(
            candidate_response, candidate_response, "auto_deliver", "no_risk_detected", trace, call_records, evidence,
            evidence_meta, prog0, ver0, risk0, None, None, None, None, None, None, None, None,
            repairs=0, teachers=0, verifications=verifications, pending_reason=None,
            output_paths=output_paths, candidate_label=candidate_label,
        )

    # ---------- stage 1: at most one targeted same-Student repair on a confirmed violation ----------
    current_response = candidate_response
    current_prog = prog0
    current_ver = ver0
    current_risk = risk0
    repairs = 0
    repair_diff = None
    risk_post_repair = None
    prog_repair = None
    ver_repair = None
    repair_record = None
    if current_risk["risk_level"] == "confirmed_violation" and repairs < int(b["max_repairs"]) and runtimes.get("repair_fn") and current_risk.get("targets"):
        repairs += 1
        instruction = build_repair_instruction(current_risk)
        rep = runtimes["repair_fn"](public_request, instruction, {"stage": "repair", "candidate_label": candidate_label})
        repaired_response = rep.get("response") or {"status": "error", "reason": "repair_no_response", "writes": {}}
        for c in rep.get("call_records") or []:
            call_records.append({**c, "_stage_override": "repair"})
        prog_repair = unified_validate_response(response=repaired_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
        ver_repair = _verify(repaired_response, "post_repair", prog_repair) if verifications < int(b["max_verifications"]) else {
            "stage": "post_repair", "parse_error": "verification_budget_exhausted", "validated": None, "model": None, "call_id": None}
        ver_repair = _critic(repaired_response, ver_repair, "post_repair", prog_repair)
        risk_post_repair = decide_risk_m442(program=prog_repair, verifier=ver_repair, policy_config=cfg, request=request)
        repair_diff = _diff_summary(candidate_response, repaired_response, output_paths)
        repair_record = {"used": True, "instruction": instruction, "response": repaired_response,
                         "prompt_sha256": _sha256_text(instruction)}
        trace.append({"phase": "post_repair", "program": prog_repair, "verifier": ver_repair, "risk": risk_post_repair,
                      "decision": "auto_deliver" if risk_post_repair["risk_level"] == "none" else "escalate"})
        current_response, current_prog, current_ver, current_risk = repaired_response, prog_repair, ver_repair, risk_post_repair
        if current_risk["risk_level"] == "none":
            if explicit_review:
                return _result(
                    candidate_response, current_response, "pending_review", "approval_required", trace, call_records, evidence,
                    evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, None, None, None,
                    repair_diff, repair_record, repairs=repairs, teachers=0, verifications=verifications,
                    pending_reason="explicit_user_review_required", output_paths=output_paths, candidate_label=candidate_label,
                )
            return _result(
                candidate_response, current_response, "repaired", "repaired_verified", trace, call_records, evidence,
                evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, None, None, None,
                repair_diff, repair_record, repairs=repairs, teachers=0, verifications=verifications, pending_reason=None,
                output_paths=output_paths, candidate_label=candidate_label,
            )
    else:
        repair_record = {"used": False, "denied_reason": ("no_confirmed_violation" if current_risk["risk_level"] != "confirmed_violation" else
                                                           ("repair_budget_used" if repairs >= int(b["max_repairs"]) else "no_locatable_target_or_runtime"))}

    # ---------- stage 2: at most one Teacher takeover with original request + evidence + verified doubts ----------
    allowed, blocked = check_teacher_permission(request, policy)
    teacher_used = False
    teacher_escalated = False
    teacher_record = None
    teacher_diff = None
    prog_teacher = ver_teacher = risk_teacher = None
    if not allowed:
        final_route = "pending_review"
        pending_reason = blocked or "teacher_sharing_not_permitted"
        return _result(
            candidate_response, current_response, final_route, "teacher_blocked_permission", trace, call_records, evidence,
            evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, None, None, None,
            repair_diff, repair_record, repairs=repairs, teachers=0, verifications=verifications, pending_reason=pending_reason,
            output_paths=output_paths, candidate_label=candidate_label,
        )
    if not runtimes.get("teacher_fn"):
        return _result(
            candidate_response, current_response, "pending_review", "teacher_not_configured", trace, call_records, evidence,
            evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, None, None, None,
            repair_diff, repair_record, repairs=repairs, teachers=0, verifications=verifications, pending_reason="teacher_not_configured",
            output_paths=output_paths, candidate_label=candidate_label,
        )
    if int(b["max_teachers"]) <= 0:
        return _result(
            candidate_response, current_response, "pending_review", "teacher_budget_exhausted", trace, call_records, evidence,
            evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, None, None, None,
            repair_diff, repair_record, repairs=repairs, teachers=0, verifications=verifications, pending_reason="teacher_budget_exhausted",
            output_paths=output_paths, candidate_label=candidate_label,
        )
    # one teacher call
    teacher_used = True
    teacher_escalated = True
    section = build_teacher_section(evidence=evidence, risk=current_risk, program_result=current_prog, verifier_result=current_ver)
    t_out = runtimes["teacher_fn"](public_request, section, {"stage": "teacher", "candidate_label": candidate_label})
    teacher_response = t_out.get("response") or {"status": "error", "reason": "teacher_no_response", "writes": {}}
    for c in t_out.get("call_records") or []:
        call_records.append({**c, "_stage_override": "teacher"})
    prog_teacher = unified_validate_response(response=teacher_response, contract=contract, inputs=inputs, output_paths=output_paths, request=request)
    ver_teacher = _verify(teacher_response, "post_teacher", prog_teacher) if verifications < int(b["max_verifications"]) else {
        "stage": "post_teacher", "parse_error": "verification_budget_exhausted", "validated": None, "model": None, "call_id": None}
    ver_teacher = _critic(teacher_response, ver_teacher, "post_teacher", prog_teacher)
    risk_teacher = decide_risk_m442(program=prog_teacher, verifier=ver_teacher, policy_config=cfg, request=request)
    teacher_diff = _diff_summary(current_response, teacher_response, output_paths)
    teacher_record = {"used": True, "section_sha256": _sha256_text(section), "response": teacher_response}
    if risk_teacher["risk_level"] == "none" and not explicit_review:
        final_route = "teacher_resolved"
        pending_reason = None
        decision_label = "teacher_resolved"
    else:
        final_route = "pending_review"
        pending_reason = ("explicit_user_review_required" if (risk_teacher["risk_level"] == "none" and explicit_review)
                          else f"unresolved_after_teacher:{risk_teacher['risk_level']}")
        decision_label = "pending_review"
    trace.append({"phase": "post_teacher", "program": prog_teacher, "verifier": ver_teacher, "risk": risk_teacher, "decision": decision_label})
    return _result(
        candidate_response, teacher_response, final_route, decision_label, trace, call_records, evidence,
        evidence_meta, prog0, ver0, risk0, prog_repair, ver_repair, risk_post_repair, prog_teacher, ver_teacher, risk_teacher,
        repair_diff, repair_record, repairs=repairs, teachers=1 if teacher_used else 0, verifications=verifications,
        pending_reason=pending_reason, output_paths=output_paths, candidate_label=candidate_label, teacher_diff=teacher_diff,
        teacher_record=teacher_record,
    )


def _result(original, final, route, decision_label, trace, call_records, evidence, evidence_meta,
            prog0, ver0, risk0, prog_repair, ver_repair, risk_repair, prog_teacher, ver_teacher, risk_teacher,
            repair_diff, repair_record, *, repairs, teachers, verifications, pending_reason, output_paths,
            candidate_label, teacher_diff=None, teacher_record=None) -> dict[str, Any]:
    call_ids = [str(c.get("call_id")) for c in call_records if isinstance(c, dict) and c.get("call_id")]
    decision_record = {
        "candidate_label": candidate_label,
        "route": route,
        "decision_label": decision_label,
        "risk_policy_version": RISK_POLICY_VERSION,
        "verifier_prompt_version": VERIFIER_PROMPT_VERSION,
        "initial_risk": risk0,
        "initial_program": prog0,
        "initial_verifier": {k: v for k, v in (ver0 or {}).items() if k != "parsed"} if isinstance(ver0, dict) else None,
        "repaired": {"program": prog_repair, "verifier": {k: v for k, v in (ver_repair or {}).items() if k != "parsed"} if isinstance(ver_repair, dict) else None,
                     "risk": risk_repair, "diff": repair_diff, "record": repair_record} if repairs else None,
        "teacher": {"program": prog_teacher, "verifier": {k: v for k, v in (ver_teacher or {}).items() if k != "parsed"} if isinstance(ver_teacher, dict) else None,
                    "risk": risk_teacher, "diff": teacher_diff, "record": teacher_record} if teachers else None,
        "repairs": repairs, "teachers": teachers, "verifications": verifications,
        "pending_reason": pending_reason,
        "evidence": evidence_meta,
        "call_ids": call_ids,
        "phases": [{"phase": p.get("phase"), "decision": p.get("decision"),
                    "program_valid": (p.get("program") or {}).get("valid"),
                    "program_violations": [v.get("name") for v in ((p.get("program") or {}).get("violations") or [])],
                    "verifier_confirmed": len(((p.get("verifier") or {}).get("validated") or {}).get("confirmed") or []),
                    "verifier_parse_error": (p.get("verifier") or {}).get("parse_error"),
                    "risk_level": (p.get("risk") or {}).get("risk_level"),
                    "risk_sources": (p.get("risk") or {}).get("risk_sources")} for p in trace],
        "explicit_review_required": bool(pending_reason == "explicit_user_review_required"),
    }
    diffs = []
    if repair_diff is not None:
        diffs.append({"stage": "repair", **repair_diff})
    if teacher_diff is not None:
        diffs.append({"stage": "teacher", **teacher_diff})
    return {
        "route": route, "decision_label": decision_label, "final_response": final, "original_response": original,
        "risk_initial": risk0, "risk_final": risk_teacher or risk_repair or risk0,
        "program_initial": prog0, "verifier_initial": ver0,
        "program_repaired": prog_repair, "verifier_repaired": ver_repair, "risk_repaired": risk_repair,
        "program_teacher": prog_teacher, "verifier_teacher": ver_teacher, "risk_teacher": risk_teacher,
        "evidence": evidence, "evidence_meta": evidence_meta, "repair": repair_record, "teacher": teacher_record,
        "repair_used": repairs > 0, "teacher_used": teachers > 0, "teacher_escalated": teachers > 0,
        "pending_review": route == "pending_review", "pending_reason": pending_reason,
        "diff": diffs, "repair_diff": repair_diff, "teacher_diff": teacher_diff,
        "call_records": call_records, "call_ids": call_ids, "decision_record": decision_record,
    }


__all__ = [
    "VERIFIER_PROMPT_VERSION", "RISK_POLICY_VERSION", "RISK_POLICY", "build_evidence_prompt", "build_comparison_prompt",
    "build_repair_instruction", "build_teacher_section", "parse_verifier_reply", "parse_evidence_reply",
    "resolve_candidate_path", "validate_verifier_payload", "decide_risk_m442", "check_teacher_permission",
    "run_independent_review_m442", "whitelist_candidate", "public_contract",
]
