"""Allocate whole-pack replenishment drafts under verified budget and capacity rules."""
from copy import deepcopy
import hashlib
import json
import re


FAMILY = "inventory_replenishment"
OUTPUTS = ("purchase_plan.json", "replenishment_audit.json")
FILE_KEYS = frozenset({"policy", "stock"})
NUMBER_KEYS = frozenset({"target", "on_hand", "inbound", "pack_units", "pack_cost_cents", "priority"})


class InventoryFlowError(ValueError):
    pass


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_inventory_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "policy_sha256", "files"}
            or spec["kind"] != FAMILY or type(spec["version"]) is not int or spec["version"] != 1
            or not isinstance(spec["policy_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", spec["policy_sha256"])):
        raise InventoryFlowError("invalid inventory workflow")
    files = spec["files"]
    if (not isinstance(files, dict) or files.keys() != FILE_KEYS
            or not all(isinstance(path, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.(?:json|txt)", path)
                       and path not in OUTPUTS for path in files.values())
            or len(set(files.values())) != len(files)):
        raise InventoryFlowError("invalid inventory input bindings")
    return deepcopy(spec)


def unique_keys(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise InventoryFlowError(f"duplicate inventory key: {name}")
        result[name] = value
    return result


def is_quantity(value):
    return type(value) is int and value >= 0


def read_stock(spec, inputs):
    files = spec["files"]
    policy = inputs.get(files["policy"])
    if not isinstance(policy, str) or policy_digest(policy) != spec["policy_sha256"]:
        raise InventoryFlowError("inventory policy changed or is unavailable")
    try:
        data = json.loads(inputs[files["stock"]], object_pairs_hook=unique_keys)
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise InventoryFlowError("invalid stock input") from error
    if (not isinstance(data, dict) or data.keys() != {"items", "budget_cents", "supplier_pack_caps"}
            or not isinstance(data["items"], dict) or not is_quantity(data["budget_cents"])
            or not isinstance(data["supplier_pack_caps"], dict)):
        raise InventoryFlowError("invalid inventory batch schema")
    limits = data["supplier_pack_caps"]
    if any(not supplier.strip() or not is_quantity(packs) for supplier, packs in limits.items()):
        raise InventoryFlowError("invalid supplier pack capacity")
    for sku, item in data["items"].items():
        if (not sku.strip() or not isinstance(item, dict) or item.keys() != NUMBER_KEYS | {"supplier", "blocked"}
                or not all(is_quantity(item[key]) for key in NUMBER_KEYS)
                or not item["pack_units"] or not item["pack_cost_cents"]
                or not isinstance(item["supplier"], str) or item["supplier"] not in limits
                or type(item["blocked"]) is not bool):
            raise InventoryFlowError(f"invalid stock master data for {sku}")
    return data["items"], data["budget_cents"], dict(limits)


def execute_inventory_flow(spec, inputs, output_paths):
    if not set(OUTPUTS) <= set(output_paths):
        raise InventoryFlowError("inventory outputs exceed the file contract")
    items, budget, limits = read_stock(spec, inputs)
    orders, audit, trace = {}, {}, []
    for sku, item in sorted(items.items(), key=lambda pair: (pair[1]["priority"], pair[0])):
        supplier = item["supplier"]
        needed = max(0, item["target"] - item["on_hand"] - item["inbound"])
        units, price = item["pack_units"], item["pack_cost_cents"]
        packs = 0
        if item["blocked"]:
            reason = "blocked"
        elif not needed:
            reason = "no_need"
        else:
            requested = (needed + units - 1) // units
            affordable = budget // price
            packs = min(requested, limits[supplier], affordable)
            if packs == requested:
                reason = "ordered"
            elif limits[supplier] <= affordable:
                reason = "supplier_limit"
            else:
                reason = "budget_limit"
        if packs:
            spent = price * packs
            limits[supplier] -= packs
            budget -= spent
            orders[sku] = {"supplier": supplier, "packs": packs, "units": units * packs, "total_cents": spent}
        audit[sku] = {"needed_units": needed, "planned_packs": packs, "reason": reason}
        trace.append({"sku": sku, **audit[sku], "remaining_budget_cents": budget,
                      "remaining_supplier_packs": limits[supplier]})
    return {"status": "completed", "writes": {
        OUTPUTS[0]: json.dumps({"orders": orders, "remaining_budget_cents": budget}, ensure_ascii=False),
        OUTPUTS[1]: json.dumps({"items": audit}, ensure_ascii=False),
    }}, trace
