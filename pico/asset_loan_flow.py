
"""Execute a frozen equipment-loan workflow and project a consistent output bundle."""
from copy import deepcopy
import hashlib
import json
from pathlib import PurePosixPath
import re


class LoanFlowError(ValueError):
    pass


FILE_KEYS = {"assets", "requests", "state", "policy", "handbook", "report", "outbox"}
BOOKING_FIELDS = ("requester", "kind", "site", "start", "end")


def handbook_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_loan_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "handbook_sha256", "files"}
            or spec["kind"] != "asset_loans" or type(spec["version"]) is not int
            or spec["version"] != 1):
        raise LoanFlowError("invalid equipment-loan workflow schema")
    digest = spec["handbook_sha256"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise LoanFlowError("equipment-loan workflow requires a handbook digest")
    files = spec["files"]
    if not isinstance(files, dict) or files.keys() != FILE_KEYS:
        raise LoanFlowError("equipment-loan workflow requires all file bindings")
    for key, name in files.items():
        suffix = ".txt" if key == "handbook" else ".json"
        if (not isinstance(name, str) or len(name) > 220 or not name.endswith(suffix)
                or any(not re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
                       or part.endswith(".") for part in name.split("/"))
                or PurePosixPath(name).is_absolute()):
            raise LoanFlowError(f"invalid {key} file binding")
    if len({name.casefold() for name in files.values()}) != len(files):
        raise LoanFlowError("equipment-loan workflow paths must be distinct")
    return deepcopy(spec)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LoanFlowError(f"repeated input key: {key}")
        result[key] = value
    return result


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _record_has(row, text_fields, interval=False):
    return (isinstance(row, dict) and all(isinstance(row.get(key), str) for key in text_fields)
            and (not interval or all(type(row.get(key)) is int for key in ("start", "end"))))


def _read_batch(spec, inputs):
    files = spec["files"]
    handbook = inputs.get(files["handbook"])
    if not isinstance(handbook, str) or handbook_digest(handbook) != spec["handbook_sha256"]:
        raise LoanFlowError("loan handbook missing or changed; validate and freeze again")
    try:
        assets, requests, state, policy = [
            json.loads(inputs[files[key]], object_pairs_hook=_unique_keys)
            for key in ("assets", "requests", "state", "policy")
        ]
    except (ValueError, KeyError, TypeError) as exc:
        raise LoanFlowError(f"invalid equipment-loan input: {exc}") from exc
    if not all(isinstance(value, dict) for value in (assets, state, policy)) or not isinstance(requests, list):
        raise LoanFlowError("assets, state and policy must be maps and requests must be a list")
    if any(not _record_has(row, ("kind", "site")) or type(row.get("enabled")) is not bool
           for row in assets.values()):
        raise LoanFlowError("invalid asset record")
    if any(not _record_has(row, ("requester", "kind", "site", "asset"), interval=True)
           or row["start"] >= row["end"] for row in state.values()):
        raise LoanFlowError("invalid existing reservation")
    if not all(_strings(policy.get(key)) for key in ("allowed_roles", "priority_order", "closed_assets")):
        raise LoanFlowError("invalid equipment-loan policy data")
    order = {value: rank for rank, value in enumerate(policy["priority_order"])}
    if len(order) != len(policy["priority_order"]) or not order:
        raise LoanFlowError("equipment-loan priorities must be nonempty and unique")
    seen = set()
    for request in requests:
        if not _record_has(request, ("id", "requester", "kind", "site", "role", "priority"), interval=True):
            raise LoanFlowError("invalid equipment-loan request")
        if not request["id"] or request["id"] in seen or request["priority"] not in order:
            raise LoanFlowError("duplicate request ID, empty request ID or unknown priority")
        seen.add(request["id"])
    return assets, requests, state, policy, order



def _decide(request, state, eligible, occupied, allowed_roles):
    start, end = request["start"], request["end"]
    if start >= end:
        return "held", "invalid_window", None
    existing = state.get(request["id"])
    if existing is not None:
        if all(existing[key] == request[key] for key in BOOKING_FIELDS):
            return "skipped", "already_reserved", existing["asset"]
        return "held", "request_conflict", None
    if request["role"] not in allowed_roles:
        return "held", "approval_required", None
    candidates = eligible.get((request["site"], request["kind"]), ())
    if not candidates:
        return "held", "asset_unavailable", None
    for asset in candidates:
        if all(end <= booked_start or start >= booked_end
               for booked_start, booked_end in occupied.get(asset, ())):
            return "booked", "reserved", asset
    return "held", "time_conflict", None


def execute_loan_flow(spec, inputs):
    """Produce candidate state, audit, and confirmations from the same decisions."""
    assets, requests, state, policy, order = _read_batch(spec, inputs)
    allowed_roles = set(policy["allowed_roles"])
    closed = set(policy["closed_assets"])
    eligible = {}
    for asset, item in sorted(assets.items()):
        if item["enabled"] and asset not in closed:
            eligible.setdefault((item["site"], item["kind"]), []).append(asset)
    occupied = {}
    for row in state.values():
        occupied.setdefault(row["asset"], []).append((row["start"], row["end"]))

    decisions = {}
    for request in sorted(requests, key=lambda row: (order[row["priority"]], row["id"])):
        key = request["id"]
        decision, reason, asset = _decide(request, state, eligible, occupied, allowed_roles)
        if decision == "booked":
            state[key] = {field: request[field] for field in BOOKING_FIELDS} | {"asset": asset}
            occupied.setdefault(asset, []).append((request["start"], request["end"]))
        decisions[key] = {"decision": decision, "reason": reason, "asset": asset}

    booked = ((key, state[key]) for key, row in decisions.items() if row["decision"] == "booked")
    confirmations = {
        key: {"recipient": row["requester"], "asset": row["asset"],
              "start": row["start"], "end": row["end"]}
        for key, row in booked
    }
    files = spec["files"]
    writes = {files["state"]: state, files["report"]: {"events": decisions},
              files["outbox"]: {"confirmations": confirmations}}
    trace = [{"request": key, **row, "confirmation_prepared": key in confirmations}
             for key, row in decisions.items()]
    return {"status": "completed", "writes": {
        name: json.dumps(value, ensure_ascii=False, sort_keys=True)
        for name, value in writes.items()
    }}, trace
