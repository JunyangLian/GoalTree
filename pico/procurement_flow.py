"""Reconcile single-line supplier invoices into sandbox posting drafts."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
import re


FAMILY = "procurement_reconciliation"
FAMILIES = frozenset({FAMILY, "procurement_guardrails"})
OUTPUTS = ("reconciliation.json", "posting_drafts.json")
ORDER_FIELDS = {"id", "supplier", "sku", "currency", "description", "unit_price_cents", "received", "booked"}
INVOICE_FIELDS = {"id", "invoice_no", "supplier", "currency", "quantity", "total_cents", "po", "sku", "note"}
CONNECTORS = frozenset("at by for from in of on the to with and".split())


class ProcurementError(ValueError):
    pass


def policy_digest(policy):
    return hashlib.sha256(policy.encode("utf-8")).hexdigest()


def compile_procurement_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "policy_sha256", "evidence_rule"}
            or spec["kind"] != FAMILY or type(spec["version"]) is not int or spec["version"] != 1
            or not isinstance(spec["policy_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", spec["policy_sha256"])
            or not isinstance(spec["evidence_rule"], str) or not 1 <= len(spec["evidence_rule"].strip()) <= 400):
        raise ProcurementError("invalid procurement workflow")
    return deepcopy(spec)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProcurementError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def identifier(value):
    return isinstance(value, str) and bool(value.strip())


def cents(value):
    return type(value) is int and value >= 0


def read_batch(spec, inputs):
    policy = inputs.get("policy.txt")
    if not isinstance(policy, str) or policy_digest(policy) != spec["policy_sha256"]:
        raise ProcurementError("procurement policy changed or is unavailable")
    try:
        orders, invoices = (json.loads(inputs[name], object_pairs_hook=unique_keys)
                            for name in ("orders.json", "invoices.json"))
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise ProcurementError("invalid procurement inputs") from error
    if not isinstance(orders, list) or not isinstance(invoices, list):
        raise ProcurementError("procurement inputs must be lists")
    by_id = {}
    for order in orders:
        if (not isinstance(order, dict) or order.keys() != ORDER_FIELDS
                or not all(identifier(order[key]) for key in ("id", "supplier", "sku", "currency", "description"))
                or not re.fullmatch(r"[A-Z]{3}", order["currency"])
                or not all(cents(order[key]) for key in ("unit_price_cents", "received", "booked"))
                or order["booked"] > order["received"] or order["id"] in by_id):
            raise ProcurementError("invalid or duplicate purchase order")
        by_id[order["id"]] = order
    invoice_ids = set()
    for invoice in invoices:
        if (not isinstance(invoice, dict) or invoice.keys() != INVOICE_FIELDS
                or not all(identifier(invoice[key]) for key in ("id", "invoice_no", "supplier", "currency"))
                or not re.fullmatch(r"[A-Z]{3}", invoice["currency"])
                or not all(invoice[key] is None or identifier(invoice[key]) for key in ("po", "sku"))
                or not isinstance(invoice["note"], str)
                or not cents(invoice["quantity"]) or invoice["quantity"] == 0
                or not cents(invoice["total_cents"]) or invoice["id"] in invoice_ids):
            raise ProcurementError("invalid or duplicate invoice row ID")
        invoice_ids.add(invoice["id"])
    return by_id, invoices


def invoice_key(invoice):
    return invoice["supplier"], invoice["invoice_no"]


def describing_words(text):
    return set(re.findall(r"[^\W_]+", text.casefold())) - CONNECTORS


def described_orders(text, candidates):
    words = describing_words(text)
    if not words:
        return set()
    return {key for key, row in candidates.items()
            if words <= describing_words(f'{row["sku"]} {row["description"]}')}


def match_proposal(reply, note, candidates):
    if not isinstance(reply, dict) or reply.keys() != {"po", "evidence"}:
        return None
    po, evidence = reply["po"], reply["evidence"]
    if po is None and evidence == "":
        return None
    if not (isinstance(po, str) and po in candidates and identifier(evidence) and evidence in note):
        return None
    supported = described_orders(evidence, candidates)
    if supported and supported != {po}:
        return None
    return po


def select_order(invoice, orders, worker, teacher):
    pool = {key: row for key, row in orders.items()
            if (row["supplier"], row["currency"]) == (invoice["supplier"], invoice["currency"])}
    po, sku = invoice["po"], invoice["sku"]
    if po is not None:
        order = pool.get(po)
        if not order or (sku is not None and sku != order["sku"]):
            return None, "reference_conflict", "program", ()
        return order, None, "program", ()
    if sku is not None:
        matching = [key for key, row in pool.items() if row["sku"] == sku]
        if len(matching) != 1:
            return None, "ambiguous_reference" if matching else "no_candidate", "program", matching
        return pool[matching[0]], None, "program", ()
    if not pool:
        return None, "no_candidate", "program", ()
    note = invoice["note"]
    described = described_orders(note, pool)
    if len(described) > 1 or not note.strip():
        return None, "unresolved_description", "program", sorted(pool)
    # Expose only the original wording and eligible purchase lines, in a stable order.
    candidates = {key: {field: pool[key][field] for field in ("sku", "description")} for key in sorted(pool)}
    actor = "program"
    if worker is not None:
        actor = "worker"
        po = match_proposal(worker(invoice, candidates), note, pool)
    if po is None and teacher is not None:
        actor = "teacher"
        po = match_proposal(teacher(invoice, candidates), note, pool)
    if po:
        return pool[po], None, actor, ()
    return None, "unresolved_description", actor, sorted(pool)


def execute_procurement_flow(spec, inputs, *, worker=None, teacher=None):
    orders, invoices = read_batch(spec, inputs)
    repeats = Counter(invoice_key(invoice) for invoice in invoices)
    remaining = {key: row["received"] - row["booked"] for key, row in orders.items()}
    pending = {key: {} for key in orders}
    decisions, drafts, trace = {}, {}, []
    for invoice in invoices:
        key = invoice["id"]
        quantity = invoice["quantity"]
        amount = invoice["total_cents"]
        blocked_by = []
        if repeats[invoice_key(invoice)] > 1:
            order, reason, actor, possible = None, "duplicate_invoice", "program", ()
        else:
            order, reason, actor, possible = select_order(invoice, orders, worker, teacher)
        for candidate in possible:
            if quantity <= remaining[candidate] and amount == quantity * orders[candidate]["unit_price_cents"]:
                pending[candidate][key] = quantity
        if order:
            po = order["id"]
            if amount != quantity * order["unit_price_cents"]:
                reason = "amount_mismatch"
            elif quantity > remaining[po]:
                reason = "insufficient_receipts"
            elif quantity + sum(pending[po].values()) > remaining[po]:
                reason = "depends_on_unresolved_invoice"
                blocked_by = list(pending[po])
                pending[po][key] = quantity
            else:
                remaining[po] -= quantity
                drafts[key] = {field: invoice[field] for field in ("supplier", "currency", "quantity", "total_cents")}
                drafts[key]["po"] = po
        decision = {"status": "held", "reason": reason, "po": None} if reason else {
            "status": "matched", "reason": "matched", "po": order["id"],
        }
        decisions[key] = decision
        trace.append({"invoice": key, "decider": actor, **decision,
                      **({"blocked_by": blocked_by} if blocked_by else {})})
    return {"status": "completed", "writes": {
        OUTPUTS[0]: json.dumps({"lines": decisions}, ensure_ascii=False),
        OUTPUTS[1]: json.dumps({"drafts": drafts}, ensure_ascii=False),
    }}, trace
