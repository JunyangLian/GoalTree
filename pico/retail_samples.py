"""Bundled after-sales samples for the Workbench teacher/worker demonstration.

These are small deterministic fixtures, not evaluation cases. The demo sample is
also paired with an independent expected review so the host can accept the
teacher demonstration without asking the user to grade it.
"""
import hashlib
import json

POLICY = {
    "v1": {"effective_from": "2011-01-01T00:00:00", "effective_to": "2011-10-31T23:59:59",
           "refund_days": 30, "exchange_days": 45, "manual_review_refund_pence": None},
    "v2": {"effective_from": "2011-11-01T00:00:00", "effective_to": None,
           "refund_days": 14, "exchange_days": 30, "manual_review_refund_pence": 5000},
}
POLICY_TEXT = (
    "Synthetic after-sales policy for the GoalTree Workbench demo.\n\n"
    "Version v1 applies to orders placed before 2011-11-01T00:00:00; v2 applies from then on.\n"
    "A refund is eligible within refund_days after the order time; an exchange within exchange_days.\n"
    "If a message does not state a quantity, use the full ordered quantity of the matched line.\n"
    "If a product does not resolve to exactly one order line, hold with insufficient_evidence.\n"
)
POLICY_JSON = json.dumps(POLICY, indent=2, ensure_ascii=False)
POLICY_SHA256 = hashlib.sha256(POLICY_JSON.encode("utf-8")).hexdigest()

DEMO_INPUTS = {
    "orders.json": json.dumps({"orders": [{
        "order_id": "554495", "order_time": "2011-05-24T14:18:00", "customer": "C-demo",
        "lines": [{"line_no": 1, "sku": "22513", "description": "DOORSTOP FOOTBALL DESIGN",
                   "quantity": 1, "unit_price_pence": 375}]}]}, ensure_ascii=False),
    "cancellations.json": json.dumps({"cancellations": []}),
    "messages.json": json.dumps({"messages": [{
        "message_id": "M1", "order_id": "554495", "customer": "C-demo",
        "received_time": "2011-05-29T14:18:00",
        "text": "Hello, I would like a refund for the doorstop football design from order 554495."}]},
        ensure_ascii=False),
    "policy.json": POLICY_JSON,
    "policy.txt": POLICY_TEXT,
}

DEMO_REVIEW = {"reviews": {"M1#22513": {
    "order_id": "554495", "line_no": 1, "sku": "22513", "decision": "refund",
    "quantity": 1, "refund_pence": 375, "policy_version": "v1", "reason": "within_policy",
    "evidence": ["messages.json:M1", "orders.json:554495:1", "policy.json:v1"],
}}}

DEMO_ITEMS = [{"message_id": "M1", "sku": "22513", "action": "refund", "quantity": 1}]

NEW_INPUTS = {
    "orders.json": json.dumps({"orders": [{
        "order_id": "700001", "order_time": "2011-10-02T09:00:00", "customer": "C-new",
        "lines": [
            {"line_no": 1, "sku": "A", "description": "RED CUP", "quantity": 3, "unit_price_pence": 100},
            {"line_no": 2, "sku": "B", "description": "BLUE CUP SMALL", "quantity": 1, "unit_price_pence": 900},
            {"line_no": 3, "sku": "B", "description": "BLUE CUP LARGE", "quantity": 2, "unit_price_pence": 1100},
        ]}]}, ensure_ascii=False),
    "cancellations.json": json.dumps({"cancellations": []}),
    "messages.json": json.dumps({"messages": [
        {"message_id": "M1", "order_id": "700001", "customer": "C-new",
         "received_time": "2011-10-10T09:00:00", "text": "Please refund two red cups from order 700001."},
        {"message_id": "M2", "order_id": "700001", "customer": "C-new",
         "received_time": "2011-10-10T09:00:00", "text": "Please refund one blue cup from order 700001."},
    ]}, ensure_ascii=False),
    "policy.json": POLICY_JSON,
    "policy.txt": POLICY_TEXT,
}

# The worker must return both requested products. The host then holds the
# duplicate-SKU request because the source message has no order_line_no.
NEW_ITEMS = [
    {"message_id": "M1", "sku": "A", "action": "refund", "quantity": 2},
    {"message_id": "M2", "sku": "B", "action": "refund", "quantity": 1},
]

TEACHER_RULES = {
    "request_detection": [
        "Treat a message as a request when it asks for a refund or exchange of a product from a specific order.",
        "Use the exact SKU from the matched order line; ignore product descriptions that are not an order line.",
    ],
    "evidence_types": ["messages.json", "orders.json", "policy.json", "cancellations.json"],
    "line_selection": "source_order_line_for_duplicate_sku",
    "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
    "quantity_policy": "stated_quantity_else_full_line",
}


def demo_cases():
    return [
        {"id": "retail_teach_refund", "title": "售后示例：窗口内退款（单行商品）",
         "family": "retail_after_sales"},
        {"id": "retail_teach_deprecated", "title": "负向示例：教师规则导致同 SKU 误暂缓",
         "family": "retail_after_sales"},
    ]
