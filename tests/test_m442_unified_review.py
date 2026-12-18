"""M4.4.2 tests: unified host validation across all paths and independent 4B review orchestration (offline mocks)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_executor import _host_validate_response  # noqa: E402
from kernel.independent_review_m442 import (  # noqa: E402
    RISK_POLICY,
    build_comparison_prompt,
    build_evidence_prompt,
    decide_risk_m442,
    parse_critic_reply,
    parse_verifier_reply,
    resolve_candidate_path,
    run_independent_review_m442,
    validate_verifier_payload,
    whitelist_candidate,
)
from kernel.unified_validation import aggregate_consistency_check, unified_validate_response  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "GoalTree-Benchmark"

CONTRACT = {
    "output_paths": ["o.json"],
    "top_level_keys": ["items", "total"],
    "schema_summary": json.dumps({"items": [{"id": "A", "value": 1}], "total": 2}),
}
INPUTS = {"data.json": json.dumps({"note": "A value 1 total 2", "items": [{"id": "A", "value": 1}], "total": 2})}
REQUEST = {"prompt": "Return JSON with items and total; item A value must equal 2.", "contract": CONTRACT, "inputs": INPUTS, "output_paths": ["o.json"]}


def _resp(doc, status="completed"):
    return {"status": status, "reason": None, "writes": {"o.json": json.dumps(doc)}}


def _valid():
    return _resp({"items": [{"id": "A", "value": 2}], "total": 2})


def _candidate_ok_for_verifier():
    # program-valid but verifier may suspect items[0].value
    return _resp({"items": [{"id": "A", "value": 1}], "total": 2})


# ------------------------------------------------------------------ unified validation ------------------------------
def test_calendar_buffer_discrepancy_old_host_vs_unified():
    if not (BENCH / "results/cross-domain/m4-4-1-20261217-213238").is_dir():
        pytest.skip("historical batch missing")
    sys.path.insert(0, str(BENCH))
    from scripts.run_m41_adaptive import build_sanitized_router_request
    batch = BENCH / "results/cross-domain/m4-4-1-20261217-213238"
    rows = [json.loads(l) for l in (batch / "runs.jsonl").read_text("utf8").splitlines() if l.strip()]
    latest = {}
    for r in sorted(rows, key=lambda x: x["ts_utc"]):
        latest[(r["case_id"], r["method"])] = r
    r = latest[("cal_dev_07", "A")]
    art = json.loads((batch / r["output_artifact_path"].replace("\\", "/")).read_text("utf8"))
    case = next(c for c in json.loads((BENCH / "cross_domain/families/calendar_changes/dev.json").read_text("utf8"))["cases"] if c["id"] == "cal_dev_07")
    contract = json.loads((BENCH / "cross_domain/families/calendar_changes/contract.json").read_text("utf8"))
    req = build_sanitized_router_request(case, contract)
    resp = {k: art["final_response"].get(k) for k in ("status", "reason", "writes", "format_error")}
    old = _host_validate_response(response=resp, contract=req["contract"], inputs=req["inputs"])
    new = unified_validate_response(response=resp, contract=req["contract"], inputs=req["inputs"], output_paths=req["output_paths"])
    assert old.get("valid") is True
    assert new["valid"] is False and any(v["name"] == "temporal_conflict" for v in new["violations"])


def test_unified_validation_constraints_and_reference_safety():
    ok = unified_validate_response(response=_valid(), contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"])
    assert ok["valid"] and not ok["violations"]
    names = {c["name"]: c["status"] for c in ok["constraints"]}
    assert names["format_protocol"] == "passed" and names["structure_types_enums"] == "passed"
    assert names["explicit_id_coverage"] == "unverifiable"  # no public completeness constraint
    assert names["technical_execution"] == "passed" and names["approval_permission"] == "passed"
    bad = unified_validate_response(response=_resp({"items": [{"id": "A", "value": 1}]}), contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"])
    assert not bad["valid"] and any(v["name"] == "structure_types_enums" for v in bad["violations"])
    tech = unified_validate_response(response={"status": "needs_review", "reason": "token_budget_preflight_stop:1", "writes": {}},
                                     contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"])
    assert not tech["valid"] and any(v["name"] == "technical_execution" for v in tech["violations"])
    review = unified_validate_response(response=_valid(), contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"],
                                       request={"user_review_required": True})
    assert any(c["name"] == "approval_permission" and c["status"] == "unverifiable" for c in review["constraints"])
    if BENCH.is_dir():
        for fam in ("experiment_archive", "calendar_changes", "test_log_analysis", "retail_returns", "literature_screening", "personal_ledger"):
            folder = BENCH / "cross_domain" / "families" / fam
            contract = json.loads((folder / "contract.json").read_text("utf8"))
            for split in ("teach", "dev"):
                for case in json.loads((folder / f"{split}.json").read_text("utf8"))["cases"]:
                    res = unified_validate_response(response=case["reference"], contract=contract, inputs=case["inputs"])
                    assert res["valid"], (fam, case["id"], res["violations"])


def test_generic_schema_and_aggregate_consistency():
    contract = {**CONTRACT, "schema_summary": json.dumps({
        "runs": [{"run_id": "R1", "status": "valid", "val_metric": 0.5, "source_refs": ["a.jsonl:L1"]}],
        "best_config": {"config_key": "cfg()", "mean_val_metric": 0.5, "valid_run_ids": ["R1"]}})}
    doc_ok = {"runs": [{"run_id": "R1", "status": "valid", "val_metric": 0.5, "source_refs": ["a.jsonl:L1"]}],
              "best_config": {"config_key": "cfg()", "mean_val_metric": 0.5, "valid_run_ids": ["R1"]}}
    errs, checked = aggregate_consistency_check(contract, doc_ok)
    assert errs == [] and "best_config.mean_val_metric" in checked
    doc_bad = json.loads(json.dumps(doc_ok)); doc_bad["best_config"]["mean_val_metric"] = 0.9
    errs2, _ = aggregate_consistency_check(contract, doc_bad)
    assert any("aggregate_mean_mismatch" in e for e in errs2)
    res = unified_validate_response(response=_resp(doc_bad), contract=contract, inputs={"a.jsonl": "x"})
    assert not res["valid"] and any(v["name"] == "numeric_conservation" for v in res["violations"])


# ------------------------------------------------------------------ independent verifier parsing/validation --------
def test_verifier_payload_requires_grounded_excerpt_and_filters_free_names():
    cand = _candidate_ok_for_verifier()
    base = {"field": "items[0].value", "candidate_value": 1, "verified_value": 2, "source_ref": "data.json",
            "source_excerpt": "total 2", "category": "value_mismatch", "severity": "high", "explanation": "value differs"}
    val = validate_verifier_payload({"verdict": "discrepancies", "discrepancies": [base]}, candidate_response=cand,
                                    contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=REQUEST["prompt"])
    assert len(val["confirmed"]) == 1
    no_excerpt = {**base, "source_excerpt": "not in file"}
    val2 = validate_verifier_payload({"verdict": "discrepancies", "discrepancies": [no_excerpt]}, candidate_response=cand,
                                     contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=REQUEST["prompt"])
    assert not val2["confirmed"] and val2["uncertain"][0]["reason"] == "source_excerpt_not_found_in_cited_source"
    same = {**base, "verified_value": 1, "explanation": "same"}
    val3 = validate_verifier_payload({"verdict": "discrepancies", "discrepancies": [same]}, candidate_response=cand,
                                     contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=REQUEST["prompt"])
    assert not val3["confirmed"] and val3["ignored"][0]["reason"] == "no_actual_difference"
    diff_val = {**base, "candidate_value": 99}
    val4 = validate_verifier_payload({"verdict": "discrepancies", "discrepancies": [diff_val]}, candidate_response=cand,
                                     contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=REQUEST["prompt"])
    assert not val4["confirmed"] and "actual" not in str(val4["confirmed"])
    free = {**base, "field": "root_cause_signature", "category": "value_mismatch", "candidate_value": "a", "verified_value": "b"}
    val5 = validate_verifier_payload({"verdict": "discrepancies", "discrepancies": [free]}, candidate_response={"status": "completed", "writes": {"o.json": json.dumps({"root_cause_signature": "a"})}},
                                     contract=CONTRACT, inputs=INPUTS, output_paths=["o.json"], task_prompt=REQUEST["prompt"])
    assert not val5["confirmed"] or "free_form_name_difference" in str(val5["ignored"])


def test_prompt_whitelist_has_no_scores_or_checks():
    resp = {**_candidate_ok_for_verifier(), "scored": {"strict_pass": True}, "checks": [{"name": "x"}], "host_validation": {"valid": True}}
    wl = whitelist_candidate(resp)
    assert set(wl) <= {"status", "reason", "writes", "format_error"} and "scored" not in json.dumps(wl)
    p1 = build_evidence_prompt(task_prompt="task", contract=CONTRACT, inputs=INPUTS)
    p2 = build_comparison_prompt(task_prompt="task", contract=CONTRACT, inputs=INPUTS, evidence={"parsed": {"facts": []}},
                                 candidate_response=wl, output_paths=["o.json"])
    assert "scored" not in p1 and "scored" not in p2 and "source_excerpt" in p2
    assert resolve_candidate_path({"items": [{"id": "A", "value": 1}]}, "items[0].value") == (True, 1)


# ------------------------------------------------------------------ orchestration (mock runtimes) ------------------
class MockRuntime:
    def __init__(self, *, initial_findings=None, critic_confirm=True, repair_response=None, teacher_response=None,
                 verify_parse_error=False, repair_clears=True):
        self.initial_findings = initial_findings if initial_findings is not None else []
        self.critic_confirm = critic_confirm
        self.repair_response = repair_response
        self.teacher_response = teacher_response
        self.verify_parse_error = verify_parse_error
        self.repair_clears = repair_clears
        self.calls = []
        self.comparison_prompts = []

    def _finding(self):
        return {"field": "items[0].value", "candidate_value": 1, "verified_value": 2, "source_ref": "data.json",
                "source_excerpt": "total 2", "category": "value_mismatch", "severity": "high", "explanation": "value differs"}

    def evidence_fn(self, prompt, meta):
        self.calls.append(("evidence", meta))
        return {"raw": json.dumps({"facts": [{"topic": "t", "claim": "c", "source_ref": "data.json"}], "constraints": [], "unknowns": []}),
                "call_meta": {"call_id": "ev1", "model": "mock-4b"}}

    def verify_fn(self, prompt, meta):
        stage = meta.get("stage", "initial")
        self.calls.append((f"verify:{stage}", meta))
        if stage.startswith("critic_"):
            raw = json.dumps({"decisions": [{"field": "items[0].value", "confirm": bool(self.critic_confirm), "reason": "checked"}]})
            return {"raw": raw, "call_meta": {"call_id": f"critic_{stage}", "model": "mock-4b"}}
        self.comparison_prompts.append(prompt)
        if self.verify_parse_error and stage == "initial":
            return {"raw": "not json", "call_meta": {"call_id": f"v_{stage}", "model": "mock-4b"}}
        if stage == "post_repair":
            findings = [self._finding()] if (self.initial_findings and not self.repair_clears) else []
        elif stage == "post_teacher":
            findings = []
        else:
            findings = [self._finding()] if self.initial_findings else []
        return {"raw": json.dumps({"verdict": "discrepancies" if findings else "consistent", "discrepancies": findings, "unknowns": []}),
                "call_meta": {"call_id": f"v_{stage}", "model": "mock-4b"}}

    def repair_fn(self, public_request, instruction, meta):
        self.calls.append(("repair", meta, instruction))
        return {"response": self.repair_response or _resp({"items": [{"id": "A", "value": 2}], "total": 2}),
                "call_records": [{"call_id": "rep1", "model": "mock-student"}]}

    def teacher_fn(self, public_request, section, meta):
        self.calls.append(("teacher", meta, section))
        return {"response": self.teacher_response or _valid(), "call_records": [{"call_id": "tea1", "model": "mock-glm"}]}


def _run(rt, cand, request=None):
    return run_independent_review_m442(candidate_response=cand, request=request or {"prompt": REQUEST["prompt"], "contract": CONTRACT, "inputs": INPUTS, "output_paths": ["o.json"]},
                                       policy=None, runtimes={"evidence_fn": rt.evidence_fn, "verify_fn": rt.verify_fn,
                                                              "repair_fn": rt.repair_fn, "teacher_fn": rt.teacher_fn},
                                       budget={"max_repairs": 1, "max_teachers": 1, "max_verifications": 6}, policy_config=RISK_POLICY)


def test_review_consistent_candidate_auto_delivers_without_repair_or_teacher():
    rt = MockRuntime()
    res = _run(rt, _valid())
    assert res["route"] == "auto_deliver" and res["repair_used"] is False and res["teacher_used"] is False
    assert [c[0] for c in rt.calls] == ["evidence", "verify:initial"]
    assert res["evidence_meta"]["call_id"] == "ev1"


def test_review_program_violation_repaired_and_reverified():
    rt = MockRuntime()
    bad = _resp({"items": [{"id": "A", "value": 1}]})  # missing total -> unified program violation
    res = _run(rt, bad)
    assert res["program_initial"]["valid"] is False
    assert res["route"] == "repaired" and res["repair_used"] is True and res["teacher_used"] is False
    assert res["program_repaired"]["valid"] is True
    assert any(c[0] == "repair" for c in rt.calls)
    assert "verify:post_repair" in [c[0] for c in rt.calls]


def test_review_critic_rejects_false_positive_then_auto_delivers():
    rt = MockRuntime(initial_findings=True, critic_confirm=False)
    res = _run(rt, _candidate_ok_for_verifier())
    assert res["route"] == "auto_deliver" and not res["repair_used"] and not res["teacher_used"]
    assert any(c[0] == "verify:critic_initial" for c in rt.calls)


def test_review_confirmed_finding_repairs_then_escalates_once_only_when_still_risky():
    rt = MockRuntime(initial_findings=True, critic_confirm=True, repair_response=_candidate_ok_for_verifier(), repair_clears=False)
    res = _run(rt, _candidate_ok_for_verifier())
    # repair returns same candidate, verifier still finds it -> one teacher takeover
    assert res["route"] == "teacher_resolved" and res["repair_used"] is True and res["teacher_used"] is True
    assert sum(1 for c in rt.calls if c[0] == "repair") == 1 and sum(1 for c in rt.calls if c[0] == "teacher") == 1
    assert res["call_ids"] and "rep1" in res["call_ids"] and "tea1" in res["call_ids"]
    assert res["decision_record"]["phases"][0]["phase"] == "initial"


def test_review_verifier_parse_error_is_unverifiable_and_escalates_without_useless_repair():
    rt = MockRuntime(verify_parse_error=True)
    res = _run(rt, _valid())
    assert res["risk_initial"]["risk_level"] == "unverifiable"
    assert res["repair_used"] is False and res["teacher_used"] is True and res["route"] == "teacher_resolved"


def test_review_permission_block_and_explicit_review_never_auto_deliver():
    rt = MockRuntime(initial_findings=True, critic_confirm=True, repair_response=_candidate_ok_for_verifier(), repair_clears=False)
    req = {"prompt": REQUEST["prompt"], "contract": CONTRACT, "inputs": INPUTS, "output_paths": ["o.json"], "allow_teacher": False}
    res = _run(rt, _candidate_ok_for_verifier(), request=req)
    assert res["route"] == "pending_review" and res["teacher_used"] is False
    assert not any(c[0] == "teacher" for c in rt.calls)
    rt2 = MockRuntime()
    req2 = {"prompt": REQUEST["prompt"], "contract": CONTRACT, "inputs": INPUTS, "output_paths": ["o.json"], "user_review_required": True}
    res2 = _run(rt2, _valid(), request=req2)
    assert res2["route"] == "pending_review" and res2["pending_reason"] == "explicit_user_review_required"


def test_policy_drift_stop_is_legal_business_stop_and_never_auto_error():
    sys.path.insert(0, str(BENCH)) if str(BENCH) not in sys.path else None
    contract = {"output_paths": ["o.json"], "pinned_policy_files": ["policy.json"]}
    inputs = {"policy.json": json.dumps({"policy_version": "v2", "supported_versions": ["v1"]})}
    resp = {"status": "drift_detected", "writes": {}, "reason": "stop_policy_drift"}
    res = unified_validate_response(response=resp, contract=contract, inputs=inputs, output_paths=["o.json"])
    assert res["valid"] and any(c["name"] == "stop_guard_consistency" and c["status"] == "passed" for c in res["constraints"])
    bad = _resp({"items": [{"id": "A", "value": 1}], "total": 2})
    res2 = unified_validate_response(response=bad, contract=contract, inputs=inputs, output_paths=["o.json"])
    assert not res2["valid"] and any(v["name"] == "stop_guard_consistency" for v in res2["violations"])
