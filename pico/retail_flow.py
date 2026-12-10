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

RULES_VERSION = "retail-rules-v1"
RULE_KEYS = {"request_detection", "evidence_types", "line_selection",
             "normalization", "quantity_policy"}
EVIDENCE_TYPES = ("messages.json", "orders.json", "policy.json", "cancellations.json")
REQUIRED_EVIDENCE = ("messages.json", "orders.json", "policy.json")
LINE_SELECTIONS = ("source_order_line_for_duplicate_sku", "unique_sku_only")
NORMALIZATIONS = ("fenced_json", "wrapper_object_array", "item_array")
QUANTITY_POLICIES = ("stated_quantity_else_full_line",)
DEFAULT_RULES = {
    "request_detection": [
        "Find every customer message that asks for a refund or an exchange.",
        "Use the exact SKU from the matched order line, not the product description.",
    ],
    "evidence_types": list(REQUIRED_EVIDENCE),
    "line_selection": "source_order_line_for_duplicate_sku",
    "normalization": list(NORMALIZATIONS),
    "quantity_policy": "stated_quantity_else_full_line",
}


class RetailFlowError(ValueError):
    pass


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rules_digest(rules):
    return hashlib.sha256(json.dumps(rules, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _string_list(value, name, allowed=None, minimum=1, maximum=8, limit=300):
    if (not isinstance(value, list) or not minimum <= len(value) <= maximum
            or not all(isinstance(item, str) and 1 <= len(item.strip()) <= limit for item in value)):
        raise RetailFlowError("%s must contain %d..%d short strings" % (name, minimum, maximum))
    cleaned = [item.strip() for item in value]
    if len(set(cleaned)) != len(cleaned):
        raise RetailFlowError("%s contains duplicate entries" % name)
    if allowed is not None and any(item not in allowed for item in cleaned):
        raise RetailFlowError("%s contains an unsupported value" % name)
    return cleaned


def compile_rules(value):
    """Validate teacher-authored extraction rules; the host keeps all authority."""
    if not isinstance(value, dict) or set(value) != RULE_KEYS:
        raise RetailFlowError("rules must define request_detection, evidence_types, "
                              "line_selection, normalization and quantity_policy")
    detection = _string_list(value["request_detection"], "request_detection")
    evidence = _string_list(value["evidence_types"], "evidence_types",
                            allowed=EVIDENCE_TYPES, maximum=4, limit=80)
    if not set(REQUIRED_EVIDENCE) <= set(evidence):
        raise RetailFlowError("evidence_types must include messages.json, orders.json and policy.json")
    if value["line_selection"] not in LINE_SELECTIONS:
        raise RetailFlowError("line_selection is unsupported")
    normalization = _string_list(value["normalization"], "normalization",
                                 allowed=NORMALIZATIONS, maximum=3, limit=80)
    if value["quantity_policy"] not in QUANTITY_POLICIES:
        raise RetailFlowError("quantity_policy is unsupported")
    return {"request_detection": detection, "evidence_types": evidence,
            "line_selection": value["line_selection"],
            "normalization": normalization,
            "quantity_policy": value["quantity_policy"]}


def compile_retail_flow(spec):
    allowed = {"kind", "version", "policy_sha256", "extraction_version",
               "steps", "escalations", "rules"}
    if (not isinstance(spec, dict) or set(spec) - allowed
            or not {"kind", "version", "policy_sha256", "extraction_version",
                    "steps", "escalations"} <= set(spec)
            or spec["kind"] != FAMILY or type(spec["version"]) is not int or spec["version"] != 1
            or not isinstance(spec["policy_sha256"], str) or len(spec["policy_sha256"]) != 64
            or spec["extraction_version"] != "messages-v1"
            or not isinstance(spec["steps"], list) or not 1 <= len(spec["steps"]) <= 8
            or not all(isinstance(step, str) and 1 <= len(step) <= 200 for step in spec["steps"])
            or not isinstance(spec["escalations"], list) or len(spec["escalations"]) > 8
            or not all(isinstance(item, str) and 1 <= len(item) <= 200 for item in spec["escalations"])):
        raise RetailFlowError("invalid retail workflow")
    result = dict(spec)
    result["rules"] = compile_rules(spec["rules"]) if "rules" in spec else dict(DEFAULT_RULES)
    return result


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RetailFlowError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _items_wrapper(value):
    return isinstance(value, dict) and value.keys() == {"items"} and isinstance(value["items"], list)


def _normalize_extraction(text, allowed=None):
    if not isinstance(text, str):
        raise RetailFlowError("expected extraction text")
    text = text.strip()
    fence = JSON_FENCE.fullmatch(text)
    try:
        value = json.loads(fence[1] if fence else text, object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, RecursionError) as error:
        raise RetailFlowError("model returned invalid JSON") from error
    if _items_wrapper(value):
        entries, shape, kind = value["items"], "object", "object"
    elif isinstance(value, list) and value and all(_items_wrapper(group) for group in value):
        entries, shape, kind = ([entry for group in value for entry in group["items"]],
                                "wrapper_array", "wrapper_object_array")
    elif isinstance(value, list) and value and all(isinstance(entry, dict) and entry.keys() == ITEM_FIELDS
                                                   for entry in value):
        entries, shape, kind = value, "item_array", "item_array"
    else:
        raise RetailFlowError("expected an items object or a homogeneous extraction array")
    if fence:
        kind = "fenced_json"
    if allowed is not None and kind != "object" and kind not in allowed:
        raise RetailFlowError("response shape not allowed by workflow rules: " + kind)
    return entries, f"fenced_{shape}" if fence else shape


def _time(value):
    return datetime.fromisoformat(value)


def _rule_text(rules):
    lines = ["Teacher extraction rules (retail-rules-v1):"]
    lines.extend("- " + item for item in rules["request_detection"])
    lines.append("- Cite only these source evidence types: " + ", ".join(rules["evidence_types"]) + ".")
    if rules["line_selection"] == "source_order_line_for_duplicate_sku":
        lines.append("- If one SKU appears on multiple order lines, use the source record's order line "
                     "number (message.order_line_no) to choose the line. Never guess between duplicates.")
    else:
        lines.append("- Only extract a product when its SKU appears on exactly one order line. "
                     "Omit duplicated SKUs so the host can hold them.")
    lines.append("- Accepted reply shapes: " + ", ".join(rules["normalization"]) + ", or one items object.")
    lines.append("- Quantity: use the stated quantity; otherwise the full quantity of the matched order line.")
    return "\n".join(lines)


def extraction_prompt(inputs, spec=None):
    rules = (spec or {}).get("rules") or DEFAULT_RULES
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
        "Use only the listed order lines. "
        "Do not decide eligibility, do not add policy or amounts, and return JSON only.\n\n"
        + _rule_text(rules) + "\n\n"
        + json.dumps({"messages": [{"message_id": message["message_id"], "order_id": message["order_id"],
                                    "order_line_no": message.get("order_line_no"),
                                    "text": message["text"]} for message in messages],
                      "orders": visible}, ensure_ascii=False))


def _parse_extraction_partial(text, inputs, allowed=None):
    entries, shape = _normalize_extraction(text, allowed)
    orders = {order["order_id"]: order for order in json.loads(inputs["orders.json"])["orders"]}
    messages = {message["message_id"]: message for message in json.loads(inputs["messages.json"])["messages"]}
    items, skipped, seen = [], [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            skipped.append({"message_id": "", "sku": "", "error": "invalid extraction item"})
            continue
        message_id = entry.get("message_id") if isinstance(entry.get("message_id"), str) else ""
        sku = entry.get("sku") if isinstance(entry.get("sku"), str) else ""
        if (entry.keys() != ITEM_FIELDS or message_id not in messages
                or not sku or entry.get("action") not in ("refund", "exchange")
                or type(entry.get("quantity")) is not int or entry["quantity"] < 1):
            skipped.append({"message_id": message_id, "sku": sku, "error": "invalid extraction item"})
            continue
        message = messages[message_id]
        order = orders.get(message["order_id"])
        if order is None or not any(line["sku"] == sku for line in order["lines"]):
            skipped.append({"message_id": message_id, "sku": sku, "error": "unknown order line"})
            continue
        key = (message_id, sku)
        if key in seen:
            raise RetailFlowError(f"{message_id}: duplicate product")
        seen.add(key)
        items.append({"message_id": message_id, "order_id": order["order_id"],
                      "sku": sku, "action": entry["action"], "quantity": entry["quantity"]})
    covered = {item["message_id"] for item in items} | {item["message_id"] for item in skipped}
    missing = [message_id for message_id in messages if message_id not in covered]
    if missing:
        raise RetailFlowError(f"missing message items: {','.join(sorted(missing))}")
    return items, skipped, shape


def parse_extraction(text, inputs):
    items, skipped, shape = _parse_extraction_partial(text, inputs)
    if skipped:
        raise RetailFlowError(skipped[0]["error"])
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


def _order_line(order, message, sku, line_selection="source_order_line_for_duplicate_sku"):
    candidates = [line for line in order["lines"] if line["sku"] == sku] if order else []
    if len(candidates) <= 1:
        return candidates[0] if candidates else None, candidates
    if line_selection == "unique_sku_only":
        return None, candidates
    # Only the source record can supply a structured line reference.
    trusted_line = message.get("order_line_no")
    matching = [line for line in candidates if type(trusted_line) is int and line["line_no"] == trusted_line]
    return matching[0] if len(matching) == 1 else None, candidates


def decide(inputs, items, *, workflow_rules=None, skipped=()):
    orders = {order["order_id"]: order for order in json.loads(inputs["orders.json"])["orders"]}
    messages = {message["message_id"]: message for message in json.loads(inputs["messages.json"])["messages"]}
    cancellations = json.loads(inputs["cancellations.json"])["cancellations"]
    rules = json.loads(inputs["policy.json"])
    workflow_rules = workflow_rules or DEFAULT_RULES
    reviews, trace = {}, []
    for item in items:
        message = messages[item["message_id"]]
        order = orders.get(message["order_id"])
        key = f"{item['message_id']}#{item['sku']}"
        line, candidates = _order_line(order, message, item["sku"],
                                       workflow_rules.get("line_selection"))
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
    for item in skipped:
        message = messages.get(item.get("message_id"))
        if message is None:
            continue
        key = f"{item['message_id']}#{item.get('sku') or '*'}"
        if key in reviews:
            continue
        order = orders.get(message["order_id"])
        version, _policy = _version(rules, _time(order["order_time"])) if order else ("v1", {})
        order_id = order["order_id"] if order else message["order_id"]
        line_numbers = [line["line_no"] for line in order["lines"]] if order else []
        reviews[key] = {
            "order_id": order_id, "line_no": 0, "sku": item.get("sku") or "",
            "decision": "hold", "quantity": 0, "refund_pence": 0,
            "policy_version": version, "reason": "insufficient_evidence",
            "evidence": _evidence(item["message_id"], order_id, line_numbers, version),
        }
        trace.append({"invoice": key, "decider": "program", "decision": "hold",
                      "reason": "insufficient_evidence", "skipped": item.get("error", "")})
    return {"status": "completed", "writes": {OUTPUT: json.dumps({"reviews": reviews}, ensure_ascii=False)}}, trace


REVIEW_FIELDS = {"order_id", "line_no", "sku", "decision", "quantity", "refund_pence",
                 "policy_version", "reason", "evidence"}


def validate_review(value):
    """Check a teacher demonstration without trusting its business decisions."""
    if not isinstance(value, dict) or set(value) != {"reviews"}:
        raise RetailFlowError("demonstration must contain exactly one reviews object")
    reviews = value["reviews"]
    if not isinstance(reviews, dict) or not reviews:
        raise RetailFlowError("demonstration has no reviews")
    for key, item in reviews.items():
        if (not isinstance(key, str) or "#" not in key or not isinstance(item, dict)
                or set(item) != REVIEW_FIELDS
                or item["decision"] not in DECISIONS
                or type(item["line_no"]) is not int or item["line_no"] < 0
                or type(item["quantity"]) is not int or item["quantity"] < 0
                or type(item["refund_pence"]) is not int or item["refund_pence"] < 0
                or not isinstance(item["evidence"], list)
                or not all(isinstance(proof, str) and proof for proof in item["evidence"])):
            raise RetailFlowError("invalid demonstration review item: " + str(key)[:80])
    return value


def execute_retail_flow(spec, inputs, *, extractor, escalator=None):
    from .privacy import PrivacyDenied
    if not isinstance(inputs.get("policy.json"), str) or policy_digest(inputs["policy.json"]) != spec["policy_sha256"]:
        raise RetailFlowError("retail policy changed or is unavailable")
    workflow_rules = spec.get("rules") or DEFAULT_RULES
    prompt = extraction_prompt(inputs, spec)
    head = {
        "stage": "retail_extract", "rules_version": RULES_VERSION,
        "rules_sha256": rules_digest(workflow_rules),
        "rules_applied": sorted(workflow_rules),
        "line_selection": workflow_rules["line_selection"],
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
    }
    error, items, skipped, shape = None, None, [], None
    actor = "primary"
    try:
        items, skipped, shape = _parse_extraction_partial(
            extractor(prompt), inputs, workflow_rules["normalization"])
        if not items:
            raise RetailFlowError("no usable extraction items")
    except PrivacyDenied:
        raise
    except (RetailFlowError, ValueError, TypeError) as exc:
        error = str(exc)[:200]
        items = None
    if items is None and escalator is not None:
        actor = "escalated"
        try:
            items, skipped, shape = _parse_extraction_partial(
                escalator(prompt + f"\n\nPrevious extraction was invalid: {error}. Re-extract."),
                inputs, workflow_rules["normalization"])
            if not items:
                raise RetailFlowError("no usable extraction items")
        except PrivacyDenied:
            raise
        except (RetailFlowError, ValueError, TypeError) as exc:
            error = str(exc)[:200]
            items = None
    if items is None:
        return {"status": "needs_review", "reason": "conflicting_required"}, [
            {**head, "actor": actor, "status": "failed", "error": error}]
    result, trace = decide(inputs, items, workflow_rules=workflow_rules, skipped=skipped)
    return result, [{**head, "actor": actor, "status": "completed", "items": len(items),
                     "skipped": len(skipped), "response_shape": shape,
                     "fallback_reason": error}, *trace]
