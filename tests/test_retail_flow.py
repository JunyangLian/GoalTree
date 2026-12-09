import json

import pytest

from pico.retail_flow import (FAMILY, RetailFlowError, compile_retail_flow, execute_retail_flow,
                              policy_digest)


POLICY = {
    "v1": {"effective_from": "2011-01-01T00:00:00", "effective_to": "2011-10-31T23:59:59",
           "refund_days": 30, "exchange_days": 45, "manual_review_refund_pence": None},
    "v2": {"effective_from": "2011-11-01T00:00:00", "effective_to": None,
           "refund_days": 14, "exchange_days": 30, "manual_review_refund_pence": 5000},
}
INPUTS = {
    "orders.json": json.dumps({"orders": [{"order_id": "1", "order_time": "2011-10-01T10:00:00",
                                            "customer": "C-1", "lines": [
                                                {"line_no": 1, "sku": "A", "description": "RED CUP",
                                                 "quantity": 4, "unit_price_pence": 100}]}]}),
    "cancellations.json": json.dumps({"cancellations": []}),
    "messages.json": json.dumps({"messages": [{"message_id": "M1", "order_id": "1", "customer": "C-1",
                                                "received_time": "2011-10-05T10:00:00",
                                                "text": "refund the red cup"}]}),
    "policy.json": json.dumps(POLICY),
    "policy.txt": "synthetic",
}


def spec():
    return compile_retail_flow({"kind": FAMILY, "version": 1,
                                "policy_sha256": policy_digest(INPUTS["policy.json"]),
                                "extraction_version": "messages-v1",
                                "steps": ["extract"], "escalations": ["invalid"]})


def test_extraction_is_validated_and_escalated():
    result, trace = execute_retail_flow(
        spec(), INPUTS, extractor=lambda prompt: "not json",
        escalator=lambda prompt: json.dumps({"items": [{"message_id": "M1", "sku": "A",
                                                        "action": "refund", "quantity": 4}]}))
    assert result["status"] == "completed"
    assert trace[0]["actor"] == "escalated"
    review = json.loads(result["writes"]["after_sales_review.json"])["reviews"]["M1#A"]
    assert review["decision"] == "refund" and review["refund_pence"] == 400


def test_unusable_extraction_without_escalation_requests_review():
    result, _ = execute_retail_flow(spec(), INPUTS, extractor=lambda prompt: json.dumps({"items": []}))
    assert result["status"] == "needs_review"


def test_policy_digest_and_policy_version_are_enforced():
    changed = dict(INPUTS, **{"policy.json": json.dumps(POLICY) + " "})
    try:
        execute_retail_flow(spec(), changed, extractor=lambda prompt: "{}")
    except RetailFlowError as error:
        assert "policy" in str(error)
    else:
        raise AssertionError("policy mismatch was accepted")


def test_observed_response_shapes_keep_all_messages_without_escalation():
    messages = json.loads(INPUTS["messages.json"])
    messages["messages"].append({**messages["messages"][0], "message_id": "M2"})
    inputs = {**INPUTS, "messages.json": json.dumps(messages)}
    items = [{"message_id": key, "sku": "A", "action": "refund", "quantity": 1} for key in ("M1", "M2")]
    for payload, shape in (
        (json.dumps([{"items": items}]), "wrapper_array"),
        (f'```json\n{json.dumps([{"items": [item]} for item in items])}\n```', "fenced_wrapper_array"),
        (json.dumps(items), "item_array"),
    ):
        def unexpected_escalation(prompt):
            pytest.fail("Valid normalized extraction escalated")

        result, trace = execute_retail_flow(spec(), inputs, extractor=lambda prompt: payload,
                                            escalator=unexpected_escalation)
        reviews = json.loads(result["writes"]["after_sales_review.json"])["reviews"]
        assert set(reviews) == {"M1#A", "M2#A"}
        assert trace[0]["response_shape"] == shape


@pytest.mark.parametrize("case", ["duplicate_items", "duplicate_keys", "mixed", "extra_text", "unknown_sku"])
def test_normalization_does_not_accept_malformed_or_unknown_items(case):
    item = {"message_id": "M1", "sku": "A", "action": "refund", "quantity": 1}
    payloads = {
        "duplicate_items": json.dumps([{"items": [item]}, {"items": [item]}]),
        "duplicate_keys": '{"items": [], "items": [' + json.dumps(item) + ']}',
        "mixed": json.dumps([{"items": [item]}, item]),
        "extra_text": f'```json\n{json.dumps([item])}\n```\nThe request is approved.',
        "unknown_sku": json.dumps([{**item, "sku": "UNKNOWN"}]),
    }
    result, _ = execute_retail_flow(spec(), INPUTS, extractor=lambda prompt: payloads[case])
    assert result == {"status": "needs_review", "reason": "conflicting_required"}


@pytest.mark.parametrize("trusted_line", [None, 2, 999])
def test_duplicate_sku_requires_evidence_and_preserves_other_delivery(trusted_line):
    orders = json.loads(INPUTS["orders.json"])
    first = orders["orders"][0]["lines"][0]
    second = {**first, "line_no": 2, "unit_price_pence": 900}
    third = {**first, "line_no": 3, "sku": "B", "description": "BLUE CUP"}
    messages = json.loads(INPUTS["messages.json"])
    messages["messages"][0].update(order_line_no=trusted_line, text="Refund the red and blue cups.")
    items = [{"message_id": "M1", "sku": sku, "action": "refund", "quantity": 1} for sku in ("A", "B")]
    for order in ([first, second, third], [second, first, third]):
        orders["orders"][0]["lines"] = order
        inputs = {**INPUTS, "orders.json": json.dumps(orders), "messages.json": json.dumps(messages)}
        result, _ = execute_retail_flow(spec(), inputs, extractor=lambda prompt: json.dumps(items))
        reviews = json.loads(result["writes"]["after_sales_review.json"])["reviews"]
        red = reviews["M1#A"]
        if trusted_line == 2:
            assert (red["decision"], red["line_no"], red["refund_pence"]) == ("refund", 2, 900)
        else:
            assert (red["decision"], red["reason"], red["refund_pence"], red["quantity"]) == (
                "hold", "ambiguous_order_line", 0, 0)
            assert red["evidence"] == ["messages.json:M1", "orders.json:1:1", "orders.json:1:2", "policy.json:v1"]
        assert (reviews["M1#B"]["decision"], reviews["M1#B"]["refund_pence"]) == ("refund", 100)
