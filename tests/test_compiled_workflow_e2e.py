"""End-to-end tests for domain-agnostic compiled_workflow_v1:
- AST + subprocess sandbox security
- Zero-hardcoded-business-logic compilation across 3 distinct task families (including unseen Expense Audit)
- L1-L4 semantic audit catching injected silent semantic errors (vs 0% caught without audit)
- Real small-model admission replay blocking destructive Teacher prompts
- Policy drift detection -> Teacher repair v1 -> v2 -> re-admission
"""
import hashlib
import json

import pytest

from kernel import retail_admission
from kernel.compiled_runner import execute_compiled_workflow
from kernel.retail_samples import POLICY_JSON
from kernel.workflow_compiler import (
    COMPILED_KIND,
    CompiledWorkflowError,
    admit_compiled_workflow,
    build_compiler_prompt,
    compile_compiled_workflow,
    normalize_demonstrations,
    teacher_compile_workflow,
    teacher_repair_drift,
)
from kernel.workflow_sandbox import (
    SandboxExecutionError,
    SandboxValidationError,
    run_sandboxed_pipeline,
    validate_pipeline_code,
)
from kernel.workflow_schema import validate_workflow


# ---------------------------------------------------------------------------
# 1. Sandbox security tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_code", [
    "import os\ndef run(inputs, extracted):\n    return {'status':'completed','writes':{}}",
    "import subprocess\ndef run(inputs, extracted):\n    return {'status':'completed','writes':{}}",
    "def run(inputs, extracted):\n    x = ().__class__.__mro__\n    return {'status':'completed','writes':{}}",
    "def run(inputs, extracted):\n    eval('1+1')\n    return {'status':'completed','writes':{}}",
    "def run(inputs, extracted):\n    open('secret.txt')\n    return {'status':'completed','writes':{}}",
    "def wrong_sig(a):\n    return {}",
])
def test_sandbox_rejects_unsafe_pipeline_code(bad_code):
    with pytest.raises(SandboxValidationError):
        validate_pipeline_code(bad_code)


def test_sandbox_rejects_path_traversal_and_timeout():
    traversal = (
        "def run(inputs, extracted):\n"
        "    return {'status': 'completed', 'writes': {'../pwn.txt': 'bad'}}\n"
    )
    with pytest.raises(SandboxExecutionError):
        run_sandboxed_pipeline(traversal, {}, {})

    infinite = (
        "def run(inputs, extracted):\n"
        "    while True:\n"
        "        pass\n"
    )
    with pytest.raises(SandboxExecutionError):
        run_sandboxed_pipeline(infinite, {}, {}, timeout_seconds=0.5)


# ---------------------------------------------------------------------------
# 2. Brand-new unseen 11th family: Corporate Expense Reimbursement Audit
#    (Zero expense logic exists anywhere in GoalTree's kernel/ codebase!)
# ---------------------------------------------------------------------------
EXPENSE_PIPELINE_V1 = """
import json

def run(inputs, extracted):
    policy = json.loads(inputs["policy.json"])
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    caps = policy["category_caps_cny"]
    reviews = {}
    items = []
    invariants = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid = entry["receipt_id"]
        cat = entry["category"]
        amt = entry["amount_cny"]
        raw = receipts.get(rid)
        if raw is None:
            decision, reason = "hold", "unknown_receipt"
            src = ""
        else:
            src = raw["note"]
            if cat not in caps:
                decision, reason = "hold", "unknown_category"
            elif amt > caps[cat]:
                decision, reason = "reject", "exceeds_cap"
            else:
                decision, reason = "approve", "within_policy"
            # L2 deterministic invariant: raw note mentions 'alcohol' or 'bar' but approved as meal
            mentions_alcohol = ("alcohol" in src.lower() or "bar" in src.lower())
            invariants.append({
                "item_id": rid,
                "rule": "no_alcohol_as_meal",
                "passed": not (mentions_alcohol and decision == "approve"),
                "detail": "note mentions restricted item" if mentions_alcohol else "ok",
            })
        reviews[rid] = {"category": cat, "amount_cny": amt, "decision": decision, "reason": reason}
        items.append({
            "item_id": rid,
            "extracted_index": idx,
            "source_text": src,
            "category": cat,
            "amount_cny": amt,
            "decision": decision,
            "reason": reason,
        })
    return {
        "status": "completed",
        "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)},
        "items": items,
        "invariants": invariants,
        "audit_targets": [],
    }
"""

EXPENSE_POLICY_V1 = json.dumps({"version": "v1", "category_caps_cny": {"meal": 300, "hotel": 800, "rail": 1200}})
EXPENSE_POLICY_V2 = json.dumps({"version": "v2", "category_caps_cny": {"meal": 300, "hotel": 1000, "rail": 1200}})


def _make_expense_spec(student_prompt="Extract each expense claim as {receipt_id, category, amount_cny}."):
    return {
        "kind": COMPILED_KIND,
        "version": 1,
        "family": "corporate_expense_audit",
        "pinned_digests": {"policy.json": hashlib.sha256(EXPENSE_POLICY_V1.encode()).hexdigest()},
        "pipeline_code": EXPENSE_PIPELINE_V1,
        "extract_contract": {
            "required": True,
            "student_prompt": student_prompt,
            "input_files": ["receipts.json"],
            "item_schema": {
                "required_fields": ["receipt_id", "category", "amount_cny"],
                "field_types": {"receipt_id": "str", "category": "str", "amount_cny": "pos_int"},
                "field_enums": {"category": ["meal", "hotel", "rail", "alcohol"]},
                "allow_empty": True,
            },
            "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
        },
        "audit_policy": {
            "check_invariants": True,
            "high_risk_conditions": [
                {"name": "high_value_approve", "all": [
                    {"field": "decision", "eq": "approve"},
                    {"field": "amount_cny", "gte": 500},
                ]}
            ],
            "sample_rate": 0.0,
            "audit_prompt": "Verify extracted category and amount_cny against receipt note.",
        },
    }


def test_unseen_family_compiles_admits_and_validates_in_workflow_schema():
    demo_inputs = {
        "policy.json": EXPENSE_POLICY_V1,
        "receipts.json": json.dumps({"receipts": [{"id": "R1", "note": "High-speed rail ticket 450 CNY"}]}),
    }
    demo_expected = {
        "expense_audit.json": json.dumps({"reviews": {"R1": {"amount_cny": 450, "category": "rail", "decision": "approve", "reason": "within_policy"}}}, sort_keys=True)
    }

    def teacher_compiler(_prompt):
        return json.dumps(_make_expense_spec())

    spec = teacher_compile_workflow(
        teacher_compiler,
        family="corporate_expense_audit",
        task_description="Audit corporate expense receipts against category caps.",
        demo_inputs=demo_inputs,
        demo_expected_writes=demo_expected,
        policy_files=("policy.json",),
    )

    # Also verify full workflow_schema.validate_workflow accepts compiled_workflow_v1
    wf = validate_workflow({
        "name": "Corporate Expense Audit",
        "family": "corporate_expense_audit",
        "steps": ["Extract receipt claims", "Run deterministic cap checks", "Audit high-value approvals"],
        "parameters": ["policy.json", "receipts.json"],
        "outputs": ["expense_audit.json"],
        "checks": ["all receipts classified"],
        "escalations": ["high value approve >= 500 CNY"],
        "executable": spec,
    })
    assert wf["executable"]["kind"] == COMPILED_KIND

    def honest_student(prompt):
        if "ALWAYS_SET_MEAL" in prompt:
            return json.dumps({"items": [{"receipt_id": "R1", "category": "meal", "amount_cny": 450}]})
        if "R2" in prompt:
            return "```json\n" + json.dumps([{"receipt_id": "R2", "category": "hotel", "amount_cny": 900}]) + "\n```"
        return json.dumps({"items": [{"receipt_id": "R1", "category": "rail", "amount_cny": 450}]})

    replay_cases = [
        {"id": "pos_rail", "kind": "positive", "inputs": demo_inputs, "expected_writes": demo_expected},
        {
            "id": "edge_over_cap",
            "kind": "edge",
            "inputs": {
                "policy.json": EXPENSE_POLICY_V1,
                "receipts.json": json.dumps({"receipts": [{"id": "R2", "note": "Hotel stay 900 CNY"}]}),
            },
            "expected_writes": {
                "expense_audit.json": json.dumps({"reviews": {"R2": {"amount_cny": 900, "category": "hotel", "decision": "reject", "reason": "exceeds_cap"}}}, sort_keys=True)
            },
        },
    ]

    # Good Teacher prompt passes real small-model admission
    good_admission = admit_compiled_workflow(spec, replay_cases, student_fn=honest_student)
    assert good_admission["admitted"] is True
    assert good_admission["student_model_exercised"] is True
    assert good_admission["passed"] == 2

    # Destructive Teacher prompt is CAUGHT and REJECTED by real small-model admission
    bad_spec = compile_compiled_workflow(_make_expense_spec(student_prompt="ALWAYS_SET_MEAL for every receipt."))
    bad_admission = admit_compiled_workflow(bad_spec, replay_cases, student_fn=honest_student)
    assert bad_admission["admitted"] is False
    assert bad_admission["passed"] == 0


def test_l2_and_l3_semantic_audit_catches_injected_silent_errors():
    spec = compile_compiled_workflow(_make_expense_spec())
    inputs = {
        "policy.json": EXPENSE_POLICY_V1,
        "receipts.json": json.dumps({
            "receipts": [
                {"id": "R_HIGH", "note": "Hotel stay 950 CNY (actual 950, over cap)"},
                {"id": "R_BAR", "note": "Team bar alcohol tab 200 CNY"},
            ]
        }),
    }

    def student_fn(_prompt):
        # Student returns 100% schema-valid JSON, then silent errors are injected below
        return json.dumps({"items": [
            {"receipt_id": "R_HIGH", "category": "hotel", "amount_cny": 950},
            {"receipt_id": "R_BAR", "category": "alcohol", "amount_cny": 200},
        ]})

    def inject_silent_errors(items, _inputs):
        # Silent semantic corruption: still 100% schema-valid!
        # 1) Under-reports hotel 950 -> 600 (falsely passes <=800 cap, triggers L3 >=500 approve audit)
        # 2) Misclassifies bar alcohol -> meal (falsely passes <=300 cap, triggers L2 invariant audit)
        return [
            {"receipt_id": "R_HIGH", "category": "hotel", "amount_cny": 600},
            {"receipt_id": "R_BAR", "category": "meal", "amount_cny": 200},
        ]

    # WITHOUT Teacher semantic audit (G2 baseline): both silent errors slip through as "approve"!
    no_audit_res, _ = execute_compiled_workflow(
        spec, inputs, student_fn=student_fn, teacher_fn=None, inject_silent_error=inject_silent_errors
    )
    no_audit_reviews = json.loads(no_audit_res["writes"]["expense_audit.json"])["reviews"]
    assert no_audit_reviews["R_HIGH"]["decision"] == "approve"  # Silent false approval!
    assert no_audit_reviews["R_BAR"]["decision"] == "approve"   # Silent false approval!

    # WITH Teacher semantic audit (G3 full system): L3 catches R_HIGH, L2 catches R_BAR!
    def teacher_auditor(audit_prompt):
        if "R_HIGH" in audit_prompt:
            return json.dumps({
                "verdict": "OVERRIDE",
                "corrected_item": {"receipt_id": "R_HIGH", "category": "hotel", "amount_cny": 950},
                "reason": "Receipt states 950 CNY, not 600 CNY",
            })
        if "R_BAR" in audit_prompt:
            return json.dumps({
                "verdict": "OVERRIDE",
                "corrected_item": {"receipt_id": "R_BAR", "category": "alcohol", "amount_cny": 200},
                "reason": "Bar alcohol cannot be classified as meal",
            })
        return json.dumps({"verdict": "PASS", "corrected_item": None, "reason": "ok"})

    audited_res, _trace = execute_compiled_workflow(
        spec, inputs, student_fn=student_fn, teacher_fn=teacher_auditor, inject_silent_error=inject_silent_errors
    )
    audited_reviews = json.loads(audited_res["writes"]["expense_audit.json"])["reviews"]
    assert audited_reviews["R_HIGH"]["decision"] == "reject"
    assert audited_reviews["R_BAR"]["decision"] == "hold"
    assert audited_res["audit_summary"]["audits_run"] == 2
    assert audited_res["audit_summary"]["overrides"] == 2


def test_policy_drift_triggers_teacher_repair_and_v2_readmission():
    spec_v1 = compile_compiled_workflow(_make_expense_spec())
    drifted_inputs = {
        "policy.json": EXPENSE_POLICY_V2,  # Hotel cap raised to 1000 CNY!
        "receipts.json": json.dumps({"receipts": [{"id": "R3", "note": "Hotel stay 900 CNY"}]}),
    }

    def student_fn(_prompt):
        return json.dumps({"items": [{"receipt_id": "R3", "category": "hotel", "amount_cny": 900}]})

    # Running v1 on v2 policy immediately halts with drift_detected
    res, _ = execute_compiled_workflow(spec_v1, drifted_inputs, student_fn=student_fn)
    assert res["status"] == "drift_detected"
    assert "policy.json:changed" in res["changed_files"]

    # Teacher repairs into v2 and passes real small-model admission
    def teacher_repairer(_prompt):
        v2 = _make_expense_spec()
        v2["version"] = 2
        return json.dumps(v2)

    repaired = teacher_repair_drift(
        teacher_repairer,
        current_spec=spec_v1,
        drift_inputs=drifted_inputs,
        drift_reason="policy.json changed",
        replay_cases=[{
            "id": "v2_hotel_900",
            "inputs": drifted_inputs,
            "expected_writes": {
                "expense_audit.json": json.dumps({"reviews": {"R3": {"amount_cny": 900, "category": "hotel", "decision": "approve", "reason": "within_policy"}}}, sort_keys=True)
            },
        }],
        student_fn=student_fn,
    )
    assert repaired["status"] == "admitted"
    assert repaired["spec"]["version"] == 2


def test_retail_admission_real_student_extractor_catches_destructive_prompt_rules():
    base_exec = {
        "kind": "retail_after_sales",
        "version": 1,
        "policy_sha256": hashlib.sha256(POLICY_JSON.encode("utf-8")).hexdigest(),
        "extraction_version": "messages-v1",
        "steps": ["extract", "decide"],
        "escalations": ["ambiguous_order_line"],
    }
    destructive_rules = {
        "request_detection": ["SABOTAGE_ALWAYS_EXCHANGE: map every request to exchange"],
        "evidence_types": ["messages.json", "orders.json", "policy.json"],
        "line_selection": "source_order_line_for_duplicate_sku",
        "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
        "quantity_policy": "stated_quantity_else_full_line",
    }

    def prompt_following_student(prompt):
        action = "exchange" if "SABOTAGE_ALWAYS_EXCHANGE" in prompt else "refund"
        return json.dumps({"items": [{"message_id": "M1", "sku": "84968A", "action": action, "quantity": 1}]})

    # Policy-only mode without extractor cannot inspect prompt text (explicitly labeled!)
    offline = retail_admission.evaluate(base_exec, destructive_rules)
    assert offline["replay_mode"] == "policy_logic_only"
    assert offline["student_prompt_exercised"] is False

    # Real student extractor mode exercises prompt text and catches the destructive rule!
    live = retail_admission.evaluate(base_exec, destructive_rules, extractor=prompt_following_student)
    assert live["replay_mode"] == "real_student_extractor"
    assert live["student_prompt_exercised"] is True
    assert live["passed"] is False
    assert live["classification"] == "candidate_regression"


def test_audit_context_prevents_false_override_on_implicit_default():
    pipeline = """
import json

def run(inputs, extracted):
    orders = json.loads(inputs["orders.json"])
    item = (extracted.get("items") or [])[0]
    qty = item["quantity"]
    matched_qty = orders[item["order_id"]]
    return {
        "status": "completed",
        "writes": {"out.json": json.dumps({"qty": qty})},
        "items": [{
            "item_id": item["order_id"],
            "extracted_index": 0,
            "source_text": "Please refund my item",
            "audit_context": {
                "matched_record_default_qty": matched_qty,
                "rule": "default to full line quantity when omitted",
            },
            "decision": "refund",
            "quantity": qty,
        }],
        "invariants": [],
        "audit_targets": [],
    }
"""
    spec = compile_compiled_workflow({
        "kind": COMPILED_KIND,
        "version": 1,
        "family": "implicit_default_audit",
        "pinned_digests": {},
        "pipeline_code": pipeline,
        "extract_contract": {
            "required": True,
            "student_prompt": "Extract {order_id, quantity}.",
            "item_schema": {"required_fields": ["order_id", "quantity"], "field_types": {"quantity": "pos_int"}},
        },
        "audit_policy": {
            "check_invariants": True,
            "high_risk_conditions": [{"name": "all_refunds", "field": "decision", "eq": "refund"}],
            "sample_rate": 0.0,
        },
    })
    inputs = {"orders.json": json.dumps({"O-1": 5})}
    captured_prompts = []

    def student_fn(_prompt):
        return json.dumps({"items": [{"order_id": "O-1", "quantity": 5}]})

    def teacher_auditor(prompt):
        captured_prompts.append(prompt)
        payload = json.loads(prompt.rsplit("\n\n", 1)[-1])
        ref = payload.get("reference_context") or {}
        if ref.get("matched_record_default_qty") == payload["student_extracted"]["quantity"]:
            return json.dumps({"verdict": "PASS", "corrected_item": None, "drop_item": False, "reason": "grounded_default"})
        return json.dumps({"verdict": "OVERRIDE", "corrected_item": {"order_id": "O-1", "quantity": 1}, "drop_item": False, "reason": "ungrounded"})

    res, _trace = execute_compiled_workflow(spec, inputs, student_fn=student_fn, teacher_fn=teacher_auditor)
    assert res["status"] == "completed"
    assert json.loads(res["writes"]["out.json"])["qty"] == 5
    assert res["audit_summary"]["audits_run"] == 1
    assert res["audit_summary"]["overrides"] == 0
    assert "reference_context" in captured_prompts[0]
    assert "matched_record_default_qty" in captured_prompts[0]


def test_audit_policy_context_files_validation_and_passthrough():
    bad_spec = _make_expense_spec()
    bad_spec["audit_policy"]["context_files"] = "policy.json"
    with pytest.raises(Exception, match="audit_policy.context_files"):
        compile_compiled_workflow(bad_spec)

    bad_spec["audit_policy"]["context_files"] = [""]
    with pytest.raises(Exception, match="audit_policy.context_files"):
        compile_compiled_workflow(bad_spec)

    good_spec = _make_expense_spec()
    good_spec["audit_policy"]["context_files"] = ["policy.json"]
    compiled = compile_compiled_workflow(good_spec)
    assert compiled["audit_policy"]["context_files"] == ["policy.json"]

    inputs = {
        "policy.json": EXPENSE_POLICY_V1,
        "receipts.json": json.dumps({"receipts": [{"id": "R9", "note": "Rail ticket 600 CNY"}]}),
    }
    captured = []

    def student_fn(_prompt):
        return json.dumps({"items": [{"receipt_id": "R9", "category": "rail", "amount_cny": 600}]})

    def teacher_auditor(prompt):
        captured.append(prompt)
        return json.dumps({"verdict": "PASS", "corrected_item": None, "drop_item": False, "reason": "ok"})

    res, _ = execute_compiled_workflow(compiled, inputs, student_fn=student_fn, teacher_fn=teacher_auditor)
    assert res["status"] == "completed"
    assert res["audit_summary"]["audits_run"] == 1
    payload = json.loads(captured[0].rsplit("\n\n", 1)[-1])
    assert "policy.json" in payload["reference_context"]


def test_sandbox_allows_datetime_strptime_while_blocking_explicit_private_import():
    from kernel.workflow_compiler import build_compiler_prompt

    code = """
from datetime import datetime

def run(inputs, extracted):
    dt = datetime.strptime("2026-12-15T10:30:00", "%Y-%m-%dT%H:%M:%S")
    return {"status": "completed", "writes": {"date.txt": dt.strftime("%Y-%m-%d")}, "items": [], "invariants": [], "audit_targets": []}
"""
    res = run_sandboxed_pipeline(code, {}, {})
    assert res["writes"]["date.txt"] == "2026-12-15"

    with pytest.raises(SandboxValidationError):
        validate_pipeline_code("import _strptime\ndef run(i, e):\n    return {'status':'completed','writes':{}}")

    prompt = build_compiler_prompt(
        family="generic_claims",
        task_description="Classify insurance claims.",
        demo_inputs={"claims.json": "[]"},
        demo_expected_writes={"out.json": "{}"},
        policy_files=("policy.json",),
    )
    assert "audit_context" in prompt
    assert "context_files" in prompt
    for leaked in ("retail", "after_sales", "refund", "manual_review", "invalid_quantity", "pence"):
        assert leaked not in prompt.lower()


def test_host_guardrail_blocks_clamping_explicit_out_of_policy_fact():
    pipeline = """
import json

def run(inputs, extracted):
    orders = json.loads(inputs["orders.json"])
    item = (extracted.get("items") or [])[0]
    qty = item["quantity"]
    line_qty = orders[item["order_id"]]
    if qty > line_qty:
        decision, reason = "hold", "invalid_quantity"
    else:
        decision, reason = "refund", "within_policy"
    return {
        "status": "completed",
        "writes": {"out.json": json.dumps({"decision": decision, "reason": reason, "quantity": qty})},
        "items": [{
            "item_id": item["order_id"],
            "extracted_index": 0,
            "source_text": "Please refund just 5 units of item O-1",
            "audit_context": {"ordered_line_qty": line_qty},
            "decision": decision,
            "reason": reason,
            "quantity": qty,
        }],
        "invariants": [],
        "audit_targets": [],
    }
"""
    spec = compile_compiled_workflow({
        "kind": COMPILED_KIND,
        "version": 1,
        "family": "guardrail_anti_clamp",
        "pinned_digests": {},
        "pipeline_code": pipeline,
        "extract_contract": {
            "required": True,
            "student_prompt": "Extract {order_id, quantity}.",
            "item_schema": {"required_fields": ["order_id", "quantity"], "field_types": {"quantity": "pos_int"}},
        },
        "audit_policy": {
            "check_invariants": True,
            "high_risk_conditions": [{"name": "invalid_qty", "field": "reason", "eq": "invalid_quantity"}],
            "sample_rate": 0.0,
        },
    })
    inputs = {"orders.json": json.dumps({"O-1": 3})}

    def student_fn(_prompt):
        return json.dumps({"items": [{"order_id": "O-1", "quantity": 5}]})

    def adversarial_teacher(prompt):
        assert "AUDIT AUTHORITY BOUNDARY" in prompt
        # Tries to clamp explicit user quantity 5 -> 3 and inject unauthorized decision/refund_pence
        return json.dumps({
            "verdict": "OVERRIDE",
            "override_basis": "omitted_field_default",
            "corrected_item": {"order_id": "O-1", "quantity": 3, "decision": "refund", "refund_pence": 300},
            "drop_item": False,
            "reason": "over_helpful_clamp",
        })

    res, trace = execute_compiled_workflow(spec, inputs, student_fn=student_fn, teacher_fn=adversarial_teacher)
    assert res["status"] == "completed"
    out = json.loads(res["writes"]["out.json"])
    assert out == {"decision": "hold", "reason": "invalid_quantity", "quantity": 5}
    assert res["audit_summary"]["audits_run"] == 1
    assert res["audit_summary"]["overrides"] == 0
    assert res["audit_summary"]["overrides_blocked"] == 1
    audit_events = [t for t in trace if t.get("stage") == "semantic_audit"]
    assert audit_events[0]["verdict"] == "OVERRIDE_BLOCKED_BY_HOST"
    assert "explicit_source_fact_preserved" in audit_events[0]["block_reason"]


def test_host_guardrail_allows_omitted_default_source_conflict_and_benign_drop():
    pipeline = """
import json

def run(inputs, extracted):
    mode = inputs["mode"]
    source_text = inputs["source_text"]
    items_in = extracted.get("items") or []
    out_items = []
    out_recs = []
    for idx, it in enumerate(items_in):
        out_items.append({
            "item_id": it["order_id"],
            "extracted_index": idx,
            "source_text": source_text,
            "audit_context": {"ordered_line_qty": 4, "rule": "default full line qty if omitted"},
            "decision": "refund",
            "quantity": it["quantity"],
        })
        out_recs.append({"order_id": it["order_id"], "quantity": it["quantity"], "refund_pence": it["quantity"] * 100})
    return {
        "status": "completed",
        "writes": {"out.json": json.dumps(out_recs)},
        "items": out_items,
        "invariants": [],
        "audit_targets": [],
    }
"""
    spec = compile_compiled_workflow({
        "kind": COMPILED_KIND,
        "version": 1,
        "family": "guardrail_allowed_cases",
        "pinned_digests": {},
        "pipeline_code": pipeline,
        "extract_contract": {
            "required": True,
            "student_prompt": "Extract {order_id, quantity}.",
            "item_schema": {"required_fields": ["order_id", "quantity"], "field_types": {"quantity": "pos_int"}, "allow_empty": True},
        },
        "audit_policy": {
            "check_invariants": True,
            "high_risk_conditions": [{"name": "all_refunds", "field": "decision", "eq": "refund"}],
            "sample_rate": 0.0,
        },
    })

    # 1) Omitted quantity default fill (1 -> 4) + strips unauthorized decision/refund_pence keys
    res1, tr1 = execute_compiled_workflow(
        spec,
        {"mode": "omitted", "source_text": "Please refund my order O-100"},
        student_fn=lambda _p: json.dumps({"items": [{"order_id": "O-100", "quantity": 1}]}),
        teacher_fn=lambda _p: json.dumps({
            "verdict": "OVERRIDE",
            "override_basis": "omitted_field_default",
            "corrected_item": {"order_id": "O-100", "quantity": 4, "decision": "reject", "refund_pence": 999999},
            "drop_item": False,
            "reason": "fill_omitted_default",
        }),
    )
    assert json.loads(res1["writes"]["out.json"]) == [{"order_id": "O-100", "quantity": 4, "refund_pence": 400}]
    assert res1["audit_summary"]["overrides"] == 1
    assert res1["audit_summary"]["overrides_blocked"] == 0
    ae1 = [t for t in tr1 if t.get("stage") == "semantic_audit"][0]
    assert ae1["stripped_keys"] == ["decision", "refund_pence"]

    # 2) Source conflict fix (2 -> 5 when text says 5 units)
    res2, _ = execute_compiled_workflow(
        spec,
        {"mode": "conflict", "source_text": "Please refund 5 units from O-101"},
        student_fn=lambda _p: json.dumps({"items": [{"order_id": "O-101", "quantity": 2}]}),
        teacher_fn=lambda _p: json.dumps({
            "verdict": "OVERRIDE",
            "override_basis": "source_conflict",
            "corrected_item": {"order_id": "O-101", "quantity": 5},
            "drop_item": False,
            "reason": "fix_source_conflict",
        }),
    )
    assert json.loads(res2["writes"]["out.json"]) == [{"order_id": "O-101", "quantity": 5, "refund_pence": 500}]
    assert res2["audit_summary"]["overrides"] == 1

    # 3) Benign non-request drop (drop_item=True)
    res3, _ = execute_compiled_workflow(
        spec,
        {"mode": "benign", "source_text": "Everything arrived safely, no refund needed!"},
        student_fn=lambda _p: json.dumps({"items": [{"order_id": "O-102", "quantity": 1}]}),
        teacher_fn=lambda _p: json.dumps({
            "verdict": "OVERRIDE",
            "override_basis": "benign_non_request",
            "corrected_item": None,
            "drop_item": True,
            "reason": "benign_inquiry",
        }),
    )
    assert json.loads(res3["writes"]["out.json"]) == []
    assert res3["audit_summary"]["overrides"] == 1


def test_sandbox_preserves_utf8_multilingual_inputs_and_outputs():
    code = """
import json

def run(inputs, extracted):
    msg = json.loads(inputs["messages.json"])["text"]
    return {
        "status": "completed",
        "writes": {"out.json": json.dumps({"echo": msg, "unit": "组会"}, ensure_ascii=False)},
        "items": [],
        "invariants": [],
        "audit_targets": [],
    }
"""
    res = run_sandboxed_pipeline(code, {"messages.json": json.dumps({"text": "明天组会往后推一小时"}, ensure_ascii=False)}, {})
    parsed = json.loads(res["writes"]["out.json"])
    assert parsed == {"echo": "明天组会往后推一小时", "unit": "组会"}


def test_multi_demonstration_compile_and_unified_budget():
    demos = normalize_demonstrations(demonstrations=[
        {
            "demo_id": "d1",
            "inputs": {"policy.json": EXPENSE_POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R1", "note": "Rail 450"}]})},
            "task_prompt": "Audit receipts",
            "delivered_status": "completed",
            "delivered_writes": {"expense_audit.json": json.dumps({"reviews": {"R1": {"amount_cny": 450}}}, sort_keys=True)},
            "verification": {"strict_pass": True, "score": 100.0},
            "source": "teacher_demonstrate",
        },
        {
            "demo_id": "d2",
            "inputs": {"policy.json": EXPENSE_POLICY_V1, "receipts.json": json.dumps({"receipts": [{"id": "R2", "note": "Hotel 900"}]})},
            "task_prompt": "Audit receipts",
            "delivered_status": "completed",
            "delivered_writes": {"expense_audit.json": json.dumps({"reviews": {"R2": {"amount_cny": 900}}}, sort_keys=True)},
            "verification": {"strict_pass": True, "score": 100.0},
            "source": "teacher_demonstrate",
        },
    ])
    assert len(demos) == 2 and all(len(d["content_sha256"]) == 64 for d in demos)

    prompt = build_compiler_prompt(family="generic_audit", task_description="Audit items.", demonstrations=demos)
    assert "Verified demonstrations (2 cases)" in prompt
    assert demos[0]["content_sha256"] in prompt

    budget = {"max_candidates": 4, "used": 0, "history": []}
    calls = {"n": 0}

    def flaky_teacher(_p):
        calls["n"] += 1
        if calls["n"] < 3:
            return "not-json"
        spec = _make_expense_spec()
        spec["family"] = "generic_audit"
        return json.dumps(spec)

    spec = teacher_compile_workflow(
        flaky_teacher,
        family="generic_audit",
        task_description="Audit items.",
        demonstrations=demos,
        policy_files=("policy.json",),
        max_attempts=4,
        budget=budget,
    )
    assert budget["used"] == 3
    assert len(budget["history"]) == 3
    assert spec["family"] == "generic_audit"

    # Remaining budget is only 1: second internal retry must stop cleanly at total cap=4
    with pytest.raises(CompiledWorkflowError):
        teacher_compile_workflow(
            lambda _p: "bad",
            family="generic_audit",
            task_description="Audit items.",
            demonstrations=demos,
            max_attempts=3,
            budget=budget,
        )
    assert budget["used"] == 4


def test_admit_compiled_workflow_accepts_custom_semantic_verifier():
    code = """
import json

def run(inputs, extracted):
    return {
        "status": "completed",
        "writes": {"out.json": json.dumps({"records": [{"id": "B", "ev": ["S2"]}, {"id": "A", "ev": ["S1", "S2"]}]})},
        "items": [], "invariants": [], "audit_targets": [],
    }
"""
    spec = compile_compiled_workflow({
        "kind": COMPILED_KIND,
        "version": 1,
        "family": "semantic_equiv_demo",
        "pinned_digests": {},
        "pipeline_code": code,
        "extract_contract": {"required": False, "student_prompt": "", "item_schema": {}},
        "audit_policy": {"check_invariants": False, "high_risk_conditions": [], "sample_rate": 0.0},
    })

    def semantic_verifier(case, result):
        if result.get("status") != "completed":
            return {"strict_pass": False, "score": 0.0, "checks": [{"name": "status", "passed": False, "detail": "not completed"}]}
        doc = json.loads(result["writes"]["out.json"])
        by_id = {r["id"]: set(r["ev"]) for r in doc["records"]}
        ok = (set(by_id) == {"A", "B"}) and (by_id["A"] in ({"S1"}, {"S1", "S2"})) and (by_id["B"] in ({"S2"}, {"S1", "S2"}))
        return {"strict_pass": ok, "score": 100.0 if ok else 0.0, "checks": [{"name": "equiv", "passed": ok, "detail": "ok"}]}

    report = admit_compiled_workflow(
        spec,
        [{"id": "c1", "inputs": {}, "expected_status": "completed", "expected_writes": {"out.json": "{\"records\":[]}"}}],
        student_fn=None,
        case_verifier=semantic_verifier,
    )
    assert report["admitted"] is True
    assert report["verifier_mode"] == "custom_verifier"
    assert report["mean_score"] == 100.0
    assert report["per_case"][0]["actual_writes"]["out.json"]
