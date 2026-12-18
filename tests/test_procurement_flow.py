import json
from threading import Event

import pytest

from kernel.procurement_flow import FAMILY, ProcurementError, compile_procurement_flow, execute_procurement_flow, policy_digest
from kernel.repeatable import RepeatableRunner


POLICY = "Checked procurement policy"


def order(identifier, supplier="Aster", sku="valve"):
    return {"id": identifier, "supplier": supplier, "sku": sku, "currency": "USD",
            "description": sku, "unit_price_cents": 100, "received": 3, "booked": 1}


def invoice(identifier, po=None, number=None, quantity=1, amount=100):
    return {"id": identifier, "invoice_no": number or identifier, "supplier": "Aster", "currency": "USD",
            "quantity": quantity, "total_cents": amount, "po": po, "sku": None,
            "note": "Only for the steam valve."}


def run(orders, invoices, **options):
    spec = compile_procurement_flow({"kind": FAMILY, "version": 1,
                                     "policy_sha256": policy_digest(POLICY), "evidence_rule": "Use unique notes"})
    inputs = {"orders.json": json.dumps(orders), "invoices.json": json.dumps(invoices), "policy.txt": POLICY}
    reply, trace = execute_procurement_flow(spec, inputs, **options)
    return json.loads(reply["writes"]["reconciliation.json"])["lines"], json.loads(
        reply["writes"]["posting_drafts.json"])["drafts"], trace


def test_duplicates_and_amount_or_receipt_failures_do_not_consume_units():
    lines, drafts, _ = run([order("P1")], [
        invoice("a", "P1", number="repeat"), invoice("b", "P1", amount=99),
        invoice("c", "P1", number="repeat"), invoice("d", "P1", quantity=2, amount=200), invoice("e", "P1"),
    ])
    assert [line["reason"] for line in lines.values()] == [
        "duplicate_invoice", "amount_mismatch", "duplicate_invoice", "matched", "insufficient_receipts",
    ]
    assert set(drafts) == {"d"}


def test_negative_or_out_of_scope_model_response_can_trigger_one_fallback():
    assessed = []

    def worker(row, candidates):
        assessed.append(("worker", row["id"]))
        assert set(candidates) == {"P1"}
        return {"po": "P2", "evidence": "steam valve"}

    def teacher(row, candidates):
        assessed.append(("teacher", row["id"]))
        return {"po": "P1", "evidence": "steam valve"}

    lines, drafts, trace = run([order("P1"), order("P2", supplier="Birch")], [
        invoice("conflict", "P2"), invoice("semantic"),
    ], worker=worker, teacher=teacher)
    assert assessed == [("worker", "semantic"), ("teacher", "semantic")]
    assert lines["conflict"]["reason"] == "reference_conflict"
    assert drafts["semantic"]["po"] == "P1" and trace[1]["decider"] == "teacher"


def test_duplicate_order_rejects_the_batch_before_assessment():
    def unexpected(*_):
        raise AssertionError("model must not assess an invalid batch")

    with pytest.raises(ProcurementError, match="duplicate purchase order"):
        run([order("P1"), order("P1")], [invoice("one")], worker=unexpected, teacher=unexpected)


def test_shared_description_cannot_be_overridden_by_a_guess():
    orders = [order("P1", sku="motor-a"), order("P2", sku="motor-b")]
    orders[0]["description"] = "Pump A motor at the north site"
    orders[1]["description"] = "Pump B motor at the north site"
    shared = {**invoice("one"), "note": "Pump motor at the north site"}
    clear = {**invoice("two"), "note": "Pump B motor at the north site"}
    attempts = []

    def choose(row, candidates):
        attempts.append(row["id"])
        return {"po": "P2", "evidence": row["note"]}

    lines, drafts, _ = run(orders, [shared, clear], worker=choose, teacher=choose)
    assert attempts == ["two"]
    assert lines["one"]["reason"] == "unresolved_description"
    assert drafts["two"]["po"] == "P2"


def test_wrong_or_shared_quote_in_a_clear_note_can_be_reconsidered():
    orders = [order("P1", sku="motor-a"), order("P2", sku="motor-b")]
    orders[0]["description"], orders[1]["description"] = "North site pump A motor", "North site pump B motor"
    entry = {**invoice("one"), "note": "North site pump motor, specifically pump B"}
    for quote in ("North site pump motor", "pump B"):
        _, drafts, trace = run(
            orders, [entry], worker=lambda *_: {"po": "P1", "evidence": quote},
            teacher=lambda *_: {"po": "P2", "evidence": "pump B"},
        )
        assert drafts["one"]["po"] == "P2" and trace[0]["decider"] == "teacher"


def test_pending_invoice_protects_a_shared_balance_and_keeps_independent_drafts():
    unrelated_order = {**order("P2", sku="fan"), "unit_price_cents": 150}
    entries = [invoice("pending", quantity=2, amount=200), invoice("linked", "P1"),
               invoice("independent", "P2", amount=150)]
    lines, drafts, trace = run([order("P1"), unrelated_order], entries)
    assert lines["pending"]["reason"] == "unresolved_description"
    assert lines["linked"]["reason"] == "depends_on_unresolved_invoice"
    assert trace[1]["blocked_by"] == ["pending"]
    assert set(drafts) == {"independent"}

    lines, drafts, _ = run([{**order("P1"), "received": 4}, unrelated_order], entries)
    assert lines["linked"]["reason"] == "matched"
    assert set(drafts) == {"linked", "independent"}


def test_batch_budget_returns_independent_drafts_and_ignores_late_results():
    release = Event()

    class DelayedClient:
        model = "fixture"
        timeout = 60

        def complete(self, prompt, limit):
            release.wait(1)
            return '{"po":"P1","evidence":"Only for the steam valve."}'

    client = DelayedClient()
    runner = RepeatableRunner(client, client)
    spec = compile_procurement_flow({"kind": FAMILY, "version": 1, "policy_sha256": policy_digest(POLICY),
                                     "evidence_rule": "Use distinctive evidence"})
    orders = [order("P1"), {**order("P2"), "unit_price_cents": 300}]
    invoices = [invoice("pending", quantity=2, amount=200), invoice("dependent", "P1"),
                invoice("independent", "P2", amount=300)]
    inputs = {"orders.json": json.dumps(orders), "invoices.json": json.dumps(invoices), "policy.txt": POLICY}
    try:
        reply = runner.execute_procurement_contract(
            {"executable": spec}, inputs, model_seconds=0.06, judgment_seconds=0.5)
        assert reply["status"] == "completed"
        assert set(json.loads(reply["writes"]["posting_drafts.json"])["drafts"]) == {"independent"}
        decisions = json.loads(reply["writes"]["reconciliation.json"])["lines"]
        assert decisions["dependent"]["reason"] == "depends_on_unresolved_invoice"
        assert [(stage["stage"], stage["status"]) for stage in runner.stages] == [
            ("procurement_match", "failed"), ("procurement_escalate", "skipped"), ("execute", "completed"),
        ]
        assert client.timeout == 60
    finally:
        release.set()
