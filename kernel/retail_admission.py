"""Host-owned acceptance replay for retail teacher-rule candidates.

The two challenges come from the Benchmark line-resolution set. Expected
reviews stay in the host; the teacher and worker only see execution inputs.
"""
import copy
import hashlib
import json

from .retail_flow import (DEFAULT_RULES, RetailFlowError, compile_retail_flow,
                          execute_retail_flow, rules_digest)
from .retail_samples import POLICY_JSON, POLICY_TEXT

NEGATIVE_RULES = {
    "request_detection": [
        "message text asks for a refund",
        "message text asks for an exchange",
        "message references a specific order",
        "message identifies a product by description or SKU",
        "when a SKU appears on multiple order lines, use the source record order line number",
    ],
    "evidence_types": ["messages.json", "orders.json", "policy.json"],
    "line_selection": "unique_sku_only",
    "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
    "quantity_policy": "stated_quantity_else_full_line",
}
NEGATIVE_RULES_SHA256 = "20d856d37991981b1a7e6a61e41f73bb495639464ca5ccf38bd0250792ec712a"

POSITIVE_RULES = {
    "request_detection": [
        "Message text explicitly asks for a refund or exchange",
        "Message references an order and a product/description to be returned",
        "If a SKU appears on multiple order lines, use the source record order line number to disambiguate",
        "Match the requested product to the order line by description or SKU",
    ],
    "evidence_types": ["messages.json", "orders.json", "policy.json"],
    "line_selection": "source_order_line_for_duplicate_sku",
    "normalization": ["fenced_json", "wrapper_object_array"],
    "quantity_policy": "stated_quantity_else_full_line",
}
POSITIVE_RULES_SHA256 = "1f9960a4c006f447f0ea146fe090b664c6c91837fd1b1409176bb689a45f2070"

CUSTOMER = "C-573325"
ORDER_ID = "573325"
LINES = [
    {"line_no": 1, "sku": "84968A", "description": "SET OF 16 VINTAGE ROSE CUTLERY",
     "quantity": 4, "unit_price_pence": 1275},
    {"line_no": 2, "sku": "84968A", "description": "SET OF 16 VINTAGE ROSE CUTLERY",
     "quantity": 24, "unit_price_pence": 1095},
]
WORKER_ITEMS = [{"message_id": "M1", "sku": "84968A", "action": "refund", "quantity": 1}]


def _inputs(order_line_no, text):
    order = {"order_id": ORDER_ID, "order_time": "2011-10-30T10:58:00",
             "customer": CUSTOMER, "lines": copy.deepcopy(LINES)}
    message = {"message_id": "M1", "order_id": ORDER_ID, "customer": CUSTOMER,
               "received_time": "2011-10-31T10:58:00", "text": text}
    if order_line_no is not None:
        message["order_line_no"] = order_line_no
    return {
        "orders.json": json.dumps({"orders": [order]}, ensure_ascii=False),
        "cancellations.json": json.dumps({"cancellations": []}),
        "messages.json": json.dumps({"messages": [message]}, ensure_ascii=False),
        "policy.json": POLICY_JSON,
        "policy.txt": POLICY_TEXT,
    }


def _expected(decision, line_no, quantity, refund_pence, reason, evidence_lines):
    return {"reviews": {"M1#84968A": {
        "order_id": ORDER_ID, "line_no": line_no, "sku": "84968A",
        "decision": decision, "quantity": quantity, "refund_pence": refund_pence,
        "policy_version": "v1", "reason": reason,
        "evidence": sorted(["messages.json:M1", "policy.json:v1"]
                           + ["orders.json:%s:%s" % (ORDER_ID, line) for line in evidence_lines]),
    }}}


CHALLENGES = [
    {
        "id": "duplicate_sku_without_source_line",
        "title": "同 SKU 两行，源记录未指定行号",
        "inputs": _inputs(None, "I'd like a refund for one vintage rose cutlery set."),
        "worker_items": WORKER_ITEMS,
        "expected": _expected("hold", 0, 0, 0, "ambiguous_order_line", [1, 2]),
    },
    {
        "id": "duplicate_sku_explicit_line_2",
        "title": "同 SKU 两行，源记录指定第 2 行",
        "inputs": _inputs(2, "Please refund one vintage rose cutlery set on order line 2."),
        "worker_items": WORKER_ITEMS,
        "expected": _expected("refund", 2, 1, 1095, "within_policy", [2]),
    },
]


def acceptance_digest(value):
    body = {key: item for key, item in value.items() if key != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _run(spec, challenge, extractor=None):
    items = challenge["worker_items"]

    def _default_extractor(_prompt):
        return json.dumps({"items": items}, ensure_ascii=False)

    active_extractor = extractor if extractor is not None else _default_extractor
    try:
        result, trace = execute_retail_flow(spec, challenge["inputs"], extractor=active_extractor)
    except (RetailFlowError, ValueError, TypeError) as exc:
        return {"status": "replay_error", "reason": str(exc)[:200], "actual": None}
    if result.get("status") != "completed":
        return {"status": "replay_error", "reason": result.get("reason", "not_completed"),
                "actual": None}
    actual = json.loads(result["writes"]["after_sales_review.json"])
    wanted = challenge["expected"]
    mismatches = []
    for key, expected in wanted["reviews"].items():
        got = (actual.get("reviews") or {}).get(key)
        if got is None:
            mismatches.append({"item": key, "field": "missing"})
            continue
        for field in ("decision", "line_no", "quantity", "refund_pence", "reason",
                      "evidence", "order_id", "sku", "policy_version"):
            if got.get(field) != expected.get(field):
                mismatches.append({"item": key, "field": field,
                                   "expected": expected.get(field), "actual": got.get(field)})
    extra = sorted(set((actual.get("reviews") or {})) - set(wanted["reviews"]))
    if extra:
        mismatches.append({"item": ",".join(extra), "field": "unexpected_review"})
    return {"status": "passed" if not mismatches else "failed",
            "mismatches": mismatches, "actual": actual}


def _failure_detail(challenge, arm, result):
    if result["status"] == "replay_error":
        return {"case": challenge["id"], "classification": "replay_error",
                "reason": result.get("reason", "")}
    mismatch = next((item for item in result.get("mismatches", [])
                     if item.get("field") != "unexpected_review"), None)
    if not mismatch:
        return {"case": challenge["id"], "classification": "replay_error",
                "reason": "unexpected_review"}
    key = mismatch.get("item")
    expected = challenge["expected"]["reviews"].get(key, {})
    actual = (result.get("actual") or {}).get("reviews", {}).get(key, {})
    return {"case": challenge["id"], "classification": arm,
            "item": key,
            "line_no": actual.get("line_no", 0),
            "expected_line_no": expected.get("line_no", 0),
            "expected_decision": expected.get("decision"),
            "actual_decision": actual.get("decision"),
            "expected_reason": expected.get("reason"),
            "actual_reason": actual.get("reason") or result.get("reason", ""),
            "field": mismatch.get("field")}


def evaluate(base_executable, candidate_rules, *, extractor=None):
    """Paired replay with optional real student extractor.

    When `extractor` is supplied, the candidate's compiled extraction prompt
    (including teacher-authored `request_detection` and `normalization` rules)
    is actually sent to the small model instead of using a static fixture.
    """
    base_executable = {key: value for key, value in (base_executable or {}).items()
                       if key != "rules"}
    base_spec = compile_retail_flow(base_executable)
    candidate_spec = compile_retail_flow({**base_executable, "rules": candidate_rules})
    cases = []
    failure = None
    for challenge in CHALLENGES:
        base = _run(base_spec, challenge, extractor=extractor)
        candidate = _run(candidate_spec, challenge, extractor=extractor)
        if base["status"] == "replay_error":
            classification = "replay_error"
        elif base["status"] != "passed":
            classification = "baseline_abnormal"
        elif candidate["status"] == "replay_error":
            classification = "replay_error"
        elif candidate["status"] != "passed":
            classification = "candidate_regression"
        else:
            classification = "passed"
        case = {"case": challenge["id"], "title": challenge["title"],
                "classification": classification, "baseline": base["status"],
                "candidate": candidate["status"]}
        if classification != "passed" and failure is None:
            arm = "candidate" if classification == "candidate_regression" else "baseline"
            result = candidate if arm == "candidate" else base
            detail = _failure_detail(challenge, arm, result)
            detail["classification"] = classification
            case["failure"] = detail
            failure = detail
        cases.append(case)
    priority = {"replay_error": 3, "baseline_abnormal": 2, "candidate_regression": 1, "passed": 0}
    classification = max((case["classification"] for case in cases),
                         key=lambda value: priority[value], default="replay_error")
    acceptance = {
        "passed": classification == "passed",
        "classification": classification,
        "replay_mode": "real_student_extractor" if extractor is not None else "policy_logic_only",
        "student_prompt_exercised": extractor is not None,
        "base_rules_sha256": rules_digest(DEFAULT_RULES),
        "candidate_rules_sha256": rules_digest(candidate_rules),
        "cases": cases,
    }
    if failure is not None:
        acceptance["failure"] = failure
    acceptance["digest"] = acceptance_digest(acceptance)
    return acceptance
