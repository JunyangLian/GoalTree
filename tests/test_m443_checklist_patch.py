"""M4.4.3 tests: checklist validation, scope-first verifier, counter-evidence critic, restricted patch apply/rollback."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.independent_review_m443 import (  # noqa: E402
    RISK_POLICY,
    apply_m443_critic,
    apply_restricted_patch,
    build_checklist_prompt,
    build_checklist_verifier_prompt,
    build_m443_critic_prompt,
    build_patch_prompt,
    decide_risk_m443,
    parse_checklist_reply,
    parse_m443_verifier_reply,
    parse_patch_reply,
    run_checklist_review_m443,
    validate_m443_findings,
)

TASK = "Return JSON with items. When params.include_skip is false, exclude records with kind=skip."
CONTRACT = {"output_paths": ["o.json"], "top_level_keys": ["items"], "schema_summary": json.dumps({"items": [{"id": "A", "kind": "keep", "value": 1}]})}
INPUTS = {"params.json": json.dumps({"include_skip": False}), "data.json": json.dumps({"items": [{"id": "A", "kind": "keep"}, {"id": "B", "kind": "skip"}]})}
REQUEST = {"prompt": TASK, "contract": CONTRACT, "inputs": INPUTS, "output_paths": ["o.json"]}
CHECKLIST = {"checklist_version": "m443-checklist-v1", "checklist_sha256": "c" * 64,
             "items": [{"id": "C1", "applies_when": "params.include_skip is false", "input_sources": ["params.json", "data.json"],
                        "constraint": "exclude records with kind=skip from items", "failure_paths": ["items[i].kind"], "legal_exceptions": []}],
             "unknowns": []}


def _resp(items):
    return {"status": "completed", "reason": None, "writes": {"o.json": json.dumps({"items": items})}}


def _scope_proof(**over):
    p = {"condition_field": "kind", "condition_value": "skip", "param_file": "params.json", "param_path": "include_skip",
         "param_expected": False, "rule_source": "task.md", "rule_excerpt": "When params.include_skip is false, exclude records with kind=skip"}
    p.update(over)
    return p


# ------------------------------------------------------------------ checklist ----------------------------------------
def test_checklist_parse_valid_and_rejects_bad_sources_code_or_case_ids():
    good = {"checklist_version": "m443-checklist-v1", "items": [
        {"id": "C1", "applies_when": "when include param is false", "input_sources": ["params.json", "task.md"],
         "constraint": "exclude out-of-scope records", "failure_paths": ["items[i].kind"], "legal_exceptions": ["when include param is true"]}],
            "unknowns": []}
    cl, err = parse_checklist_reply(json.dumps(good), input_names=["params.json", "data.json"])
    assert cl is not None and err is None and cl["checklist_sha256"]
    bad_src = {**good, "items": [{**good["items"][0], "input_sources": ["unknown.json"]}]}
    assert parse_checklist_reply(json.dumps(bad_src), input_names=["params.json"])[0] is None
    bad_code = {**good, "items": [{**good["items"][0], "constraint": "run eval(x)"}]}
    assert parse_checklist_reply(json.dumps(bad_code), input_names=["params.json"])[0] is None
    bad_id = {**good, "items": [{**good["items"][0], "constraint": "check exp_dev_02 answer"}]}
    assert parse_checklist_reply(json.dumps(bad_id), input_names=["params.json"])[0] is None
    prompt = build_checklist_prompt(task_prompt=TASK, contract=CONTRACT, demo={"deliverable": {"items": []}}, train_error_summary={}, input_names=["params.json"])
    assert "VERIFICATION CHECKLIST" in prompt and "failure_paths" in prompt


# ------------------------------------------------------------------ restricted patch --------------------------------
def test_scope_patch_depends_on_public_param_and_removes_only_target_record():
    cand = _resp([{"id": "A", "kind": "keep"}, {"id": "B", "kind": "skip"}])
    patch = {"protocol": "m443-patch-v1", "operation": "remove_record", "target_path": "items[1]",
             "old_value_summary": "B kind skip", "proposed_value": None, "reason": "public param excludes skip record",
             "source_ref": "data.json", "source_excerpt": "\"kind\": \"skip\"", "scope_proof": _scope_proof()}
    audit = apply_restricted_patch(candidate_response=cand, patch=patch, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit["applied"] is True and audit["status"] == "applied"
    patched = audit["patched_response"]
    assert json.loads(patched["writes"]["o.json"]) == {"items": [{"id": "A", "kind": "keep"}]}
    # stringified boolean parameter is tolerated
    audit_bool_str = apply_restricted_patch(candidate_response=cand, patch={**patch, "scope_proof": _scope_proof(param_expected="false")},
                                            contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit_bool_str["applied"] is True
    # paired input: only public parameter changes (include_skip true) -> same proof must be rejected
    req_true = {**REQUEST, "inputs": {**INPUTS, "params.json": json.dumps({"include_skip": True})}}
    audit2 = apply_restricted_patch(candidate_response=cand, patch=patch, contract=CONTRACT, inputs=req_true["inputs"], output_paths=["o.json"], task_prompt=TASK)
    assert audit2["applied"] is False and "scope_param_expected_mismatch" in (audit2["reason"] or "")
    # incomplete removal / dangling id / wrong old summary are rejected
    cand2 = _resp([{"id": "A", "kind": "skip"}, {"id": "B", "kind": "skip"}])
    audit3 = apply_restricted_patch(candidate_response=cand2, patch={**patch, "target_path": "items[0]", "old_value_summary": "A skip"},
                                    contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit3["applied"] is False and "scope_removal_incomplete" in (audit3["reason"] or "")
    audit4 = apply_restricted_patch(candidate_response=cand, patch={**patch, "old_value_summary": "totally wrong"}, contract=CONTRACT,
                                    inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit4["applied"] is False and "old_value_summary" in (audit4["reason"] or "")


def test_replace_patch_only_changes_target_and_forbids_ids_and_unrelated_changes():
    cand = _resp([{"id": "A", "kind": "keep", "value": 1}])
    patch = {"protocol": "m443-patch-v1", "operation": "replace_field", "target_path": "items[0].value",
             "old_value_summary": "1", "proposed_value": 2, "reason": "raw data says 2", "source_ref": "data.json",
             "source_excerpt": "\"kind\": \"keep\"", "scope_proof": None}
    audit = apply_restricted_patch(candidate_response=cand, patch=patch, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit["applied"] is True and json.loads(audit["patched_response"]["writes"]["o.json"])["items"][0]["value"] == 2
    id_patch = {**patch, "target_path": "items[0].id", "old_value_summary": "A", "proposed_value": "Z"}
    audit2 = apply_restricted_patch(candidate_response=cand, patch=id_patch, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit2["applied"] is False and "stable_id_change_forbidden" in (audit2["reason"] or "")
    broad = {**patch, "target_path": "items[0]", "old_value_summary": "A keep", "proposed_value": {"id": "Z", "kind": "keep", "value": 2}}
    audit3 = apply_restricted_patch(candidate_response=cand, patch=broad, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit3["applied"] is False and "too_broad" in (audit3["reason"] or "")
    bad_src = {**patch, "source_excerpt": "not in inputs"}
    audit4 = apply_restricted_patch(candidate_response=cand, patch=bad_src, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert audit4["applied"] is False and "source_excerpt" in (audit4["reason"] or "")


# ------------------------------------------------------------------ verifier & critic -------------------------------
def _finding(**over):
    f = {"field": "items[0].value", "candidate_value": 1, "verified_value": 2, "source_ref": "data.json",
         "source_excerpt": "\"kind\": \"keep\"", "category": "value_mismatch", "severity": "high",
         "explanation": "value differs", "checklist_item": "C1"}
    f.update(over)
    return f


def test_verifier_sections_required_and_findings_validated():
    cand = _resp([{"id": "A", "kind": "keep", "value": 1}])
    raw = json.dumps({"scope": "pass", "decision": "fail", "evidence": "pass", "verdict": "discrepancies", "discrepancies": [_finding()], "unknowns": []})
    parsed, err = parse_m443_verifier_reply(raw)
    assert parsed is not None and err is None
    val = validate_m443_findings(parsed, candidate_response=cand, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK, checklist_ids={"C1"})
    assert len(val["confirmed"]) == 1
    bad = json.dumps({"scope": "pass", "decision": "fail", "verdict": "discrepancies", "discrepancies": []})
    assert parse_m443_verifier_reply(bad)[0] is None  # missing evidence section -> technical trigger
    # task rule source cannot support numeric value discrepancy
    f_num = _finding(verified_value=9, source_ref="task.md", source_excerpt="Return JSON with items")
    val2 = validate_m443_findings({"scope": "fail", "decision": "fail", "evidence": "pass", "verdict": "discrepancies", "discrepancies": [f_num], "unknowns": []},
                                  candidate_response=cand, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK, checklist_ids={"C1"})
    assert not val2["confirmed"]


def test_critic_rejection_without_grounded_counter_evidence_cannot_clear_risk():
    cand = _resp([{"id": "A", "kind": "keep", "value": 1}])
    f = _finding()
    raw_no_ce = json.dumps({"decisions": [{"field": "items[0].value", "confirm": False, "reason": "wrong", "counter_evidence": None}]})
    res = apply_m443_critic(findings=[f], raw=raw_no_ce, candidate_response=cand, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert len(res["confirmed"]) == 1 and res["rejected_invalid"]
    ce = {"field": "items[0].value", "value": 1, "source_ref": "data.json", "source_excerpt": "\"kind\": \"keep\""}
    raw_ce = json.dumps({"decisions": [{"field": "items[0].value", "confirm": False, "reason": "candidate matches raw", "counter_evidence": ce}]})
    res2 = apply_m443_critic(findings=[f], raw=raw_ce, candidate_response=cand, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert res2["confirmed"] == [] and len(res2["rejected_valid"]) == 1
    raw_bad = "not json"
    res3 = apply_m443_critic(findings=[f], raw=raw_bad, candidate_response=cand, contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=TASK)
    assert len(res3["confirmed"]) == 1 and res3["critic_parse_error"]
    prompt = build_m443_critic_prompt(task_prompt=TASK, contract=CONTRACT, inputs=INPUTS, candidate_response=cand, output_paths=["o.json"], findings=[f])
    assert "counter_evidence" in prompt and "MUST set confirm=true" in prompt


def test_risk_decision_separates_technical_trigger_from_business_detection():
    prog_ok = {"valid": True, "violations": [], "unknowns": []}
    ver_tech = {"parse_error": "invalid_json", "validated": None}
    risk = decide_risk_m443(program=prog_ok, verifier=ver_tech, critic=None, policy_config=RISK_POLICY)
    assert risk["risk_level"] == "unverifiable" and risk["technical_trigger"] is True and risk["business_detected"] is False
    prog_bad = {"valid": False, "violations": [{"name": "evidence_non_empty", "detail": "x"}], "unknowns": []}
    risk2 = decide_risk_m443(program=prog_bad, verifier=ver_tech, critic=None, policy_config=RISK_POLICY)
    assert risk2["risk_level"] == "confirmed_violation" and risk2["business_detected"] is True and risk2["technical_trigger"] is True


# ------------------------------------------------------------------ orchestration (mock runtimes) ------------------
class MockRT:
    def __init__(self, *, finding=None, critic_confirm=True, critic_ce=True, patch=None, post_risk=False, teacher_ok=True,
                 parse_error=False, post_finding=None):
        self.finding = finding
        self.critic_confirm = critic_confirm
        self.critic_ce = critic_ce
        self.patch = patch
        self.post_risk = post_risk
        self.teacher_ok = teacher_ok
        self.parse_error = parse_error
        self.post_finding = post_finding or finding
        self.calls = []

    def verify_fn(self, prompt, meta):
        stage = meta.get("stage", "initial")
        self.calls.append(("verify", stage))
        if stage.startswith("critic_"):
            if self.critic_confirm:
                raw = json.dumps({"decisions": [{"field": self.finding["field"], "confirm": True, "reason": "confirmed"}]})
            else:
                ce = {"field": self.finding["field"], "value": self.finding["candidate_value"], "source_ref": "data.json",
                      "source_excerpt": "\"kind\": \"keep\""} if self.critic_ce else None
                raw = json.dumps({"decisions": [{"field": self.finding["field"], "confirm": False, "reason": "counter", "counter_evidence": ce}]})
            return {"raw": raw, "call_meta": {"call_id": f"critic_{stage}", "model": "mock-4b"}}
        if self.parse_error and stage == "initial":
            return {"raw": "not json", "call_meta": {"call_id": f"v_{stage}", "model": "mock-4b"}}
        if stage == "post_patch" and self.post_risk:
            findings = [self.post_finding]
        elif stage == "post_patch":
            findings = []
        elif stage == "post_teacher":
            findings = [] if self.teacher_ok else [self.post_finding]
        else:
            findings = [self.finding] if self.finding else []
        raw = json.dumps({"scope": "pass", "decision": "fail" if findings else "pass", "evidence": "pass",
                          "verdict": "discrepancies" if findings else "consistent", "discrepancies": findings, "unknowns": []})
        return {"raw": raw, "call_meta": {"call_id": f"v_{stage}", "model": "mock-4b"}}

    def patch_fn(self, prompt, meta):
        self.calls.append(("patch", meta))
        return {"raw": json.dumps(self.patch), "call_meta": {"call_id": "patch1", "model": "mock-4b"}}

    def teacher_fn(self, public_request, section, meta):
        self.calls.append(("teacher", meta))
        return {"response": _resp([{"id": "A", "kind": "keep", "value": 2}]), "call_records": [{"call_id": "tea1", "model": "mock-glm"}]}


def _run(rt, cand, request=None):
    return run_checklist_review_m443(candidate_response=cand, request=request or REQUEST, checklist=CHECKLIST, policy=None,
                                     runtimes={"verify_fn": rt.verify_fn, "patch_fn": rt.patch_fn, "teacher_fn": rt.teacher_fn},
                                     budget={"max_patches": 1, "max_teachers": 1, "max_verifications": 8}, policy_config=RISK_POLICY)


def test_orchestration_scope_patch_accepted_and_technical_parse_error_escalates():
    cand = _resp([{"id": "A", "kind": "keep", "value": 1}, {"id": "B", "kind": "skip", "value": 9}])
    patch = {"operation": "remove_record", "target_path": "items[1]", "old_value_summary": "B skip", "proposed_value": None,
             "reason": "exclude skip under public param", "source_ref": "data.json", "source_excerpt": "\"kind\": \"skip\"", "scope_proof": _scope_proof()}
    f = _finding(field="items[0].value", candidate_value=1, verified_value=2)
    patch2 = {"operation": "replace_field", "target_path": "items[0].value", "old_value_summary": "1", "proposed_value": 2,
              "reason": "verified value is 2", "source_ref": "data.json", "source_excerpt": "\"kind\": \"keep\"", "scope_proof": None}
    rt = MockRT(finding=f, critic_confirm=True, patch=patch2)
    res = _run(rt, cand)
    assert res["route"] == "patched" and res["engineering_status"]["host_revalidation_passed"] is True
    assert res["patch_applied"] is True
    assert res["final_response"]["writes"]["o.json"] == _resp([{"id": "A", "kind": "keep", "value": 2}, {"id": "B", "kind": "skip", "value": 9}])["writes"]["o.json"]
    assert "patch1" in res["call_ids"]
    # technical parse error on consistent candidate -> unverifiable -> Teacher -> teacher_resolved
    rt2 = MockRT(parse_error=True)
    res2 = _run(rt2, cand)
    assert res2["risk_initial"]["technical_trigger"] is True and res2["risk_initial"]["risk_level"] == "unverifiable"
    assert res2["repair_attempted"] is False and res2["teacher_used"] is True and res2["route"] == "teacher_resolved"


def test_orchestration_patch_rollback_keeps_original_then_teacher_and_pending_denominator():
    cand = _resp([{"id": "A", "kind": "keep", "value": 1}])
    f = _finding(field="items[0].value", candidate_value=1, verified_value=2)
    patch2 = {"operation": "replace_field", "target_path": "items[0].value", "old_value_summary": "1", "proposed_value": 2,
              "reason": "fix", "source_ref": "data.json", "source_excerpt": "\"kind\": \"keep\"", "scope_proof": None}
    rt = MockRT(finding=f, critic_confirm=True, patch=patch2, post_risk=True, teacher_ok=False,
                post_finding=_finding(field="items[0].value", candidate_value=2, verified_value=3))
    res = _run(rt, cand)
    assert res["route"] == "pending_review" and res["patch_audit"]["status"] == "rolled_back"
    assert res["engineering_status"]["rolled_back"] is True and res["engineering_status"]["pending_review"] is True
    assert res["final_response"]["writes"]["o.json"] == cand["writes"]["o.json"] or res["teacher_response"] is not None
    assert res["original_response"]["writes"]["o.json"] == cand["writes"]["o.json"]
    # critic rejecting with grounded counter-evidence -> auto deliver without patch
    rt2 = MockRT(finding=f, critic_confirm=False, critic_ce=True)
    res2 = _run(rt2, cand)
    assert res2["route"] == "auto_deliver" and not res2["repair_attempted"] and not res2["teacher_used"]
    # critic rejection without counter-evidence keeps risk -> patch path
    rt3 = MockRT(finding=f, critic_confirm=False, critic_ce=False, patch=patch2, post_risk=False)
    res3 = _run(rt3, cand)
    assert res3["route"] == "patched" and res3["risk_initial"]["risk_level"] == "confirmed_violation"
