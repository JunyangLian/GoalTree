
"""Execute a frozen shift assignment contract with an exact, bounded solver."""
from copy import deepcopy
import hashlib
import json
import re


class ScheduleFlowError(ValueError):
    pass


class SearchLimit(ScheduleFlowError):
    pass


FIELD_GROUPS = {
    "roster": ("shifts", "staff", "previous", "policy"),
    "shift": ("skill", "start", "end"),
    "worker": ("skills", "available", "max_shifts", "avoid"),
    "policy": ("closed", "avoid_cost", "change_cost"),
    "output": ("assignments", "penalty"),
}


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_schedule_flow(spec):
    if (not isinstance(spec, dict) or spec.keys() != {"kind", "version", "policy_sha256", "fields"}
            or spec["kind"] != "shift_schedule" or type(spec["version"]) is not int
            or spec["version"] != 1):
        raise ScheduleFlowError("invalid schedule workflow schema")
    digest = spec["policy_sha256"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ScheduleFlowError("schedule workflow requires a policy digest")
    fields = spec["fields"]
    if not isinstance(fields, dict) or fields.keys() != FIELD_GROUPS.keys():
        raise ScheduleFlowError("schedule workflow must bind all field groups")
    for group, required in FIELD_GROUPS.items():
        bindings = fields[group]
        if (not isinstance(bindings, dict) or set(bindings) != set(required)
                or any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 80
                       for value in bindings.values())
                or len(set(bindings.values())) != len(required)):
            raise ScheduleFlowError(f"invalid or repeated {group} field bindings")
    return deepcopy(spec)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ScheduleFlowError(f"duplicate roster key: {key}")
        result[key] = value
    return result


def _read_inputs(spec, inputs):
    policy = inputs.get("policy.txt")
    if not isinstance(policy, str) or policy_digest(policy) != spec["policy_sha256"]:
        raise ScheduleFlowError("schedule policy missing or changed; validate and freeze again")
    fields = spec["fields"]

    def mapped(value, group):
        if not isinstance(value, dict) or not set(fields[group].values()) <= value.keys():
            raise ScheduleFlowError(f"missing fields in {group}")
        return {name: value[key] for name, key in fields[group].items()}

    try:
        roster = mapped(json.loads(inputs["roster.json"], object_pairs_hook=_unique_keys), "roster")
    except (KeyError, TypeError, ValueError) as error:
        raise ScheduleFlowError(f"invalid roster input: {error}") from error
    source_shifts, source_staff, previous = (roster[key] for key in ("shifts", "staff", "previous"))
    if not all(isinstance(value, dict) for value in (source_shifts, source_staff, previous)):
        raise ScheduleFlowError("shifts, staff and previous assignments must be maps")
    shifts = {key: mapped(shift, "shift") for key, shift in source_shifts.items()}
    staff = {key: mapped(worker, "worker") for key, worker in source_staff.items()}
    policy = mapped(roster["policy"], "policy")

    def strings(value):
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    def nonnegative(value):
        return type(value) is int and value >= 0

    if any(not isinstance(row["skill"], str) or type(row["start"]) is not int
           or type(row["end"]) is not int or row["start"] >= row["end"]
           for row in shifts.values()):
        raise ScheduleFlowError("shift requires a skill and an increasing integer interval")
    if any(not all(strings(row[key]) for key in ("skills", "available", "avoid"))
           or not nonnegative(row["max_shifts"]) for row in staff.values()):
        raise ScheduleFlowError("invalid worker availability, skills or capacity")
    if not all(isinstance(value, str) for value in previous.values()):
        raise ScheduleFlowError("previous assignments must map shifts to worker IDs")
    if not strings(policy["closed"]) or not all(nonnegative(policy[key])
                                                for key in ("avoid_cost", "change_cost")):
        raise ScheduleFlowError("invalid closure list or penalty")
    return shifts, staff, previous, policy



def solve_schedule(spec, inputs, *, node_limit=100_000):
    """Prove global optimality or report infeasibility after exhausting the search."""
    shifts, staff, previous, policy = _read_inputs(spec, inputs)
    if shifts.keys() & set(policy["closed"]):
        return {"status": "needs_review", "reason": "conflicting_required"}, [
            {"step": "search", "outcome": "required_shift_closed", "nodes": 0}]
    if len(shifts) > 256:
        raise SearchLimit("too many shifts for bounded exact scheduling")

    choices = {}
    for shift, details in shifts.items():
        choices[shift] = sorted(
            (policy["avoid_cost"] * (shift in row["avoid"])
             + policy["change_cost"] * (shift in previous and previous[shift] != worker), worker)
            for worker, row in staff.items()
            if details["skill"] in row["skills"] and shift in row["available"]
            and row["max_shifts"] > 0
        )
    if any(not candidates for candidates in choices.values()):
        return {"status": "needs_review", "reason": "conflicting_required"}, [
            {"step": "search", "outcome": "no_eligible_worker", "nodes": 0}]
    order = sorted(shifts, key=lambda shift: (len(choices[shift]), shift))
    overlaps = {shift: {other for other, row in shifts.items()
                        if row["start"] < shifts[shift]["end"] and shifts[shift]["start"] < row["end"]}
                for shift in order}
    minimum_remaining = [0] * (len(order) + 1)
    for index in reversed(range(len(order))):
        minimum_remaining[index] = minimum_remaining[index + 1] + choices[order[index]][0][0]

    assigned = {worker: set() for worker in staff}
    partial = {}
    best, best_cost, visited = None, None, 0

    def search(index, cost):
        nonlocal best, best_cost, visited
        if best_cost is not None and cost + minimum_remaining[index] >= best_cost:
            return
        visited += 1
        if visited > node_limit:
            raise SearchLimit("search budget exhausted before proving optimality")
        if index == len(order):
            best, best_cost = dict(partial), cost
            return
        shift = order[index]
        for penalty, worker in choices[shift]:
            taken = assigned[worker]
            if len(taken) >= staff[worker]["max_shifts"] or taken & overlaps[shift]:
                continue
            taken.add(shift)
            partial[shift] = worker
            search(index + 1, cost + penalty)
            taken.remove(shift)
            del partial[shift]

    search(0, 0)
    if best is None:
        return {"status": "needs_review", "reason": "conflicting_required"}, [
            {"step": "search", "outcome": "no_feasible_assignment", "nodes": visited}]
    keys = spec["fields"]["output"]
    output = {keys["assignments"]: best, keys["penalty"]: best_cost}
    return {"status": "completed", "writes": {"schedule.json": json.dumps(output, sort_keys=True)}}, [
        {"step": "search", "outcome": "optimal", "nodes": visited, "penalty": best_cost}]
