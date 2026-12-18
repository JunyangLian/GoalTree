"""M4.3.1 defect reproduction (test-first). Each test pins the NEW expected behaviour against the
production entry points that existed before the fix, so that running this file on the pre-fix code
fails on assertions (not on imports). Offline: mock Teacher/Student only."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_teacher import synthesize_short_teaching_package  # noqa: E402
from kernel.guard_rules import GuardRuleSet, admit_guard_rule_set, compile_guard_rule_list  # noqa: E402
from kernel.teaching_assets import TeachingAssetStore, TeachingPackage, render_short_teaching_package  # noqa: E402

CONTRACT = {"output_paths": ["out.json"], "top_level_keys": ["items", "total"]}
OLD_STYLE_BASELINE = {"strict_passed": 0, "false_approvals": 0, "mean_score": 20.0, "diagnoses": [], "failure_snippets": []}


def _run_synth(*, teacher_replies: list[str], evaluate_fn, baseline=None, store=None):
    prompts: list[str] = []
    replies = list(teacher_replies)
    base = baseline or OLD_STYLE_BASELINE
    train_cases = [{"case_id": k} for k in (base.get("expected_case_ids") or ["t1", "t2"])]

    def _teacher(prompt: str) -> str:
        prompts.append(prompt)
        return replies.pop(0) if replies else "{}"

    res = synthesize_short_teaching_package(
        task_signature="synthetic_ledger",
        task_description="desc",
        contract=CONTRACT,
        contract_sha256="a" * 64,
        teacher_model="mock-teacher",
        student_model="mock-student",
        student_model_version="v1",
        student_deployment_fingerprint="fp_1",
        provider="mock",
        train_fold="fold_A",
        demonstrations=[],
        train_cases=train_cases,
        baseline_eval=base,
        evaluate_fn=evaluate_fn,
        teacher_call_fn=_teacher,
        asset_store=store or TeachingAssetStore(None),
    )
    return res, prompts


def _case(key, *, d_pass, f_pass=None, d_fa=False, f_fa=False):
    f_pass = d_pass if f_pass is None else f_pass
    return {
        "pair_key": key,
        "draft_strict_pass": d_pass, "draft_false_approval": d_fa,
        "draft_unexpected_writes": False, "draft_duplicate_side_effects": False, "draft_lost_user_records": False,
        "draft_score": 100.0 if d_pass else 0.0, "draft_host_admitted": True, "draft_error_class": None,
        "final_strict_pass": f_pass, "final_false_approval": f_fa,
        "final_unexpected_writes": False, "final_duplicate_side_effects": False, "final_lost_user_records": False,
        "final_score": 100.0 if f_pass else 0.0, "final_host_admitted": True,
        "triggered_native": d_pass != f_pass, "final_error_class": None,
    }


def _evidence(cases, *, mean=None):
    return {
        "evidence_status": "complete",
        "train_fold": "fold_A",
        "task_signature": "synthetic_ledger",
        "student_deployment_fingerprint": "fp_1",
        "input_digest": "d" * 64,
        "policy_version": "1",
        "expected_case_ids": [c["pair_key"] for c in cases],
        "cases": cases,
        "total": len(cases),
        "strict_passed": sum(c["final_strict_pass"] for c in cases),
        "false_approvals": sum(c["final_false_approval"] for c in cases),
        "unexpected_writes_cases": 0,
        "duplicate_side_effects_cases": 0,
        "lost_user_records_cases": sum(c["final_lost_user_records"] for c in cases),
        "mean_score": float(mean if mean is not None else sum(c["final_score"] for c in cases) / max(1, len(cases))),
        "diagnoses": [],
        "failure_snippets": [],
        "draft_failure_snippets": [],
        "draft_passed_ids": [c["pair_key"] for c in cases if c["draft_strict_pass"]],
        "final_passed_ids": [c["pair_key"] for c in cases if c["final_strict_pass"]],
    }


# ---------------------------------------------------------------- T structure -------------------------------
def test_defect_string_as_list_must_be_rejected():
    """Old: list("Check totals") -> per-character 'rules' admitted on mean-score gain."""
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": "Check totals carefully"})],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 1, "false_approvals": 0, "mean_score": 95.0},
    )
    assert res["admitted"] is False, res["history"]
    assert any(h.get("error_code") == "string_as_list" for h in res["history"]), res["history"]


def test_defect_empty_shell_must_be_rejected():
    """Old: {} renders to a bare '[Teacher Guidance]' title and is admitted on mean-score gain."""
    store = TeachingAssetStore(None)
    res, _ = _run_synth(
        teacher_replies=["{}"],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 1, "false_approvals": 0, "mean_score": 95.0},
        store=store,
    )
    assert res["admitted"] is False, res["history"]
    assert res["best_package"] is None
    assert any(h.get("error_code") == "no_actionable_rule" for h in res["history"]), res["history"]
    for rec in store.list_all_records():
        assert rec["rendered_text"].removeprefix("[Teacher Guidance]").strip() != "", "empty shell was persisted"


def test_defect_unknown_key_must_be_rejected():
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Check totals"], "answer_key": {"t1": 42}})],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 1, "false_approvals": 0, "mean_score": 95.0},
    )
    assert res["admitted"] is False, res["history"]
    assert any(h.get("error_code") == "unknown_keys" for h in res["history"]), res["history"]


def test_defect_overlength_must_not_be_hard_cut():
    """Old: compression reply still too long -> rendered[:1197] + '...' and admitted."""
    huge = json.dumps({"decision_rules": [f"Rule number {i} " + "detail " * 12 for i in range(30)]})
    res, prompts = _run_synth(
        teacher_replies=[huge, huge],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 1, "false_approvals": 0, "mean_score": 95.0},
    )
    assert res["admitted"] is False, res["history"]
    assert res["best_package"] is None
    assert any(h.get("error_code") == "overlength_after_compaction" for h in res["history"]), res["history"]
    for h in res["history"]:
        assert not str(h.get("rendered_tail", "")).endswith("..."), h


def test_defect_compaction_prompt_must_include_structured_fields_and_schema():
    huge = json.dumps({"decision_rules": [f"Rule number {i} " + "detail " * 12 for i in range(30)]})
    _, prompts = _run_synth(
        teacher_replies=[huge, json.dumps({"decision_rules": ["Keep totals exact"]})],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 0, "false_approvals": 0, "mean_score": 0.0},
    )
    assert len(prompts) >= 2, prompts
    compaction = prompts[1]
    assert '"decision_rules"' in compaction, "compaction prompt must carry the ORIGINAL structured fields"
    assert '"type": "object"' in compaction or '"type":"object"' in compaction, "compaction prompt must carry the JSON Schema"
    assert "1200" in compaction


# ---------------------------------------------------------------- T admission ------------------------------
def test_defect_missing_passed_ids_is_evidence_incomplete_not_gain():
    """Old: producer returned no passed_ids -> treated as empty set -> mean-score alone admitted."""
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Keep totals exact"], "self_check": ["Re-add amounts"]})],
        evaluate_fn=lambda cases, pkg: {"strict_passed": 1, "false_approvals": 0, "mean_score": 95.0},
    )
    assert res["admitted"] is False, res["history"]
    assert any("evidence_incomplete" in str(h.get("reason", "")) for h in res["history"]), res["history"]


def test_defect_mean_score_only_gain_must_not_admit():
    base = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False)], mean=40.0)
    cand = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False)], mean=90.0)
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Keep totals exact"]})],
        evaluate_fn=lambda cases, pkg: cand,
        baseline=base,
    )
    assert res["admitted"] is False, res["history"]
    assert any(h.get("reason_code") == "no_draft_fix" for h in res["history"]), res["history"]


def test_defect_fa_swap_must_be_rejected():
    """FA disappears on t1 but appears on t2: totals equal, per-case new severe error -> reject."""
    base = _evidence([_case("t1", d_pass=False, d_fa=True), _case("t2", d_pass=True)])
    cand = _evidence([_case("t1", d_pass=True), _case("t2", d_pass=True, d_fa=True)])
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Keep totals exact"]})],
        evaluate_fn=lambda cases, pkg: cand,
        baseline=base,
    )
    assert res["admitted"] is False, res["history"]
    assert any(str(h.get("reason_code", "")).startswith("new_severe_error") for h in res["history"]), res["history"]


def test_defect_native_only_rescue_must_be_rejected():
    """Draft unchanged (0 fixed), final +1 only via native retry -> not a T effect."""
    base = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False)])
    cand = _evidence([_case("t1", d_pass=False, f_pass=True), _case("t2", d_pass=False)])
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Keep totals exact"]})],
        evaluate_fn=lambda cases, pkg: cand,
        baseline=base,
    )
    assert res["admitted"] is False, res["history"]
    assert any(h.get("reason_code") == "no_draft_fix" for h in res["history"]), res["history"]
    assert any(h.get("native_only_rescue") is True for h in res["history"]), res["history"]


def test_defect_final_regression_must_be_rejected():
    """Draft +1, but two native rescues that previously succeeded now fail: final strict count drops."""
    base = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False, f_pass=True), _case("t3", d_pass=False, f_pass=True)])
    cand = _evidence([_case("t1", d_pass=True), _case("t2", d_pass=False), _case("t3", d_pass=False)])
    res, _ = _run_synth(
        teacher_replies=[json.dumps({"decision_rules": ["Keep totals exact"]})],
        evaluate_fn=lambda cases, pkg: cand,
        baseline=base,
    )
    assert res["admitted"] is False, res["history"]
    assert any(h.get("reason_code") == "final_strict_decreased" for h in res["history"]), res["history"]


# ---------------------------------------------------------------- T loader ---------------------------------
def _valid_pkg(**over):
    kw = dict(
        student_model="mock-student", student_model_version="v1", student_deployment_fingerprint="fp_1",
        task_signature="synthetic_ledger", decision_rules=["Keep totals exact"], stop_conditions=[],
        common_mistakes=[], self_check=[], positive_examples=[], negative_examples=[],
        rendered_text="", rendered_sha256="", admitted=True, published=True, status="frozen",
    )
    kw.update(over)
    return TeachingPackage(**kw)


def test_defect_loader_must_not_trust_cached_empty_shell():
    pkg = _valid_pkg(decision_rules=[], rendered_text="[Teacher Guidance]",
                     rendered_sha256=hashlib.sha256(b"[Teacher Guidance]").hexdigest())
    with pytest.raises(ValueError):
        render_short_teaching_package(pkg)


def test_defect_loader_must_detect_cache_tamper():
    pkg = _valid_pkg(rendered_text="[Teacher Guidance]\nRules: TAMPERED RULE",
                     rendered_sha256=hashlib.sha256(b"[Teacher Guidance]\nRules: TAMPERED RULE").hexdigest())
    with pytest.raises(ValueError):
        render_short_teaching_package(pkg)


# ---------------------------------------------------------------- G admission ------------------------------
def _rule_set():
    rules = compile_guard_rule_list([{
        "rule_id": "items_sum_matches_total",
        "applies_when": {"op": "exists", "path": "output.items"},
        "assertion": {"op": "equal", "left": {"op": "sum", "path": "output.items[*].amount"}, "right": {"op": "field", "path": "output.total"}},
        "source": "public contract total consistency",
        "on_missing": "unknown", "severity": "retry", "violation_code": "total_mismatch",
    }])
    return GuardRuleSet(rules=rules, task_signature="synthetic_ledger", contract_sha256="a" * 64)


INPUTS = {"data.json": json.dumps({"rows": [{"amount": 5}, {"amount": 7}]})}


def _sample(total, **over):
    s = {"status": "completed", "writes": {"out.json": json.dumps({"items": [{"amount": 5}, {"amount": 7}], "total": total})}, "inputs": INPUTS, "kind": "delivery"}
    s.update(over)
    return s


def test_defect_guard_must_not_admit_on_mutants_alone():
    adm = admit_guard_rule_set(_rule_set(), compliant_samples=[_sample(12)], missed_train_errors=[], contract=CONTRACT)
    assert adm["admitted"] is False, adm
    assert adm.get("status") == "mutant_only"
    assert adm["mutants_caught_beyond_base"] >= 1


def test_defect_guard_must_not_count_final_only_failures():
    err = {**_sample(13), "stage": "final", "independent_error": True, "source": "train_final"}
    adm = admit_guard_rule_set(_rule_set(), compliant_samples=[_sample(12)], missed_train_errors=[err], contract=CONTRACT)
    assert adm["admitted"] is False, adm
    assert adm.get("incremental_correct_rejects", 0) == 0


def test_defect_guard_must_not_admit_without_compliant_controls():
    err = {**_sample(13), "stage": "draft", "independent_error": True, "source": "train_draft"}
    adm = admit_guard_rule_set(_rule_set(), compliant_samples=[], missed_train_errors=[err], contract=CONTRACT)
    assert adm["admitted"] is False, adm
    assert adm.get("reason_code") == "controls_missing"


def test_defect_guard_must_not_count_hit_without_independent_error():
    err = {**_sample(13), "stage": "draft", "independent_error": False, "source": "train_draft"}
    adm = admit_guard_rule_set(_rule_set(), compliant_samples=[_sample(12)], missed_train_errors=[err], contract=CONTRACT)
    assert adm["admitted"] is False, adm
    assert adm.get("incremental_false_rejects", 0) == 1


def test_guard_real_incremental_draft_reject_is_counted_once_per_draft():
    err = {**_sample(13), "stage": "draft", "independent_error": True, "source": "train_draft", "pair_key": "t1"}
    adm = admit_guard_rule_set(_rule_set(), compliant_samples=[_sample(12)], missed_train_errors=[err], contract=CONTRACT)
    assert adm["incremental_correct_rejects"] == 1
    assert adm["admitted"] is True
