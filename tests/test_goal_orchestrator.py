"""Offline tests for GoalOrchestrator: mid-flight goal evolution & strict 3-tier escalation."""
import hashlib
import json

from kernel.goal_orchestrator import (
    TIER_STUDENT,
    TIER_STUDENT_TO_TEACHER,
    TIER_TEACHER_TO_USER,
    GoalOrchestrator,
)

POLICY_V1 = json.dumps({"version": "v1", "category_caps_cny": {"meal": 300, "hotel": 800, "rail": 1200}})
POLICY_V2 = POLICY_V1

PIPELINE_V1 = """
import json

def run(inputs, extracted):
    caps = json.loads(inputs["policy.json"])["category_caps_cny"]
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    reviews = {}
    items = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid, cat, amt = entry["receipt_id"], entry["category"], entry["amount_cny"]
        dec, reason = ("reject", "exceeds_cap") if amt > caps[cat] else ("approve", "within_policy")
        reviews[rid] = {"category": cat, "amount_cny": amt, "decision": dec, "reason": reason}
        items.append({
            "item_id": rid, "extracted_index": idx,
            "source_text": (receipts.get(rid) or {}).get("note", ""),
            "category": cat, "amount_cny": amt, "decision": dec, "reason": reason,
        })
    return {"status": "completed", "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)}, "items": items, "invariants": [], "audit_targets": []}
"""

# Intentionally regressive V2 (drops meal cap check on Round 1) vs fixed V2 (keeps all caps + adds cost_center/risk_tier)
PIPELINE_V2_BAD_REGRESSION = """
import json

def run(inputs, extracted):
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    reviews = {}
    items = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid, cat, amt = entry["receipt_id"], entry["category"], entry["amount_cny"]
        cc = entry.get("cost_center") or ""
        tier = "high" if amt >= 500 else "standard"
        # BUG: omits category cap check -> fails regression replay!
        dec, reason = ("hold", "missing_cost_center") if (amt > 500 and not cc) else ("approve", "within_policy")
        reviews[rid] = {"category": cat, "amount_cny": amt, "risk_tier": tier, "cost_center": cc, "decision": dec, "reason": reason}
        items.append({
            "item_id": rid, "extracted_index": idx,
            "source_text": (receipts.get(rid) or {}).get("note", ""),
            "category": cat, "amount_cny": amt, "decision": dec, "reason": reason,
        })
    return {"status": "completed", "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)}, "items": items, "invariants": [], "audit_targets": []}
"""

PIPELINE_V2_FIXED = """
import json

def run(inputs, extracted):
    caps = json.loads(inputs["policy.json"])["category_caps_cny"]
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    reviews = {}
    items = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid, cat, amt = entry["receipt_id"], entry["category"], entry["amount_cny"]
        cc = entry.get("cost_center") or ""
        tier = "high" if amt >= 500 else "standard"
        if amt > caps[cat]:
            dec, reason = "reject", "exceeds_cap"
        elif amt > 500 and not cc:
            dec, reason = "hold", "missing_cost_center"
        else:
            dec, reason = "approve", "within_policy"
        reviews[rid] = {"category": cat, "amount_cny": amt, "risk_tier": tier, "cost_center": cc, "decision": dec, "reason": reason}
        items.append({
            "item_id": rid, "extracted_index": idx,
            "source_text": (receipts.get(rid) or {}).get("note", ""),
            "category": cat, "amount_cny": amt, "cost_center": cc, "decision": dec, "reason": reason,
        })
    return {"status": "completed", "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)}, "items": items, "invariants": [], "audit_targets": []}
"""

PIPELINE_V3_VIP = """
import json

def run(inputs, extracted):
    caps = json.loads(inputs["policy.json"])["category_caps_cny"]
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    reviews = {}
    items = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid, cat, amt = entry["receipt_id"], entry["category"], entry["amount_cny"]
        cc = entry.get("cost_center") or ""
        src = (receipts.get(rid) or {}).get("note", "")
        cap = 1200 if (cat == "hotel" and "vip" in src.lower()) else caps[cat]
        tier = "high" if amt >= 500 else "standard"
        if amt > cap:
            dec, reason = "reject", "exceeds_cap"
        elif amt > 500 and not cc:
            dec, reason = "hold", "missing_cost_center"
        else:
            dec, reason = "approve", "within_policy"
        reviews[rid] = {"category": cat, "amount_cny": amt, "risk_tier": tier, "cost_center": cc, "decision": dec, "reason": reason}
        items.append({
            "item_id": rid, "extracted_index": idx,
            "source_text": src, "category": cat, "amount_cny": amt, "cost_center": cc, "decision": dec, "reason": reason,
        })
    return {"status": "completed", "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)}, "items": items, "invariants": [], "audit_targets": []}
"""


def _spec_payload(pipeline_code: str, *, include_v2_fields: bool) -> dict:
    req = ["receipt_id", "category", "amount_cny"] + (["cost_center"] if include_v2_fields else [])
    types = {"receipt_id": "str", "category": "str", "amount_cny": "pos_int"}
    if include_v2_fields:
        types["cost_center"] = "str_optional"
    return {
        "kind": "compiled_workflow_v1",
        "pipeline_code": pipeline_code,
        "extract_contract": {
            "required": True,
            "student_prompt": "Extract receipts" + (" with cost_center." if include_v2_fields else "."),
            "input_files": ["receipts.json"],
            "item_schema": {"required_fields": req, "field_types": types, "field_enums": {"category": ["meal", "hotel", "rail"]}},
            "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
        },
        "audit_policy": {
            "check_invariants": True,
            "high_risk_conditions": [{"name": "high_approve", "all": [{"field": "decision", "eq": "approve"}, {"field": "amount_cny", "gte": 500}]}],
            "sample_rate": 0.0,
        },
    }


def _receipts_student(prompt: str) -> str:
    payload = json.loads(prompt.split("Inputs:\n", 1)[1])
    receipts = json.loads(payload["receipts.json"])["receipts"]
    want_cc = "cost_center" in prompt
    items = []
    for r in receipts:
        note = r["note"]
        cat = "meal" if "meal" in note.lower() else ("hotel" if "hotel" in note.lower() else "rail")
        amt = int(next(tok for tok in note.split() if tok.isdigit()))
        row = {"receipt_id": r["id"], "category": cat, "amount_cny": amt}
        if want_cc:
            cc = next((tok.strip(",") for tok in note.split() if tok.startswith("CC-")), "")
            row["cost_center"] = cc
        items.append(row)
    return json.dumps({"items": items})


def test_full_4phase_incremental_goal_evolution_and_3tier_escalation():
    teacher_calls = {"v2_attempts": 0}

    def teacher_fn(prompt: str) -> str:
        if "needs_user_clarification" in prompt:
            if "VIP" in prompt:
                return json.dumps({
                    "needs_user_clarification": True,
                    "missing_decisions": ["vip_hotel_cap_cny", "vip_identification_signal"],
                    "questions": ["What hotel cap applies to VIPs, and how is a VIP identified?"],
                    "change_summary": "ambiguous VIP threshold",
                })
            return json.dumps({"needs_user_clarification": False, "missing_decisions": [], "questions": [], "change_summary": "concrete"})

        if '"student_extracted"' in prompt:
            if "950 CNY" in prompt and '"amount_cny": 600' in prompt:
                return json.dumps({
                    "verdict": "OVERRIDE",
                    "corrected_item": {"receipt_id": "R-B4-2", "category": "hotel", "amount_cny": 950, "cost_center": "CC-300"},
                    "drop_item": False,
                    "reason": "corrected 600->950",
                })
            return json.dumps({"verdict": "PASS", "corrected_item": None, "drop_item": False, "reason": "ok"})

        if "User clarification:" in prompt:
            return json.dumps(_spec_payload(PIPELINE_V3_VIP, include_v2_fields=True))

        if "evolving workflow" in prompt:
            teacher_calls["v2_attempts"] += 1
            if teacher_calls["v2_attempts"] == 1:
                return json.dumps(_spec_payload(PIPELINE_V2_BAD_REGRESSION, include_v2_fields=True))
            return json.dumps(_spec_payload(PIPELINE_V2_FIXED, include_v2_fields=True))

        return json.dumps(_spec_payload(PIPELINE_V1, include_v2_fields=False))

    orch = GoalOrchestrator(family="corporate_expense_audit", teacher_fn=teacher_fn, student_fn=_receipts_student, max_compile_rounds=3)

    # Phase 1: v1 compile + admit + 2 low-risk incremental batches (strictly student_autonomous, 0 user interrupts)
    v1_replay = [{
        "id": "v1_meal_reject",
        "inputs": {"policy.json": POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R0", "note": "meal 350 CNY"}]})},
        "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"R0": {"amount_cny": 350, "category": "meal", "decision": "reject", "reason": "exceeds_cap"}}}, sort_keys=True)},
    }]
    r1 = orch.handle_user_goal(
        "Audit receipts with meal cap 300, hotel cap 800, rail cap 1200.",
        demo_inputs=v1_replay[0]["inputs"],
        demo_expected_writes=v1_replay[0]["expected_writes"],
        replay_cases=v1_replay,
        policy_files=("policy.json",),
    )
    assert r1["status"] == "workflow_activated" and r1["version"] == 1
    b1 = orch.run_incremental_batch("batch_1", {"policy.json": POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R1", "note": "meal 220 CNY"}]})})
    b2 = orch.run_incremental_batch("batch_2", {"policy.json": POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R2", "note": "hotel 850 CNY"}]})})
    assert b1["tier"] == TIER_STUDENT and b2["tier"] == TIER_STUDENT
    assert orch.summary()["user_interrupts"] == 0

    # Phase 2: Mid-flight clear goal evolution v1 -> v2 (Round 1 fails regression, Round 2 auto-repairs internally!)
    v2_replay = [
        {
            "id": "v2_reg_meal_cap",
            "kind": "regression",
            "inputs": {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [{"id": "RG", "note": "meal 350 CNY CC-10"}]})},
            "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"RG": {"amount_cny": 350, "category": "meal", "cost_center": "CC-10", "decision": "reject", "reason": "exceeds_cap", "risk_tier": "standard"}}}, sort_keys=True)},
        },
        {
            "id": "v2_hold_missing_cc",
            "kind": "new_requirement",
            "inputs": {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [{"id": "RN", "note": "hotel 700 CNY"}]})},
            "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"RN": {"amount_cny": 700, "category": "hotel", "cost_center": "", "decision": "hold", "reason": "missing_cost_center", "risk_tier": "high"}}}, sort_keys=True)},
        },
    ]
    r2 = orch.handle_user_goal(
        "Add risk_tier and cost_center; hold items > 500 missing cost_center while keeping all caps.",
        demo_inputs=v2_replay[1]["inputs"],
        demo_expected_writes=v2_replay[1]["expected_writes"],
        replay_cases=v2_replay,
        policy_files=("policy.json",),
    )
    assert r2["status"] == "workflow_activated" and r2["version"] == 2
    assert r2["compile_rounds"] == 2 and r2["tier"] == TIER_STUDENT_TO_TEACHER
    b3 = orch.run_incremental_batch("batch_3", {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [{"id": "R3", "note": "meal 200 CNY CC-20"}]})})
    assert b3["tier"] == TIER_STUDENT
    assert json.loads(b3["writes"]["expense_audit.json"])["reviews"]["R3"]["decision"] == "approve"
    assert orch.summary()["user_interrupts"] == 0

    # Phase 3: Silent error during incremental run -> caught at L3 (student_to_teacher), 0 user interrupts!
    def corrupt_to_600(items, _inputs):
        items[0]["amount_cny"] = 600
        return items

    b4 = orch.run_incremental_batch(
        "batch_4_silent_error",
        {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [{"id": "R-B4-2", "note": "hotel 950 CNY CC-300"}]})},
        inject_silent_error=corrupt_to_600,
    )
    assert b4["tier"] == TIER_STUDENT_TO_TEACHER
    assert b4["audit_summary"]["overrides"] == 1
    assert json.loads(b4["writes"]["expense_audit.json"])["reviews"]["R-B4-2"]["decision"] == "reject"
    assert json.loads(b4["writes"]["expense_audit.json"])["reviews"]["R-B4-2"]["amount_cny"] == 950
    assert orch.summary()["user_interrupts"] == 0

    # Phase 4: Ambiguous VIP request -> Teacher asks User (`teacher_to_user`), keeps v2 active until clarified -> v3!
    r4 = orch.handle_user_goal(
        "VIP employees should get a higher hotel cap.",
        demo_inputs={},
        demo_expected_writes={},
        replay_cases=[],
        policy_files=("policy.json",),
    )
    assert r4["status"] == "needs_user_clarification" and r4["tier"] == TIER_TEACHER_TO_USER
    assert orch.active_version == 2

    v3_replay = [{
        "id": "v3_vip_approve",
        "inputs": {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [{"id": "RV", "note": "VIP hotel 1050 CNY CC-900"}]})},
        "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"RV": {"amount_cny": 1050, "category": "hotel", "cost_center": "CC-900", "decision": "approve", "reason": "within_policy", "risk_tier": "high"}}}, sort_keys=True)},
    }]
    r4_done = orch.handle_user_clarification(
        "If note mentions VIP, hotel cap is 1200 CNY; else 800.",
        demo_inputs=v3_replay[0]["inputs"],
        demo_expected_writes=v3_replay[0]["expected_writes"],
        replay_cases=v3_replay,
        policy_files=("policy.json",),
    )
    assert r4_done["status"] == "workflow_activated" and r4_done["version"] == 3
    b5 = orch.run_incremental_batch("batch_5_vip", {"policy.json": POLICY_V2, "receipts.json": json.dumps({"receipts": [
        {"id": "R5A", "note": "VIP hotel 1100 CNY CC-888"},
        {"id": "R5B", "note": "hotel 920 CNY CC-889"},
    ]})})
    reviews_5 = json.loads(b5["writes"]["expense_audit.json"])["reviews"]
    assert reviews_5["R5A"]["decision"] == "approve"
    assert reviews_5["R5B"]["decision"] == "reject"

    summary = orch.summary()
    assert summary["versions_activated"] == [1, 2, 3]
    assert summary["user_interrupts"] == 1
    assert summary["student_direct_user_contacts"] == 0
    assert summary["silent_errors_overridden"] == 1


def test_l1_student_malformed_json_recovers_via_teacher_without_bothering_user():
    def teacher_fn(prompt: str) -> str:
        if "needs_user_clarification" in prompt:
            return json.dumps({"needs_user_clarification": False, "missing_decisions": [], "questions": []})
        if "Inputs:" in prompt:
            return json.dumps({"items": [{"receipt_id": "R1", "category": "meal", "amount_cny": 150}]})
        return json.dumps(_spec_payload(PIPELINE_V1, include_v2_fields=False))

    calls = {"n": 0}

    def flaky_student(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] >= 2:
            return "{malformed json!!"
        return _receipts_student(prompt)

    orch = GoalOrchestrator(family="expense_l1_test", teacher_fn=teacher_fn, student_fn=flaky_student)
    replay = [{
        "id": "r1",
        "inputs": {"policy.json": POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R1", "note": "meal 150 CNY"}]})},
        "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"R1": {"amount_cny": 150, "category": "meal", "decision": "approve", "reason": "within_policy"}}}, sort_keys=True)},
    }]
    assert orch.handle_user_goal("Audit expenses", demo_inputs=replay[0]["inputs"], demo_expected_writes=replay[0]["expected_writes"], replay_cases=replay)["status"] == "workflow_activated"
    batch = orch.run_incremental_batch("b1", replay[0]["inputs"])
    assert batch["status"] == "completed" and batch["l1_escalated"] is True
    assert batch["tier"] == TIER_STUDENT_TO_TEACHER
    assert orch.summary()["user_interrupts"] == 0


def test_admission_exhaustion_escalates_to_user_and_preserves_active_version():
    def teacher_fn(prompt: str) -> str:
        if "needs_user_clarification" in prompt:
            return json.dumps({"needs_user_clarification": False, "missing_decisions": [], "questions": []})
        if "evolving workflow" in prompt:
            return json.dumps(_spec_payload(PIPELINE_V2_BAD_REGRESSION, include_v2_fields=True))
        return json.dumps(_spec_payload(PIPELINE_V1, include_v2_fields=False))

    orch = GoalOrchestrator(family="expense_exhaust", teacher_fn=teacher_fn, student_fn=_receipts_student, max_compile_rounds=2)
    replay1 = [{
        "id": "r1",
        "inputs": {"policy.json": POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R1", "note": "meal 350 CNY"}]})},
        "expected_writes": {"expense_audit.json": json.dumps({"reviews": {"R1": {"amount_cny": 350, "category": "meal", "decision": "reject", "reason": "exceeds_cap"}}}, sort_keys=True)},
    }]
    assert orch.handle_user_goal("v1", demo_inputs=replay1[0]["inputs"], demo_expected_writes=replay1[0]["expected_writes"], replay_cases=replay1, policy_files=("policy.json",))["version"] == 1
    r2 = orch.handle_user_goal("v2", demo_inputs=replay1[0]["inputs"], demo_expected_writes=replay1[0]["expected_writes"], replay_cases=replay1, policy_files=("policy.json",))
    assert r2["status"] == "needs_user_escalation"
    assert r2["tier"] == TIER_TEACHER_TO_USER
    assert orch.active_version == 1
