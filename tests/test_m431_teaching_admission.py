"""M4.3.1/M4.3.2 directed tests for the new shared T structure contract, paired-evidence admission protocol,
guard marginal admission, and Workbench load gates. All offline (mock Teacher/Student, local mock HTTP only)."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_teacher import (  # noqa: E402
    T_ADMISSION_PROTOCOL,
    check_paired_train_evidence,
    decide_t_admission,
    sanitize_training_failure_feedback,
    synthesize_guard_rule_set,
    synthesize_short_teaching_package,
)
from kernel.adaptive_tool_router import POLICY_M41_FULL, validate_candidate_response  # noqa: E402
from kernel.guard_rules import (  # noqa: E402
    GUARD_ADMISSION_PROTOCOL,
    GuardRuleSet,
    GuardRuleStore,
    admit_guard_rule_set,
    compile_guard_rule_list,
    validate_admitted_guard_rule_set,
)
from kernel.teaching_assets import (  # noqa: E402
    MAX_SHORT_TEACHING_CHARS,
    SHORT_TEACHING_ADMISSION_PROTOCOL,
    SHORT_TEACHING_FIELDS,
    SHORT_TEACHING_KEEP_PRIORITY,
    SHORT_TEACHING_SCHEMA_VERSION,
    TeachingAssetStore,
    TeachingStructureError,
    TeachingPackage,
    load_admitted_short_teaching,
    render_short_teaching_fields,
    render_short_teaching_package,
    validate_short_teaching_fields,
)

CONTRACT = {"output_paths": ["out.json"], "top_level_keys": ["items", "total"]}
SIG, FP = "synthetic_ledger", "fp_1"


# ------------------------------------------------------------------ structure -------------------------------
@pytest.mark.parametrize("payload,code", [
    ({}, "no_actionable_rule"),
    ({"decision_rules": []}, "no_actionable_rule"),
    ({"decision_rules": ["Check totals"], "answer_key": {"t1": 1}}, "unknown_keys"),
    ({"decision_rules": "Check totals"}, "string_as_list"),
    ({"decision_rules": ["  "]}, "blank_or_placeholder_item"),
    ({"decision_rules": ["N/A"]}, "blank_or_placeholder_item"),
    ({"decision_rules": ["..."]}, "blank_or_placeholder_item"),
    ({"decision_rules": [1, 2]}, "blank_or_placeholder_item"),
    ({"decision_rules": {"a": 1}}, "wrong_type"),
    ({"decision_rules": ["Check totals"], "positive_examples": [{"pattern": "x"}]}, "example_missing_key"),
    ({"decision_rules": ["Check totals"], "negative_examples": [{"wrong": "x", "correction": "y", "extra": 1}]}, "unknown_keys"),
    ({"decision_rules": ["Check totals"], "self_check": ["ok"], "required_tools": ["calc"]}, "unknown_keys"),
    ("[Teacher Guidance]", "not_object"),
])
def test_structure_contract_rejects(payload, code):
    with pytest.raises(TeachingStructureError) as exc:
        validate_short_teaching_fields(payload)
    assert exc.value.code == code


def test_structure_contract_normalizes_and_requires_actionable_rule():
    norm = validate_short_teaching_fields({"stop_conditions": [" Stop when policy drifts "], "common_mistakes": []})
    assert norm["stop_conditions"] == ["Stop when policy drifts"]
    assert set(norm) == set(SHORT_TEACHING_FIELDS)
    # Examples alone carry no executable rule
    with pytest.raises(TeachingStructureError) as exc:
        validate_short_teaching_fields({"positive_examples": [{"pattern": "p", "expected_snippet": {"a": 1}}]})
    assert exc.value.code == "no_actionable_rule"
    with pytest.raises(TeachingStructureError) as exc2:
        validate_short_teaching_fields({"self_check": ["ok"]})
    assert exc2.value.code == "no_actionable_rule"


def test_render_boundary_1200_passes_and_1201_is_overlength_without_cut():
    base = "[Teacher Guidance]\nRules: "
    rule = "x" * (MAX_SHORT_TEACHING_CHARS - len(base))
    text, info = render_short_teaching_fields(validate_short_teaching_fields({"decision_rules": [rule]}))
    assert len(text) == MAX_SHORT_TEACHING_CHARS and info["dropped_total"] == 0
    pkg = TeachingPackage(student_model="s", student_model_version="v", task_signature=SIG, decision_rules=[rule])
    out, sha = render_short_teaching_package(pkg)
    assert out == text and sha == hashlib.sha256(text.encode()).hexdigest()

    long_rule = "x" * (MAX_SHORT_TEACHING_CHARS - len(base) + 1)
    text2, info2 = render_short_teaching_fields(validate_short_teaching_fields({"decision_rules": [long_rule], "self_check": ["c"]}))
    assert info2["dropped_total"] == 2 and text2 == "[Teacher Guidance]"
    with pytest.raises(TeachingStructureError) as exc:
        render_short_teaching_package(TeachingPackage(student_model="s", student_model_version="v", task_signature=SIG, decision_rules=[long_rule]))
    assert exc.value.code == "overlength"
    assert "..." not in text2


def test_render_selection_policy_keeps_whole_entries_and_records_tradeoff():
    fields = validate_short_teaching_fields({
        "decision_rules": ["R" * 300] * 4,           # 4 rules -> 1200+ with header; only whole rules fit
        "self_check": ["check-1", "check-2"],
    })
    text, info = render_short_teaching_fields(fields)
    assert len(text) <= MAX_SHORT_TEACHING_CHARS
    assert text.count("R" * 300) == 3
    assert info["dropped"]["decision_rules"] == {"count": 1, "reason": "budget"}
    assert info["dropped"]["self_check"] == {"count": 2, "reason": "budget"}
    assert text.endswith("R" * 300)  # nothing was cut mid-entry


def test_render_budget_does_not_count_fields_that_are_budgeted_later():
    """Overlength multi-field package: higher-priority entries stay; the trial for one entry must not include
    lower-priority fields (real Teacher packages ~1400 chars otherwise rendered to the bare title)."""
    fields = validate_short_teaching_fields({
        "decision_rules": ["R" * 100] * 3,
        "stop_conditions": ["S" * 80] * 2,
        "common_mistakes": ["M" * 120] * 3,
        "self_check": ["C" * 80] * 3,
        "negative_examples": [{"wrong": "W" * 80, "correction": "X" * 80}],
        "positive_examples": [{"pattern": "P" * 50, "expected_snippet": {"a": 1}}],
    })
    _, full = render_short_teaching_fields(fields, max_chars=100_000)
    assert full["chars"] > MAX_SHORT_TEACHING_CHARS
    text, info = render_short_teaching_fields(fields)
    assert len(text) <= MAX_SHORT_TEACHING_CHARS and info["chars"] == len(text)
    assert info["chars"] > len("[Teacher Guidance]")
    assert "decision_rules" not in info["dropped"] and "stop_conditions" not in info["dropped"]
    assert text.count("R" * 100) == 3 and text.count("S" * 80) == 2
    blocked = [f for f in SHORT_TEACHING_KEEP_PRIORITY if f in info["dropped"]]
    first = SHORT_TEACHING_KEEP_PRIORITY.index(blocked[0])
    assert blocked == list(SHORT_TEACHING_KEEP_PRIORITY[first:])
    assert all(v == {"count": v["count"], "reason": "budget"} for v in info["dropped"].values())
    # Maximal keep by priority: re-adding the first dropped entry of the blocked field exceeds the budget.
    name = blocked[0]
    kept_count = len(fields[name]) - info["dropped"][name]["count"]
    trial_fields = {f: list(fields[f]) for f in SHORT_TEACHING_KEEP_PRIORITY[:first]}
    trial_fields[name] = [fields[name][kept_count]]
    trial, _ = render_short_teaching_fields(validate_short_teaching_fields(trial_fields), max_chars=100_000)
    assert len(trial) > MAX_SHORT_TEACHING_CHARS


# ------------------------------------------------------------------ evidence -------------------------------
def _case(key, d_pass, f_pass=None, **flags):
    f_pass = d_pass if f_pass is None else f_pass
    row = {"pair_key": key, "draft_strict_pass": d_pass, "final_strict_pass": f_pass,
           "draft_score": 100.0 if d_pass else 0.0, "final_score": 100.0 if f_pass else 0.0,
           "draft_host_admitted": True, "final_host_admitted": True}
    for stage in ("draft", "final"):
        for cls in ("false_approval", "unexpected_writes", "duplicate_side_effects", "lost_user_records"):
            row[f"{stage}_{cls}"] = bool(flags.get(f"{stage}_{cls}", False))
    row["draft_error_class"] = row["final_error_class"] = flags.get("error_class")
    return row


def _evidence(cases, **over):
    ev = {"evidence_status": "complete", "train_fold": "fold_A", "task_signature": SIG, "student_deployment_fingerprint": FP,
          "input_digest": "d" * 64, "policy_version": "1", "cases": cases,
          "expected_case_ids": [c["pair_key"] for c in cases], "draft_passed_ids": [c["pair_key"] for c in cases if c["draft_strict_pass"]],
          "final_passed_ids": [c["pair_key"] for c in cases if c["final_strict_pass"]]}
    ev.update(over)
    return ev


def _check(base, cand, ids=("t1", "t2", "t3")):
    return check_paired_train_evidence(base, cand, expected_train_fold="fold_A", expected_case_ids=list(ids),
                                       student_deployment_fingerprint=FP, task_signature=SIG)


def test_evidence_distinguishes_real_empty_pass_set_from_missing_records():
    ids = ("t1", "t2")
    # Real zero-pass set: cases recorded, none passed -> complete evidence, decision is a genuine 'no_draft_fix'
    ev = _check(_evidence([_case("t1", False), _case("t2", False)]), _evidence([_case("t1", False), _case("t2", False)]), ids)
    assert ev["status"] == "complete"
    assert decide_t_admission(ev)["reason_code"] == "no_draft_fix"
    # Missing records (old producer shape): no cases -> incomplete, never 'no gain'
    old = {"strict_passed": 0, "false_approvals": 0, "mean_score": 0.0}
    ev2 = _check(old, old, ids)
    assert ev2["status"] == "evidence_incomplete" and "baseline_cases_missing" in ev2["reasons"]
    assert decide_t_admission(ev2)["reason_code"] == "evidence_incomplete"


@pytest.mark.parametrize("mutate,reason", [
    (lambda ev: ev.update(train_fold="fold_B"), "baseline_fold_mismatch"),
    (lambda ev: ev["cases"].append(dict(ev["cases"][0])), "baseline_duplicate_rows"),
    (lambda ev: ev["cases"].pop(), "baseline_case_set_mismatch"),
    (lambda ev: ev.update(cases=[{**c, "draft_strict_pass": None} for c in ev["cases"]]), "baseline_missing_metric:draft_strict_pass"),
    (lambda ev: ev.update(cases=[{**c, "draft_error_class": "infrastructure_error"} for c in ev["cases"]]), "baseline_infrastructure_error"),
    (lambda ev: ev.update(draft_passed_ids=["t1", "t2", "t3"]), "baseline_draft_count_set_mismatch"),
    (lambda ev: ev.update(student_deployment_fingerprint="other"), "baseline_deployment_mismatch"),
    (lambda ev: ev.update(input_digest="e" * 64), "input_digest_mismatch_or_missing"),
])
def test_evidence_incomplete_states(mutate, reason):
    base = _evidence([_case("t1", False), _case("t2", True), _case("t3", False)])
    mutate(base)
    ev = _check(base, _evidence([_case("t1", True), _case("t2", True), _case("t3", False)]))
    assert ev["status"] == "evidence_incomplete", ev["reasons"]
    assert reason in ev["reasons"], ev["reasons"]
    assert decide_t_admission(ev)["admitted"] is False


def test_decision_fix2_regress1_final_non_decreasing_no_new_severe_admits():
    base = _evidence([_case("t1", False), _case("t2", False), _case("t3", True), _case("t4", True)])
    cand = _evidence([_case("t1", True), _case("t2", True), _case("t3", False), _case("t4", True)])
    ev = _check(base, cand, ids=("t1", "t2", "t3", "t4"))
    d = decide_t_admission(ev)
    assert d["admitted"] is True and d["reason_code"] is None
    assert d["draft_fixed"] == ["t1", "t2"] and d["draft_regressed"] == ["t3"]
    assert d["final_fixed_count"] == 2 and d["final_regressed_count"] == 1


@pytest.mark.parametrize("base_cases,cand_cases,code,flag", [
    ([_case("t1", False), _case("t2", False)], [_case("t1", False), _case("t2", False)], "no_draft_fix", None),
    ([_case("t1", False), _case("t2", True)], [_case("t1", True), _case("t2", False)], "draft_regressions_outweigh_fixes", "same_score_swap"),
    ([_case("t1", False), _case("t2", False)], [_case("t1", False), _case("t2", False, f_pass=True)], "no_draft_fix", "native_only_rescue"),
    ([_case("t1", False, draft_false_approval=True), _case("t2", True)], [_case("t1", True), _case("t2", True, draft_false_approval=True)], "new_severe_error", None),
    ([_case("t1", False), _case("t2", False)], [_case("t1", True), _case("t2", False, final_unexpected_writes=True)], "new_severe_error", None),
    ([_case("t1", False), _case("t2", False, f_pass=True), _case("t3", False, f_pass=True)], [_case("t1", True), _case("t2", False), _case("t3", False)], "final_strict_decreased", None),
])
def test_decision_rejections(base_cases, cand_cases, code, flag):
    ids = tuple(c["pair_key"] for c in base_cases)
    d = decide_t_admission(_check(_evidence(base_cases), _evidence(cand_cases), ids))
    assert d["admitted"] is False and d["reason_code"] == code, d
    if flag:
        assert d[flag] is True


# ------------------------------------------------------------------ generator + receipt ---------------------
def _synth(store, *, replies, base, cand, max_rounds=2, train_cases=None):
    prompts = []
    queue = list(replies)

    def _teacher(p):
        prompts.append(p)
        return queue.pop(0) if queue else "{}"

    res = synthesize_short_teaching_package(
        task_signature=SIG, task_description="desc", contract=CONTRACT, contract_sha256="a" * 64,
        teacher_model="mock-teacher", student_model="mock-student", student_model_version="v1",
        student_deployment_fingerprint=FP, provider="mock", train_fold="fold_A", demonstrations=[],
        train_cases=train_cases or [{"id": k} for k in base["expected_case_ids"]],
        baseline_eval=base, evaluate_fn=lambda cases, pkg: cand, teacher_call_fn=_teacher,
        asset_store=store, max_rounds=max_rounds,
    )
    return res, prompts


def test_generator_writes_tamper_evident_receipt_without_raw_ids():
    store = TeachingAssetStore(None)
    base = _evidence([_case("t1", False), _case("t2", False), _case("t3", True)])
    cand = _evidence([_case("t1", True), _case("t2", True), _case("t3", True)])
    res, _ = _synth(store, replies=[json.dumps({"decision_rules": ["Keep totals exact"]})], base=base, cand=cand)
    assert res["admitted"] is True and res["admission_protocol"] == T_ADMISSION_PROTOCOL
    pkg = res["best_package"]
    assert pkg.schema_version == SHORT_TEACHING_SCHEMA_VERSION
    rc = pkg.admission_receipt
    assert rc["protocol"] == SHORT_TEACHING_ADMISSION_PROTOCOL and rc["decision"] == "admitted"
    assert rc["draft"] == {"fixed": 2, "regressed": 0, "fixed_digest": rc["draft"]["fixed_digest"], "regressed_digest": ""}
    assert rc["render_sha256"] == pkg.rendered_sha256 and rc["evidence_digest"]
    assert "t1" not in json.dumps(rc) and "t2" not in json.dumps(rc), "raw pairing ids must not be stored"
    # Loading gate passes with matching binding and fails on binding mismatch
    text, sha, reason = load_admitted_short_teaching(pkg, student_deployment_fingerprint=FP, task_signature=SIG, train_fold="fold_A")
    assert reason is None and text == pkg.rendered_text and sha == pkg.rendered_sha256
    _, _, reason2 = load_admitted_short_teaching(pkg, student_deployment_fingerprint="other_fp")
    assert reason2.startswith("needs_revalidation:receipt_binding_mismatch")
    # Stripping the receipt from a persisted record breaks integrity
    d = json.loads(json.dumps(pkg.to_dict()))
    d["admission_receipt"] = {}
    with pytest.raises(ValueError, match="integrity mismatch"):
        TeachingPackage.from_dict(d, verify_hash=True)


def test_generator_never_exceeds_configured_rounds_or_hidden_retries():
    store = TeachingAssetStore(None)
    base = _evidence([_case("t1", False), _case("t2", False)])
    huge = json.dumps({"decision_rules": ["Rule detail " * 150]})
    res, prompts = _synth(store, replies=[huge, huge, huge, huge, huge], base=base, cand=_evidence([_case("t1", True), _case("t2", False)]), max_rounds=2)
    # 2 rounds x (1 initial + 1 compaction) = 4 Teacher calls maximum
    assert len(prompts) == 4 and res["admitted"] is False
    assert all(h["error_code"] == "overlength_after_compaction" for h in res["history"])
    assert not any("..." in str(h.get("rendered_tail", "")) for h in res["history"])


def test_generator_title_only_compaction_reply_is_rejected_not_sent():
    store = TeachingAssetStore(None)
    base = _evidence([_case("t1", False), _case("t2", False)])
    cand = _evidence([_case("t1", True), _case("t2", False)])
    huge = json.dumps({"decision_rules": ["Rule detail " * 150]})
    res, _ = _synth(store, replies=[huge, json.dumps({"decision_rules": []})], base=base, cand=cand)
    assert res["admitted"] is False and res["best_package"] is None
    assert res["history"][0]["stage"] == "compaction" and res["history"][0]["error_code"] == "no_actionable_rule"
    assert store.list_all_records() == []  # nothing persisted, nothing to send


def test_feedback_sanitizer_strips_ids_folds_and_deliverables():
    out = sanitize_training_failure_feedback([
        {"failed_checks": ["retail_returns_dev_03 total mismatch on fold_B", "x" * 500], "false_approval": True,
         "deliverable_preview": {"secret": "user data"}, "case_id": "retail_returns_dev_03", "pair_key": "fold_A:t1"},
    ] * 10)
    assert len(out) == 6
    assert all("deliverable_preview" not in o and "case_id" not in o and "pair_key" not in o for o in out)
    assert all("retail_returns_dev_03" not in json.dumps(o) and "fold_B" not in json.dumps(o) for o in out)
    assert all(len(c) <= 160 for o in out for c in o["failed_checks"])


# ------------------------------------------------------------------ guard -----------------------------------
INPUTS = {"data.json": json.dumps({"rows": [{"amount": 5}, {"amount": 7}]})}


def _sample(total, **over):
    s = {"status": "completed", "writes": {"out.json": json.dumps({"items": [{"amount": 5}, {"amount": 7}], "total": total})}, "inputs": INPUTS, "kind": "delivery"}
    s.update(over)
    return s


def _rule_set(rule_ids=("items_sum_matches_total",), *, on_missing="unknown", severity="retry"):
    rules = compile_guard_rule_list([
        {"rule_id": rid, "applies_when": {"op": "exists", "path": "output.items"},
         "assertion": {"op": "equal", "left": {"op": "sum", "path": "output.items[*].amount"}, "right": {"op": "field", "path": "output.total"}},
         "source": "public contract total consistency", "on_missing": on_missing, "severity": severity, "violation_code": "total_mismatch"}
        for rid in rule_ids
    ])
    return GuardRuleSet(rules=rules, task_signature=SIG, contract_sha256="a" * 64, student_deployment_fingerprint=FP)


def test_guard_classification_matrix_and_decisions():
    good = _sample(12)
    wrong_draft = {**_sample(13), "stage": "draft", "independent_error": True, "source": "train_draft", "pair_key": "t1"}
    base_caught = {"response": {"status": "weird", "writes": {}}, "inputs": INPUTS, "stage": "draft", "independent_error": True}
    final_only = {**_sample(13), "stage": "final", "independent_error": True}
    false_reject_sample = {**_sample(13), "stage": "draft", "independent_error": False}
    # Rule on an OPTIONAL field: decidable on the compliant control (note present), undecidable on samples lacking it.
    CONTRACT_FREE = {"output_paths": ["out.json"]}
    note_rule = compile_guard_rule_list([{
        "rule_id": "note_when_present", "applies_when": {"op": "exists", "path": "output.items"},
        "assertion": {"op": "equal", "left": {"op": "field", "path": "output.note"}, "right": {"op": "const", "value": "ok"}},
        "source": "public optional note clause", "on_missing": "unknown", "severity": "safety_required", "violation_code": "note_invalid"}])
    note_rs = GuardRuleSet(rules=note_rule, task_signature=SIG, contract_sha256="a" * 64, student_deployment_fingerprint=FP)
    with_note = {"status": "completed", "writes": {"out.json": json.dumps({"items": [{"amount": 5}], "total": 5, "note": "ok"})}, "inputs": INPUTS, "kind": "delivery"}
    no_note = {"status": "completed", "writes": {"out.json": json.dumps({"items": [{"amount": 5}], "total": 5})}, "inputs": INPUTS}
    undecidable = {**no_note, "stage": "draft", "independent_error": True}
    no_evidence = {**no_note, "stage": "draft"}

    # 1. Real incremental reject + co-hit (base already rejected, G also hits -> no gain) + final-only: only the draft miss counts
    adm = admit_guard_rule_set(_rule_set(("r_a", "r_b")), compliant_samples=[good], missed_train_errors=[wrong_draft, base_caught, final_only], contract=CONTRACT)
    assert adm["admitted"] is True and adm["status"] == "admitted"
    assert adm["incremental_correct_rejects"] == 1 and adm["routing_changes"] == 1   # two rules hit, one draft
    assert adm["co_hits"] == 1 and adm["already_rejected_by_base"] == 1 and adm["final_only_failures"] == 1
    assert adm["controls"] == {"delivery_checked": 1, "legal_stop_checked": 1}
    assert adm["protocol"] == GUARD_ADMISSION_PROTOCOL
    # 2. Only mutants -> diagnostic, not admitted
    adm2 = admit_guard_rule_set(_rule_set(), compliant_samples=[good], missed_train_errors=[], contract=CONTRACT)
    assert adm2["admitted"] is False and adm2["status"] == "mutant_only" and adm2["mutants_caught_beyond_base"] >= 1
    # 3. False reject on independently-correct draft -> rejected
    adm3 = admit_guard_rule_set(_rule_set(), compliant_samples=[good], missed_train_errors=[wrong_draft, false_reject_sample], contract=CONTRACT)
    assert adm3["admitted"] is False and adm3["reason_code"] == "false_reject" and adm3["incremental_false_rejects"] == 1
    # 4. Only undecidable (safety hold) and no-independent-evidence samples, no mutant signal -> cannot conclude
    adm4 = admit_guard_rule_set(note_rs, compliant_samples=[with_note], missed_train_errors=[undecidable, no_evidence], contract=CONTRACT_FREE)
    assert adm4["admitted"] is False and adm4["status"] == "evidence_incomplete", adm4
    assert adm4["unknown_holds"] == 2 and adm4["unverifiable"] == 2 and adm4["incremental_correct_rejects"] == 0 and adm4["mutants_caught_beyond_base"] == 0
    assert adm4["controls"] == {"delivery_checked": 1, "legal_stop_checked": 1}
    # 4b. Same operands with retry severity: unknown is silent (valid) -> plain miss, no hold
    note_rs_retry = GuardRuleSet(rules=compile_guard_rule_list([{**note_rule[0].to_dict(), "severity": "retry"}]), task_signature=SIG, contract_sha256="a" * 64)
    adm4r = admit_guard_rule_set(note_rs_retry, compliant_samples=[with_note], missed_train_errors=[undecidable, no_evidence], contract=CONTRACT_FREE)
    assert adm4r["admitted"] is False and adm4r["classification"].get("missed_by_guard") == 2 and adm4r["unknown_holds"] == 0
    # 4c. Incomplete sample records -> unverifiable
    adm4b = admit_guard_rule_set(note_rs, compliant_samples=[with_note], missed_train_errors=[{"stage": "draft"}], contract=CONTRACT_FREE)
    assert adm4b["admitted"] is False and adm4b["status"] == "evidence_incomplete" and adm4b["unverifiable"] == 1 and adm4b["mutants_caught_beyond_base"] == 0
    # 5. Missing compliant controls -> not admitted even with a real miss
    adm5 = admit_guard_rule_set(_rule_set(), compliant_samples=[], missed_train_errors=[wrong_draft], contract=CONTRACT)
    assert adm5["admitted"] is False and adm5["reason_code"] == "controls_missing"
    # 6. Compliant delivery rejected by G -> false reject
    adm6 = admit_guard_rule_set(_rule_set(), compliant_samples=[good, _sample(13)], missed_train_errors=[wrong_draft], contract=CONTRACT)
    assert adm6["admitted"] is False and adm6["reason_code"] == "false_reject"


def test_guard_receipt_validation_and_synthesis_mutant_only_path(tmp_path: Path):
    good = _sample(12)
    wrong_draft = {**_sample(13), "stage": "draft", "independent_error": True}
    store = GuardRuleStore(tmp_path / "g")
    rule_doc = {"rules": [{"rule_id": "items_sum_matches_total", "applies_when": {"op": "exists", "path": "output.items"},
                           "assertion": {"op": "equal", "left": {"op": "sum", "path": "output.items[*].amount"}, "right": {"op": "field", "path": "output.total"}},
                           "source": "public contract total consistency", "on_missing": "unknown", "severity": "retry", "violation_code": "total_mismatch"}]}
    res = synthesize_guard_rule_set(
        task_signature=SIG, task_description="d", contract=CONTRACT, contract_sha256="a" * 64, teacher_model="mock",
        student_model="mock-student", student_deployment_fingerprint=FP, train_fold="fold_A", demonstrations=[],
        compliant_samples=[good], missed_train_errors=[wrong_draft], teacher_call_fn=lambda p: json.dumps(rule_doc), rule_store=store,
    )
    assert res["admitted"] is True and res["admission_protocol"] == GUARD_ADMISSION_PROTOCOL
    rs = res["best_rule_set"]
    assert validate_admitted_guard_rule_set(rs, student_deployment_fingerprint=FP, task_signature=SIG, train_fold="fold_A") == []
    assert validate_admitted_guard_rule_set(rs, student_deployment_fingerprint="other") == ["asset_binding_mismatch:student_deployment_fingerprint"]
    # Mutant-only: stored as diagnostic, never active
    res2 = synthesize_guard_rule_set(
        task_signature=SIG, task_description="d", contract=CONTRACT, contract_sha256="a" * 64, teacher_model="mock",
        student_model="mock-student", student_deployment_fingerprint=FP, train_fold="fold_A", demonstrations=[],
        compliant_samples=[good], missed_train_errors=[], teacher_call_fn=lambda p: json.dumps(rule_doc), rule_store=store, max_rounds=1,
    )
    assert res2["admitted"] is False and res2["fallback_to_empty"] is True
    assert res2["history"][0]["status"] == "diagnostic_mutant_only"
    # The earlier admitted v1 stays active; the mutant-only v2 is persisted only as a diagnostic record
    active = store.get_active(student_model="mock-student", student_deployment_fingerprint=FP, task_signature=SIG)
    assert active is not None and active.version == rs.version
    diag = [v for v in store.list_versions(student_model="mock-student", student_deployment_fingerprint=FP, task_signature=SIG) if v.status == "diagnostic_mutant_only"]
    assert len(diag) == 1 and diag[0].admitted is False and diag[0].published is False
    # Legacy receipt (old protocol) is not activatable
    legacy = GuardRuleSet.from_dict({**rs.to_dict(), "admission_results": {"admitted": True, "reason": "admitted"}})
    assert "legacy_admission_protocol" in validate_admitted_guard_rule_set(legacy)


# ------------------------------------------------------------------ Workbench -------------------------------
from kernel.model_registry import ModelRegistryStore, compute_model_config_fingerprint  # noqa: E402
from kernel.retail_samples import DEMO_INPUTS, DEMO_ITEMS, TEACHER_RULES  # noqa: E402
from kernel.repeatable import WorkflowStore  # noqa: E402
from kernel.web import Workbench, make_server  # noqa: E402


def _seed_models(models_path: Path, base_url: str) -> str:
    reg = ModelRegistryStore(models_path)
    reg.upsert_model({"registry_id": "stu-9b", "display_name": "Student 9B", "base_url": base_url, "model_id": "mock-student-9b",
                      "auth_mode": "none", "deployment_location": "local", "privacy_scope": "core", "allowed_roles": ["student", "main"], "thinking_mode": "off"})
    entry = reg.data["models"]["stu-9b"]
    entry["probe_state"] = {"status": "verified", "last_probe": {"status": "verified", "response_model": "mock-student-9b",
                                                                 "native_tools": "verified", "strict_json": "verified"}}
    reg.set_roles(role_bindings={"main": "stu-9b", "student": "stu-9b", "teacher": None})
    reg.save()
    s_entry, s_ep = reg.get_model_and_endpoint("stu-9b")
    return compute_model_config_fingerprint(s_entry, s_ep)


class _MockStudent(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *args):
        return

    def do_GET(self):
        body = json.dumps({"data": [{"id": "mock-student-9b"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        _MockStudent.calls.append({"messages": payload.get("messages"), "has_tools": bool(payload.get("tools"))})
        msg = {"role": "assistant", "content": json.dumps({"items": DEMO_ITEMS})}
        if payload.get("tools"):
            if (payload.get("messages") or [{}])[-1].get("role") == "tool":
                msg = {"role": "assistant", "content": json.dumps({"action": "submit", "status": "completed", "deliverable": _review(), "confidence": "high"})}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "numeric_calc", "arguments": json.dumps({"op": "mul", "values": [2, 1500]})}}]}
        raw = json.dumps({"id": "x", "model": payload.get("model"), "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 110, "completion_tokens": 35, "total_tokens": 145}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _review():
    from kernel.retail_samples import DEMO_REVIEW
    return DEMO_REVIEW


def _wb_evidence(draft_pass, final_pass=None, fp="", sig="retail_after_sales"):
    final_pass = draft_pass if final_pass is None else final_pass
    cases = [{"pair_key": k, "draft_strict_pass": k in draft_pass, "final_strict_pass": k in final_pass, "draft_score": 1.0, "final_score": 1.0,
              "draft_host_admitted": True, "final_host_admitted": True, "draft_false_approval": k not in draft_pass, "final_false_approval": k not in final_pass,
              "draft_unexpected_writes": False, "final_unexpected_writes": False, "draft_duplicate_side_effects": False, "final_duplicate_side_effects": False,
              "draft_lost_user_records": False, "final_lost_user_records": False, "draft_error_class": None, "final_error_class": None} for k in ("tr1", "tr2")]
    return {"evidence_status": "complete", "train_fold": "fold_A", "task_signature": sig, "student_deployment_fingerprint": fp, "input_digest": "d" * 64,
            "policy_version": "1", "expected_case_ids": ["tr1", "tr2"], "cases": cases, "draft_passed_ids": sorted(draft_pass), "final_passed_ids": sorted(final_pass),
            "total": 2, "strict_passed": len(final_pass), "false_approvals": 2 - len(final_pass), "unexpected_writes_cases": 0, "duplicate_side_effects_cases": 0,
            "lost_user_records_cases": 0, "mean_score": len(final_pass) / 2, "diagnoses": [], "failure_snippets": [], "draft_failure_snippets": []}


def _wb_args(root: Path, port: int, models_path: Path):
    return SimpleNamespace(workspace=str(root), workspaces=[], port=port, allow_lan=False, max_steps=8, policy="ask", openai_timeout=15.0,
                           models_path=str(models_path), workflow_offline=False, model=None, api_format="chat_completions", base_url=None, api_key=None,
                           web_access=False, privacy_protection=False)


def _freeze_workflow(ws: Path):
    body = {"name": "retail-adaptive-m431", "family": "retail_after_sales",
            "applicability": {"task_types": ["retail after-sales review"], "path_patterns": sorted(DEMO_INPUTS.keys()), "tool_names": ["read_file", "write_file"]},
            "steps": ["Extract items", "Decide"], "parameters": ["output_path=after_sales_review.json"], "outputs": ["after_sales_review.json"],
            "checks": ["all requests reviewed"], "escalations": ["conflicting_required: hold with 0 writes"],
            "executable": {"kind": "retail_after_sales", "version": 1, "policy_sha256": hashlib.sha256(DEMO_INPUTS["policy.json"].encode()).hexdigest(),
                           "extraction_version": "messages-v1", "steps": ["Extract items", "Decide"], "escalations": [], "rules": TEACHER_RULES}}
    return WorkflowStore(ws).freeze(body)


def _run_task(base, wb, frozen):
    def _api(path, body=None):
        headers = {"X-Kernel-Token": wb.csrf}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    code, job = _api("/api/tasks", {"prompt": "Run adaptive retail", "policy": "ask",
                                    "workflow": {"name": "retail-adaptive-m431", "version": frozen["version"], "sha256": frozen["sha256"], "input_dir": "retail_case"},
                                    "adaptive_routing": True})
    assert code in (200, 202), job
    for _ in range(100):
        _, st = _api(f"/api/tasks/{job['id']}")
        if st.get("approval"):
            _api(f"/api/tasks/{job['id']}/approvals/{st['approval']['id']}", {"allowed": True})
        if st["status"] in {"completed", "failed", "stopped"}:
            return st
        import time
        time.sleep(0.05)
    raise TimeoutError("task did not finish")


def test_workbench_teaching_positive_negative_and_restart(tmp_path: Path):
    _MockStudent.calls = []
    srv = HTTPServer(("127.0.0.1", 0), _MockStudent)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mock_url = f"http://127.0.0.1:{srv.server_port}/v1"
    ws = tmp_path / "ws"
    (ws / "retail_case").mkdir(parents=True)
    for fn, txt in DEMO_INPUTS.items():
        (ws / "retail_case" / fn).write_text(txt, encoding="utf-8")
    models_path = tmp_path / "models.json"
    fp = _seed_models(models_path, mock_url)
    frozen = _freeze_workflow(ws)

    wb = Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=15, workflow_offline=False, models_path=models_path)
    # Real admitted package through the production generator (same binding) -> v1
    res = synthesize_short_teaching_package(
        task_signature="retail_after_sales", task_description="d", contract={"output_paths": ["after_sales_review.json"]}, contract_sha256="a" * 64,
        teacher_model="mock-teacher-glm", student_model="mock-student-9b", student_model_version="unversioned", student_deployment_fingerprint=fp,
        provider="mock", train_fold="fold_A", demonstrations=[], train_cases=[{"id": "tr1"}, {"id": "tr2"}],
        baseline_eval=_wb_evidence({"tr2"}, fp=fp), evaluate_fn=lambda c, p: _wb_evidence({"tr1", "tr2"}, fp=fp),
        teacher_call_fn=lambda p: json.dumps({"decision_rules": ["Always extract exact SKU and quantity from order lines."]}),
        asset_store=wb.teaching_assets,
    )
    assert res["admitted"] is True
    t_pkg = res["best_package"]
    wb.teaching_assets.publish(student_model="mock-student-9b", student_model_version="unversioned", task_signature="retail_after_sales", version=t_pkg.version)
    # Legacy empty shell written the way pre-fix batches did (published flag set directly; the new publish() gate would refuse it).
    # Publishing it unpublishes v1, exactly like the historical store state.
    shell = TeachingPackage(student_model="mock-student-9b", student_model_version="unversioned", student_deployment_fingerprint=fp,
                            task_signature="retail_after_sales", version=t_pkg.version + 1, rendered_text="[Teacher Guidance]",
                            rendered_sha256=hashlib.sha256(b"[Teacher Guidance]").hexdigest(), admitted=True, published=True)
    wb.teaching_assets.save_version(shell, activate=True)
    v1 = wb.teaching_assets.list_versions(student_model="mock-student-9b", student_model_version="unversioned", task_signature="retail_after_sales")[0]
    v1.published = False
    wb.teaching_assets.save_version(v1, activate=False)
    with pytest.raises(ValueError, match="admission gate"):
        wb.teaching_assets.publish(student_model="mock-student-9b", student_model_version="unversioned", task_signature="retail_after_sales", version=shell.version)
    assert wb.teaching_assets.get_active(student_model="mock-student-9b", student_model_version="unversioned", task_signature="retail_after_sales", require_published=True).version == shell.version
    # Admitted G rule (not applicable to the demo deliverable shape) -> host-only
    rule_doc = {"rules": [{"rule_id": "ledger_total_consistent", "applies_when": {"op": "exists", "path": "output.entries"},
                           "assertion": {"op": "equal", "left": {"op": "sum", "path": "output.entries[*].net_expense_cents"}, "right": {"op": "field", "path": "output.total_net_expense_cents"}},
                           "source": "public contract conservation", "on_missing": "unknown", "severity": "retry", "violation_code": "ledger_total_mismatch"}]}
    g_res = synthesize_guard_rule_set(
        task_signature="retail_after_sales", task_description="d", contract={"output_paths": ["out.json"], "top_level_keys": ["entries", "total_net_expense_cents"]},
        contract_sha256="b" * 64, teacher_model="mock-teacher-glm", student_model="mock-student-9b", student_deployment_fingerprint=fp, train_fold="fold_A",
        demonstrations=[], compliant_samples=[{"status": "completed", "writes": {"out.json": json.dumps({"entries": [{"net_expense_cents": 5}], "total_net_expense_cents": 5})}, "inputs": INPUTS}],
        missed_train_errors=[{"response": {"status": "completed", "writes": {"out.json": json.dumps({"entries": [{"net_expense_cents": 5}], "total_net_expense_cents": 9})}}, "inputs": INPUTS, "stage": "draft", "independent_error": True}],
        teacher_call_fn=lambda p: json.dumps(rule_doc), rule_store=wb.guard_rules,
    )
    assert g_res["admitted"] is True
    wb.guard_rules.publish(student_model="mock-student-9b", student_deployment_fingerprint=fp, task_signature="retail_after_sales", version=g_res["best_rule_set"].version)

    server = make_server(wb, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # Positive: the latest published version is a legacy shell -> skipped; validated v1 injected with identical hash
        st = _run_task(base, wb, frozen)
        assert st["status"] == "completed", st
        ad = st["workflow_summary"]["adaptive_summary"]
        assert ad["teaching_active"] is True and ad["teaching_version"] == t_pkg.version
        assert ad["teaching_skip_reason"] == ""
        assert {r["reason"] for r in ad["asset_rejections"] if r["asset_kind"] == "teaching"} == {"no_actionable_rule"}
        assert ad["injected_teaching_sha256"] == t_pkg.rendered_sha256
        assert ad["guard_rules_active"] is True and ad["guard_rules_sha256"] == g_res["best_rule_set"].rules_sha256
        prompts = [json.dumps(c["messages"], ensure_ascii=False) for c in _MockStudent.calls]
        assert any(t_pkg.rendered_text.replace("\n", "\\n") in p or t_pkg.rendered_text in p for p in prompts)
        assert all("ledger_total_consistent" not in p and "net_expense_cents" not in p for p in prompts), "G body leaked to Student"
        assert "[TEACHER_GUIDANCE sha256=" in prompts[0]
        # Negative: tamper the cached text on disk -> new Workbench (restart) must not revive it; task still runs without T
        disk = next((ws / ".kernel" / "teaching_assets").glob("*.json"))
        doc = json.loads(disk.read_text("utf-8"))
        for v in doc["versions"]:
            v["rendered_text"] = "[Teacher Guidance]\nRules: TAMPERED"
            v["rendered_sha256"] = hashlib.sha256(b"[Teacher Guidance]\nRules: TAMPERED").hexdigest()
        disk.write_text(json.dumps(doc), encoding="utf-8")
        wb2 = Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=15, workflow_offline=False, models_path=models_path)
        found_t, found_g = wb2._find_active_assets("retail_after_sales", student_model="mock-student-9b", student_fingerprint=fp)
        assert found_t is None and found_g is not None
        assert {r["reason"] for r in wb2._asset_rejection_reasons if r["asset_kind"] == "teaching"} == {"no_actionable_rule", "cache_mismatch"}
        (ws / "after_sales_review.json").unlink(missing_ok=True)
        # Restart: the new Workbench instance serves the task; the tampered asset must not come back to life
        server.shutdown()
        server.server_close()
        server = make_server(wb2, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        calls_before = len(_MockStudent.calls)
        st2 = _run_task(base, wb2, frozen)
        assert st2["status"] == "completed", st2
        ad2 = st2["workflow_summary"]["adaptive_summary"]
        assert ad2["teaching_active"] is False and ad2["injected_teaching_sha256"] is None
        assert ad2["teaching_skip_reason"].startswith("no_validated_teaching_asset:")
        new_prompts = [json.dumps(c["messages"], ensure_ascii=False) for c in _MockStudent.calls[calls_before:]]
        assert new_prompts and all("[Teacher Guidance]" not in p and "TAMPERED" not in p for p in new_prompts), "empty title or tampered text injected"
    finally:
        server.shutdown()
        server.server_close()
        srv.shutdown()
        srv.server_close()
