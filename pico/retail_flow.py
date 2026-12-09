"""Frozen retail after-sales flow: deterministic facts plus optional extraction.

The program owns order/cancellation/policy facts and amounts. A model only maps
each message to the ordered product lines and the requested action; when the
model reply is unusable the caller may escalate to a second model.
"""
import hashlib
import json
import re
from datetime import datetime


FAMILY = "retail_after_sales"
OUTPUT = "after_sales_review.json"
FILE_KEYS = ("cancellations.json", "messages.json", "orders.json", "policy.json", "policy.txt")
DECISIONS = ("refund", "exchange", "hold", "reject")
ITEM_FIELDS = {"message_id", "sku", "action", "quantity"}
JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)


class RetailFlowError(ValueError):
    pass


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_retail_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "policy_sha256",
                                                       "extraction_version", "steps", "escalations"}
            or spec["kind"] != FAMILY or type(spec["version"]) is not int or spec["version"] != 1
            or not isinstance(spec["policy_sha256"], str) or len(spec["policy_sha256"]) != 64
            or spec["extraction_version"] != "messages-v1"
            or not isinstance(spec["steps"], list) or not 1 <= len(spec["steps"]) <= 8
            or not all(isinstance(step, str) and 1 <= len(step) <= 200 for step in spec["steps"])
            or not isinstance(spec["escalations"], list) or len(spec["escalations"]) > 8
            or not all(isinstance(item, str) and 1 <= len(item) <= 200 for item in spec["escalations"])):
        raise RetailFlowError("invalid retail workflow")
    return dict(spec)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RetailFlowError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _items_wrapper(value):
    return isinstance(value, dict) and value.keys() == {"items"} and isinstance(value["items"], list)


def _normalize_extraction(text):
    if not isinstance(text, str):
        raise RetailFlowError("expected extraction text")
    text = text.strip()
    fence = JSON_FENCE.fullmatch(text)
    try:
        value = json.loads(fence[1] if fence else text, object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, RecursionError) as error:
        raise RetailFlowError("model returned invalid JSON") from error
    if _items_wrapper(value):
        entries, shape = value["items"], "object"
    elif isinstance(value, list) and value and all(_items_wrapper(group) for group in value):
        entries, shape = [entry for group in value for entry in group["items"]], "wrapper_array"
    elif isinstance(value, list) and value and all(isinstance(entry, dict) and entry.keys() == ITEM_FIELDS
                                                   for entry in value):
        entries, shape = value, "item_array"
    else:
        raise RetailFlowError("expected an items object or a homogeneous extraction array")
    return entries, f"fenced_{shape}" if fence else shape


def _time(value):
    return datetime.fromisoformat(value)


def extraction_prompt(inputs):
    orders = json.loads(inputs["orders.json"])["orders"]
    messages = json.loads(inputs["messages.json"])["messages"]
    visible = [{"order_id": order["order_id"],
                "lines": [{"line_no": line["line_no"], "sku": line["sku"],
                           "description": line["description"], "quantity": line["quantity"]}
                          for line in order["lines"]]}
               for order in orders]
    return (
        "Extract every after-sales request from the customer messages. "
        "Return one item per requested product per message as "
        '{"items":[{"message_id":"M1","sku":"<exact sku>","action":"refund|exchange","quantity":<positive integer>}]}. '
        "Use only the listed order lines. Quantity is the number of units the customer wants handled; "
        "if the message does not state a quantity, use the full quantity of the matched order line. "
        "Do not decide eligibility, do not add policy or amounts, and return JSON only.\n\n"
        + json.dumps({"messages": [{"message_id": message["message_id"], "order_id": message["order_id"],
                                    "text": message["text"]} for message in messages],
                      "orders": visible}, ensure_ascii=False))


def parse_extraction(text, inputs):
    entries, shape = _normalize_extraction(text)
    orders = {order["order_id"]: order for order in json.loads(inputs["orders.json"])["orders"]}
    messages = {message["message_id"]: message for message in json.loads(inputs["messages.json"])["messages"]}
    items, seen = [], set()
    for entry in entries:
        if (not isinstance(entry, dict) or entry.keys() != ITEM_FIELDS
                or not isinstance(entry["message_id"], str) or entry["message_id"] not in messages
                or not isinstance(entry["sku"], str) or entry["action"] not in ("refund", "exchange")
                or type(entry["quantity"]) is not int or entry["quantity"] < 1):
            raise RetailFlowError("invalid extraction item")
        message = messages[entry["message_id"]]
        order = orders.get(message["order_id"])
        if order is None or not any(line["sku"] == entry["sku"] for line in order["lines"]):
            raise RetailFlowError(f"{entry['message_id']}: unknown order line")
        key = (entry["message_id"], entry["sku"])
        if key in seen:
            raise RetailFlowError(f"{entry['message_id']}: duplicate product")
        seen.add(key)
        items.append({"message_id": entry["message_id"], "order_id": order["order_id"],
                      "sku": entry["sku"], "action": entry["action"], "quantity": entry["quantity"]})
    missing = [message_id for message_id in messages if not any(item["message_id"] == message_id for item in items)]
    if missing:
        raise RetailFlowError(f"missing message items: {','.join(sorted(missing))}")
    return items, shape


def _version(rules, order_time):
    for version, policy in sorted(rules.items()):
        start = _time(policy["effective_from"])
        end = policy.get("effective_to")
        if start <= order_time and (end is None or order_time <= _time(end)):
            return version, policy
    raise RetailFlowError("no policy version for order time")


def _evidence(message_id, order_id, line_numbers, version, cancellation_id=None):
    proof = [f"messages.json:{message_id}", f"policy.json:{version}"]
    proof.extend(f"orders.json:{order_id}:{line_no}" for line_no in line_numbers)
    if cancellation_id:
        proof.append(f"cancellations.json:{cancellation_id}")
    return sorted(proof)


def _order_line(order, message, sku):
    candidates = [line for line in order["lines"] if line["sku"] == sku] if order else []
    if len(candidates) <= 1:
        return candidates[0] if candidates else None, candidates
    # Only the source record can supply a structured line reference.
    trusted_line = message.get("order_line_no")
    matching = [line for line in candidates if type(trusted_line) is int and line["line_no"] == trusted_line]
    return matching[0] if len(matching) == 1 else None, candidates


def decide(inputs, items):
    orders = {order["order_id"]: order for order in json.loads(inputs["orders.json"])["orders"]}
    messages = {message["message_id"]: message for message in json.loads(inputs["messages.json"])["messages"]}
    cancellations = json.loads(inputs["cancellations.json"])["cancellations"]
    rules = json.loads(inputs["policy.json"])
    reviews, trace = {}, []
    for item in items:
        message = messages[item["message_id"]]
        order = orders.get(message["order_id"])
        key = f"{item['message_id']}#{item['sku']}"
        line, candidates = _order_line(order, message, item["sku"])
        version, policy = _version(rules, _time(order["order_time"])) if order else ("v1", {})
        decision, reason, cancellation_id = None, None, None
        if line is None:
            decision = "hold"
            reason = "ambiguous_order_line" if candidates else "insufficient_evidence"
        else:
            customer = order.get("customer")
            if customer is None or message.get("customer") != customer:
                decision, reason = "hold", "identity_unverified"
            else:
                match = next((cancel for cancel in cancellations
                              if cancel.get("sku") == line["sku"]
                              and cancel.get("quantity") == line["quantity"]
                              and cancel.get("unit_price_pence") == line["unit_price_pence"]
                              and cancel.get("original_order_id") in (None, order["order_id"])
                              and cancel.get("customer") in (None, customer)), None)
                if match is not None:
                    cancellation_id = match.get("cancellation_id")
                    if match.get("customer") is None and match.get("original_order_id") is None:
                        decision, reason = "hold", "insufficient_evidence"
                    else:
                        decision, reason = "reject", "already_cancelled"
        if decision is None:
            days = (_time(message["received_time"]) - _time(order["order_time"])).total_seconds() / 86400
            window = policy.get(f"{item['action']}_days", 0)
            if days > window:
                decision, reason = "reject", "outside_window"
            elif item["quantity"] > line["quantity"]:
                decision, reason = "hold", "invalid_quantity"
            elif (item["action"] == "refund" and policy.get("manual_review_refund_pence") is not None
                  and item["quantity"] * line["unit_price_pence"] >= policy["manual_review_refund_pence"]):
                decision, reason = "hold", "manual_review"
            else:
                decision, reason = item["action"], "within_policy"
        refund = item["quantity"] * line["unit_price_pence"] if decision == "refund" else 0
        order_id = order["order_id"] if order else message["order_id"]
        line_numbers = [line["line_no"]] if line else [candidate["line_no"] for candidate in candidates]
        reviews[key] = {
            "order_id": order_id, "line_no": line["line_no"] if line else 0,
            "sku": item["sku"], "decision": decision, "quantity": item["quantity"] if line else 0,
            "refund_pence": refund, "policy_version": version, "reason": reason,
            "evidence": _evidence(item["message_id"], order_id, line_numbers, version, cancellation_id),
        }
        trace.append({"invoice": key, "decider": "program", "decision": decision, "reason": reason})
    return {"status": "completed", "writes": {OUTPUT: json.dumps({"reviews": reviews}, ensure_ascii=False)}}, trace


def execute_retail_flow(spec, inputs, *, extractor, escalator=None):
    if not isinstance(inputs.get("policy.json"), str) or policy_digest(inputs["policy.json"]) != spec["policy_sha256"]:
        raise RetailFlowError("retail policy changed or is unavailable")
    prompt = extraction_prompt(inputs)
    error = None
    text = None
    try:
        text = extractor(prompt)
        items, shape = parse_extraction(text, inputs)
        actor = "primary"
    except (RetailFlowError, ValueError, TypeError) as exc:
        error = str(exc)[:200]
        items = None
        actor = "primary"
    if items is None and escalator is not None:
        actor = "escalated"
        try:
            text = escalator(prompt + f"\n\nPrevious extraction was invalid: {error}. Re-extract.")
            items, shape = parse_extraction(text, inputs)
        except (RetailFlowError, ValueError, TypeError) as exc:
            error = str(exc)[:200]
            items = None
    if items is None:
        return {"status": "needs_review", "reason": "conflicting_required"}, [
            {"stage": "retail_extract", "actor": actor, "status": "failed", "error": error}]
    result, trace = decide(inputs, items)
    return result, [{"stage": "retail_extract", "actor": actor, "status": "completed",
                     "items": len(items), "response_shape": shape, "fallback_reason": error}, *trace]
