import json

import pytest

from kernel.inventory_flow import FAMILY, OUTPUTS, InventoryFlowError, compile_inventory_flow, execute_inventory_flow, policy_digest


POLICY = "Verified replenishment rules"


def item(priority=1, cost=100, supplier="A", **changes):
    return {"target": 4, "on_hand": 0, "inbound": 0, "pack_units": 2,
            "pack_cost_cents": cost, "supplier": supplier, "priority": priority, "blocked": False, **changes}


def run(items, budget, caps, *, policy=POLICY, output_paths=OUTPUTS):
    spec = compile_inventory_flow({"kind": FAMILY, "version": 1, "policy_sha256": policy_digest(POLICY),
                                   "files": {"policy": "policy.txt", "stock": "stock.json"}})
    inputs = {"policy.txt": policy, "stock.json": json.dumps({
        "items": items, "budget_cents": budget, "supplier_pack_caps": caps,
    })}
    result, trace = execute_inventory_flow(spec, inputs, output_paths)
    return {path: json.loads(value) for path, value in result["writes"].items()}, trace


def test_priority_and_lexical_tie_break_conserve_budget_and_capacity():
    outputs, trace = run({"Z": item(), "A": item(), "P": item(priority=0)}, 500, {"A": 3})
    assert [entry["sku"] for entry in trace] == ["P", "A", "Z"]
    plan = outputs["purchase_plan.json"]
    assert {sku: row["packs"] for sku, row in plan["orders"].items()} == {"P": 2, "A": 1}
    assert plan["remaining_budget_cents"] == 200
    audit = outputs["replenishment_audit.json"]["items"]
    assert audit["Z"]["reason"] == audit["A"]["reason"] == "supplier_limit"


def test_unaffordable_early_item_does_not_block_later_item():
    outputs, _ = run({"expensive": item(cost=600), "cheap": item(priority=2, cost=60, target=1),
                      "blocked": item(blocked=True)}, 100, {"A": 4})
    assert outputs["purchase_plan.json"]["orders"] == {
        "cheap": {"supplier": "A", "packs": 1, "units": 2, "total_cents": 60},
    }
    assert outputs["replenishment_audit.json"]["items"]["expensive"]["reason"] == "budget_limit"


def test_invalid_master_data_policy_drift_and_write_scope_require_review():
    with pytest.raises(InventoryFlowError, match="invalid stock master data"):
        run({"valid": item(), "invalid": item(pack_units=0)}, 500, {"A": 4})
    with pytest.raises(InventoryFlowError, match="policy changed"):
        run({"valid": item()}, 500, {"A": 4}, policy="A new policy")
    with pytest.raises(InventoryFlowError, match="file contract"):
        run({"valid": item()}, 500, {"A": 4}, output_paths=["purchase_plan.json"])
