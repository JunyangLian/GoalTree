"""M4.3.4: versioned kept-entries candidate policy for short teaching (test-first, offline mock Teacher/Student only).

Policy m4.3.4-kept-entries-v1 activates ONLY when, after the single compaction attempt, every remaining dropped
entry is a positive/negative example and the four core fields are fully kept. The candidate is then built from the
entries whole-entry selection actually kept, re-validated, re-rendered with zero drops and leakage-checked on both
the original and the final fields before it may enter per-case training scoring. The strict policy and the loader
stay unchanged: a package that still needs drops is still rejected.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_teacher import (  # noqa: E402
    T_CANDIDATE_POLICY_KEPT,
    T_CANDIDATE_POLICY_STRICT,
    synthesize_short_teaching_package,
)
from kernel.teaching_assets import (  # noqa: E402
    MAX_SHORT_TEACHING_CHARS,
    SHORT_TEACHING_CORE_FIELDS,
    TeachingAssetStore,
    TeachingPackage,
    TeachingStructureError,
    kept_entries_candidate,
    load_admitted_short_teaching,
    render_short_teaching_fields,
    render_short_teaching_package,
    select_short_teaching_entries,
    validate_short_teaching_fields,
)

CONTRACT = {"output_paths": ["out.json"], "top_level_keys": ["items", "total"]}
FP, SIG = "fp_1", "synthetic_ledger"


# ------------------------------------------------------------------ fixtures -----------------------------------------
def _fields(*, core_scale: float = 1.6, extra_examples: int = 0, self_check_extra: int = 0) -> dict:
    """A package whose full render exceeds 1200 chars while the four core fields alone fit comfortably."""
    n = lambda k: int(k * core_scale)  # noqa: E731
    return {
        "decision_rules": [f"规则{i}：" + "核对" * n(25) for i in range(3)],
        "stop_conditions": [f"停止{i}：" + "缺失" * n(20) for i in range(2)],
        "common_mistakes": [f"错误{i}：" + "遗漏" * n(25) for i in range(3)],
        "self_check": ["检查" * n(20)] * (3 + self_check_extra),
        "positive_examples": [{"pattern": "模式" * 30, "expected_snippet": {"total": 1}}] * (1 + extra_examples),
        "negative_examples": [{"wrong": "错" * 40, "correction": "对" * 40}] * (1 + extra_examples),
    }


def _case(key, *, d_pass, f_pass=None):
    f_pass = d_pass if f_pass is None else f_pass
    return {
        "pair_key": key,
        "draft_strict_pass": d_pass, "draft_false_approval": False,
        "draft_unexpected_writes": False, "draft_duplicate_side_effects": False, "draft_lost_user_records": False,
        "draft_score": 100.0 if d_pass else 0.0, "draft_host_admitted": True, "draft_error_class": None,
        "final_strict_pass": f_pass, "final_false_approval": False,
        "final_unexpected_writes": False, "final_duplicate_side_effects": False, "final_lost_user_records": False,
        "final_score": 100.0 if f_pass else 0.0, "final_host_admitted": True,
        "triggered_native": d_pass != f_pass, "final_error_class": None,
    }


def _evidence(cases) -> dict:
    return {
        "evidence_status": "complete", "train_fold": "fold_A", "task_signature": SIG, "student_deployment_fingerprint": FP,
        "input_digest": "d" * 64, "policy_version": "1", "expected_case_ids": [c["pair_key"] for c in cases], "cases": cases,
        "total": len(cases), "strict_passed": sum(c["final_strict_pass"] for c in cases),
        "false_approvals": 0, "unexpected_writes_cases": 0, "duplicate_side_effects_cases": 0, "lost_user_records_cases": 0,
        "mean_score": sum(c["final_score"] for c in cases) / max(1, len(cases)), "diagnoses": [], "failure_snippets": [],
        "draft_failure_snippets": [], "draft_passed_ids": [c["pair_key"] for c in cases if c["draft_strict_pass"]],
        "final_passed_ids": [c["pair_key"] for c in cases if c["final_strict_pass"]],
    }


BASELINE = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False)])
CANDIDATE_GAIN = _evidence([_case("t1", d_pass=True), _case("t2", d_pass=False)])
CANDIDATE_NO_GAIN = _evidence([_case("t1", d_pass=False), _case("t2", d_pass=False)])


def _run_synth(*, teacher_replies: list[str], evaluate_fn, store=None, policy: str = T_CANDIDATE_POLICY_KEPT,
               forbidden_eval_case_ids=None):
    prompts: list[str] = []
    replies = list(teacher_replies)
    scored: list[dict] = []

    def _teacher(prompt: str) -> str:
        prompts.append(prompt)
        return replies.pop(0) if replies else "{}"

    def _evaluate(cases, pkg):
        scored.append(pkg.to_dict())
        return evaluate_fn(cases, pkg)

    res = synthesize_short_teaching_package(
        task_signature=SIG, task_description="desc", contract=CONTRACT, contract_sha256="a" * 64,
        teacher_model="mock-teacher", student_model="mock-student", student_model_version="v1",
        student_deployment_fingerprint=FP, provider="mock", train_fold="fold_A", demonstrations=[],
        train_cases=[{"case_id": "t1"}, {"case_id": "t2"}], baseline_eval=BASELINE, evaluate_fn=_evaluate,
        teacher_call_fn=_teacher, asset_store=store or TeachingAssetStore(None), max_rounds=2,
        forbidden_eval_case_ids=forbidden_eval_case_ids, candidate_policy=policy,
    )
    return res, prompts, scored


# ------------------------------------------------------------------ selection API -----------------------------------
def test_selection_reports_full_and_kept_lengths_and_reasons():
    fields = validate_short_teaching_fields(_fields(extra_examples=2))
    kept, dropped, info = select_short_teaching_entries(fields)
    assert info["full_chars"] > MAX_SHORT_TEACHING_CHARS and info["chars"] <= MAX_SHORT_TEACHING_CHARS
    assert info["dropped_total"] == sum(v["count"] for v in dropped.values())
    assert set(dropped) <= {"positive_examples", "negative_examples"}, dropped
    assert any(v["reason"] == "field_cap" for v in dropped.values()), dropped
    assert all(len(kept[f]) == len(fields[f]) for f in SHORT_TEACHING_CORE_FIELDS)
    text, render_info = render_short_teaching_fields(fields)
    assert text.count("\n") >= 4 and render_info["chars"] == info["chars"] == len(text)


def test_kept_entries_candidate_keeps_core_and_drops_only_examples():
    fields = validate_short_teaching_fields(_fields(extra_examples=1))
    kept, audit = kept_entries_candidate(fields)
    assert audit["status"] == "kept_entries_candidate" and audit["policy"] == "m4.3.4-kept-entries-v1"
    assert kept is not None and all(kept[f] == fields[f] for f in SHORT_TEACHING_CORE_FIELDS)
    assert set(audit["dropped"]) <= {"positive_examples", "negative_examples"}
    assert audit["original_fields_digest"] != audit["kept_fields_digest"]
    assert audit["full_chars"] > MAX_SHORT_TEACHING_CHARS >= audit["kept_chars"]
    text, info = render_short_teaching_fields(validate_short_teaching_fields(kept))
    assert info["dropped_total"] == 0 and len(text) == audit["kept_chars"]
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == audit["text_sha256"]


def test_kept_entries_candidate_rejects_when_a_core_field_is_dropped():
    fields = validate_short_teaching_fields(_fields(core_scale=2, self_check_extra=4))
    kept, audit = kept_entries_candidate(fields)
    assert kept is None and audit["status"] == "rejected_core_entries_dropped"
    assert set(audit["core_dropped"]) & set(SHORT_TEACHING_CORE_FIELDS)
    assert audit["candidate_built"] is False


def test_kept_entries_candidate_rejects_single_overlong_core_entry():
    fields = validate_short_teaching_fields({"decision_rules": ["x" * (MAX_SHORT_TEACHING_CHARS + 5)], "self_check": ["c"]})
    kept, audit = kept_entries_candidate(fields)
    assert kept is None and audit["status"] == "rejected_core_entries_dropped"
    assert "decision_rules" in audit["core_dropped"] and audit["dropped"]["decision_rules"]["reason"] == "budget"


def test_kept_entries_candidate_rejects_empty_shell():
    with pytest.raises(TeachingStructureError) as exc:
        kept_entries_candidate({"decision_rules": [], "stop_conditions": []})
    assert exc.value.code == "no_actionable_rule"


def test_kept_entries_candidate_without_drops_is_not_needed():
    fields = validate_short_teaching_fields({"decision_rules": ["Keep totals exact"], "self_check": ["Re-add amounts"]})
    kept, audit = kept_entries_candidate(fields)
    assert audit["status"] == "not_needed" and kept == validate_short_teaching_fields(fields)


# ------------------------------------------------------------------ synthesizer -------------------------------------
def test_strict_policy_still_rejects_example_only_drops_before_scoring():
    big, compacted = json.dumps(_fields(extra_examples=1)), json.dumps(_fields(extra_examples=1))
    res, prompts, scored = _run_synth(teacher_replies=[big, compacted, big, compacted], evaluate_fn=lambda c, p: CANDIDATE_GAIN,
                                      policy=T_CANDIDATE_POLICY_STRICT)
    assert res["admitted"] is False and scored == []
    assert all(h.get("error_code") == "overlength_after_compaction" for h in res["history"]), res["history"]


def test_kept_policy_builds_candidate_from_kept_entries_and_enters_scoring():
    big, compacted = json.dumps(_fields(extra_examples=1)), json.dumps(_fields(extra_examples=1))
    store = TeachingAssetStore(None)
    res, prompts, scored = _run_synth(teacher_replies=[big, compacted], evaluate_fn=lambda c, p: CANDIDATE_GAIN, store=store)
    assert len(scored) == 1, "the kept-entries candidate must reach per-case training scoring exactly once"
    assert res["admitted"] is True and res["best_package"] is not None
    h = res["history"][0]
    assert h["status"] == "admitted_best" and h["draft_fixed"] == 1 and h["new_severe_errors"] == []
    comp = h["compaction"]
    assert comp["status"] == "kept_entries_candidate" and comp["candidate_policy"] == T_CANDIDATE_POLICY_KEPT
    assert comp["selection"]["original_fields_digest"] != comp["selection"]["kept_fields_digest"]
    assert set(comp["selection"]["dropped"]) <= {"positive_examples", "negative_examples"}
    pkg = res["best_package"]
    assert pkg.candidate_policy == T_CANDIDATE_POLICY_KEPT
    assert all(len(getattr(pkg, f)) == len(_fields()[f]) for f in SHORT_TEACHING_CORE_FIELDS)
    text, sha = render_short_teaching_package(pkg)
    assert len(text) <= MAX_SHORT_TEACHING_CHARS and sha == pkg.rendered_sha256 == comp["selection"]["text_sha256"]
    assert pkg.admission_receipt["candidate_policy"] == T_CANDIDATE_POLICY_KEPT
    assert pkg.admission_receipt["selection"]["status"] == "kept_entries_candidate"
    # scoring, storage and reload all use the same kept fields
    rec = next(r for r in store.list_all_records() if r.get("status") in ("active", "frozen"))
    assert rec["decision_rules"] == list(pkg.decision_rules) and rec["rendered_sha256"] == sha


def test_kept_policy_rejects_when_compaction_still_drops_a_core_field():
    big = json.dumps(_fields(extra_examples=1))
    compacted = json.dumps(_fields(self_check_extra=6, extra_examples=1))   # self_check cannot fit -> core drop
    res, prompts, scored = _run_synth(teacher_replies=[big, compacted, big, compacted], evaluate_fn=lambda c, p: CANDIDATE_GAIN)
    assert res["admitted"] is False and scored == []
    codes = [h.get("error_code") for h in res["history"]]
    assert codes == ["core_entries_dropped_after_compaction"] * 2, res["history"]
    for h in res["history"]:
        assert "self_check" in h["compaction"]["selection"]["core_dropped"]


def test_kept_policy_scoring_without_gain_rolls_back_and_never_activates():
    big, compacted = json.dumps(_fields(extra_examples=1)), json.dumps(_fields(extra_examples=1))
    store = TeachingAssetStore(None)
    res, _, scored = _run_synth(teacher_replies=[big, compacted, big, compacted], evaluate_fn=lambda c, p: CANDIDATE_NO_GAIN, store=store)
    assert len(scored) == 2 and res["admitted"] is False and res["best_package"] is None
    assert all(h["status"] == "rejected_no_gain_or_regression" for h in res["history"])
    assert not [r for r in store.list_all_records() if r.get("status") in ("active", "frozen")]


def test_kept_policy_rejects_unknown_policy():
    with pytest.raises(ValueError):
        _run_synth(teacher_replies=["{}"], evaluate_fn=lambda c, p: CANDIDATE_GAIN, policy="m9.9-unknown")


def test_leakage_in_original_fields_is_rejected_even_if_the_entry_was_dropped():
    leaked = _fields(extra_examples=1)
    leaked["positive_examples"].append({"pattern": "EVAL-SECRET-42 " + "模式" * 10, "expected_snippet": {"x": 1}})
    big, compacted = json.dumps(leaked), json.dumps(leaked)
    res, _, scored = _run_synth(teacher_replies=[big, compacted, big, compacted], evaluate_fn=lambda c, p: CANDIDATE_GAIN,
                                forbidden_eval_case_ids={"EVAL-SECRET-42"})
    assert res["admitted"] is False and scored == []
    assert all(h.get("status") == "rejected_leakage" and h.get("stage") == "selection" for h in res["history"]), res["history"]


def test_compaction_prompt_reports_full_length_kept_length_and_reasons():
    big = json.dumps(_fields(extra_examples=2))
    _, prompts, _ = _run_synth(teacher_replies=[big, json.dumps({"decision_rules": ["Keep totals exact"]})],
                               evaluate_fn=lambda c, p: CANDIDATE_NO_GAIN, policy=T_CANDIDATE_POLICY_STRICT)
    compaction = prompts[1]
    _, _, info = select_short_teaching_entries(validate_short_teaching_fields(_fields(extra_examples=2)))
    assert f"full render of {info['full_chars']} characters" in compaction
    assert f"keeps {info['chars']} characters" in compaction
    assert "field_cap" in compaction and "budget" in compaction
    assert f"{info['chars']} characters, exceeding" not in compaction, "kept length within budget must not be called overlength"


# ------------------------------------------------------------------ loader / reload ---------------------------------
def _admitted_package(store_dir: Path) -> tuple[TeachingPackage, str]:
    big, compacted = json.dumps(_fields(extra_examples=1)), json.dumps(_fields(extra_examples=1))
    store = TeachingAssetStore(store_dir)
    res, _, _ = _run_synth(teacher_replies=[big, compacted], evaluate_fn=lambda c, p: CANDIDATE_GAIN, store=store)
    assert res["admitted"]
    pkg = store.get_active(student_model="mock-student", student_model_version="v1", task_signature=SIG)
    assert pkg is not None and pkg.version == res["best_package"].version
    return res["best_package"], pkg.rendered_sha256


def test_kept_candidate_reloads_identically_from_disk(tmp_path):
    pkg, sha = _admitted_package(tmp_path)
    reloaded = TeachingAssetStore(tmp_path).get_active(student_model="mock-student", student_model_version="v1", task_signature=SIG)
    assert reloaded is not None and reloaded.rendered_sha256 == sha and reloaded.candidate_policy == T_CANDIDATE_POLICY_KEPT
    text, sha2, reason = load_admitted_short_teaching(reloaded, student_deployment_fingerprint=FP, task_signature=SIG,
                                                      train_fold="fold_A", contract_sha256="a" * 64, policy_version="1", require_runtime_binding=True)
    assert reason is None and sha2 == sha and text == pkg.rendered_text


def test_loader_still_rejects_an_old_package_that_needs_drops(tmp_path):
    fields = validate_short_teaching_fields(_fields(extra_examples=1))
    old = TeachingPackage(student_model="mock-student", student_model_version="v1", student_deployment_fingerprint=FP, task_signature=SIG,
                          decision_rules=fields["decision_rules"], stop_conditions=fields["stop_conditions"], common_mistakes=fields["common_mistakes"],
                          self_check=fields["self_check"], positive_examples=fields["positive_examples"], negative_examples=fields["negative_examples"],
                          contract_sha256="a" * 64, train_fold="fold_A", policy_version="1", admitted=True)
    old.recompute_sha256()
    text, sha, reason = load_admitted_short_teaching(old, require_runtime_binding=True, student_deployment_fingerprint=FP, task_signature=SIG)
    assert text is None and reason == "overlength"
