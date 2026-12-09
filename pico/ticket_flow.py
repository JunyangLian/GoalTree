
"""Guarded execution of an ordered ticket event batch."""
from copy import deepcopy
import hashlib
import json
import re


class TicketFlowError(ValueError):
    pass


TICKET_EXPORT_FAMILIES = frozenset({"ticket_updates_transfer", "ticket_updates_policy_migration"})


def policy_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compile_ticket_flow(spec):
    keys = {"kind", "version", "policy_sha256", "transitions"}
    if (not isinstance(spec, dict) or spec.keys() != keys
            or spec["kind"] != "ticket_events" or type(spec["version"]) is not int
            or spec["version"] != 1):
        raise TicketFlowError("invalid ticket workflow schema")
    digest = spec["policy_sha256"]
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise TicketFlowError("ticket workflow requires a policy digest")
    transitions = spec["transitions"]
    if not isinstance(transitions, dict) or not 1 <= len(transitions) <= 12:
        raise TicketFlowError("ticket workflow requires 1–12 transitions")
    for action, rule in transitions.items():
        if (not isinstance(action, str) or not re.fullmatch("[a-z][a-z_]{0,39}", action)
                or action in {"hold", "assess"} or not isinstance(rule, dict)
                or rule.keys() != {"from", "to", "criterion"}):
            raise TicketFlowError("invalid ticket transition")
        if (any(not isinstance(rule[field], str)
                or not re.fullmatch("[a-z][a-z_]{0,39}", rule[field])
                for field in ("from", "to")) or rule["from"] == rule["to"]):
            raise TicketFlowError("ticket transition requires distinct valid states")
        criterion = rule["criterion"]
        if not isinstance(criterion, str) or not 1 <= len(criterion.strip()) <= 400:
            raise TicketFlowError("ticket transition requires a bounded evidence criterion")
    return deepcopy(spec)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TicketFlowError("duplicate input key: " + key)
        result[key] = value
    return result


def require_approved_policy(inputs):
    try:
        review = json.loads(inputs["policy_review.json"], object_pairs_hook=unique_keys)
    except (KeyError, TypeError, ValueError) as error:
        raise TicketFlowError("ticket policy approval is missing or invalid") from error
    if (not isinstance(review, dict) or not isinstance(review.get("current"), str)
            or not review["current"].strip() or review["current"] != review.get("approved")):
        raise TicketFlowError("current ticket policy revision is not approved")


def read_batch(spec, inputs, *, export_formats=False):
    if "policy.txt" not in inputs:
        raise TicketFlowError("ticket policy is missing")
    if policy_digest(inputs["policy.txt"]) != spec["policy_sha256"]:
        raise TicketFlowError("ticket policy changed; validate and freeze a new workflow")
    if export_formats:
        require_approved_policy(inputs)
    try:
        state, events, roles = [json.loads(inputs[name], object_pairs_hook=unique_keys)
                                for name in ("state.json", "events.json", "roles.json")]
    except (KeyError, ValueError, TypeError) as error:
        raise TicketFlowError("invalid ticket inputs: " + str(error)) from error
    if export_formats and isinstance(events, dict):
        if "events" not in events or events.keys() - {"source", "events"}:
            raise TicketFlowError("invalid ticket event export envelope")
        events = events["events"]
    if not isinstance(state, dict) or not isinstance(events, list) or not isinstance(roles, dict):
        raise TicketFlowError("ticket inputs must contain a state map, an event list and a role map")
    if (roles.keys() != spec["transitions"].keys()
            or any(not isinstance(values, list)
                   or not all(isinstance(role, str) for role in values) for values in roles.values())):
        raise TicketFlowError("invalid role map or action set changed")
    for ticket in state.values():
        if (not isinstance(ticket, dict) or type(ticket.get("revision")) is not int
                or ticket["revision"] < 0 or any(not isinstance(ticket.get(key), str)
                                                 for key in ("status", "last_event"))):
            raise TicketFlowError("invalid ticket state")
    seen = set()
    for event in events:
        if export_formats and isinstance(event, dict) and isinstance(event.get("note"), dict):
            note = event["note"]
            if (note.keys() != {"parts"} or not isinstance(note["parts"], list)
                    or not all(isinstance(part, str) for part in note["parts"])):
                raise TicketFlowError("invalid ticket note parts")
            event["note"] = " ".join(note["parts"])
        if (not isinstance(event, dict) or type(event.get("base_revision")) is not int
                or any(not isinstance(event.get(key), str)
                       for key in ("id", "ticket", "role", "kind", "note"))):
            raise TicketFlowError("invalid ticket event")
        if not event["id"] or event["id"] in seen:
            raise TicketFlowError("event IDs must be nonempty and unique within a batch")
        seen.add(event["id"])
    return state, events, roles


def accepted_assessment(result, note, candidates):
    if not isinstance(result, dict) or result.keys() != {"action", "quote"}:
        return None
    action, quote = result["action"], result["quote"]
    if action == "hold" and quote == "":
        return "hold"
    if (not isinstance(action, str) or action not in candidates or not isinstance(quote, str)
            or not quote.strip() or quote not in note):
        return None
    return action



def execute_ticket_flow(spec, inputs, *, worker=None, teacher=None, export_formats=False):
    """Apply only verified role/revision/state transitions and emit the audit with them."""
    state, events, roles = read_batch(spec, inputs, export_formats=export_formats)
    transitions = spec["transitions"]
    decisions = {}
    trace = []
    for event in events:
        event_id, ticket_id = event["id"], event["ticket"]
        ticket = state.get(ticket_id)
        kind, note = event["kind"], event["note"]
        actor = "program"
        status = "held"
        if ticket is None:
            reason = "unknown_ticket"
        elif ticket["last_event"] == event_id:
            status, reason = "skipped", "already_applied"
        elif ticket["revision"] != event["base_revision"]:
            reason = "stale_revision"
        elif kind != "assess" and kind not in transitions:
            reason = "unsupported_kind"
        else:
            candidates = transitions if kind == "assess" else {kind: transitions[kind]}
            action = None
            if worker is not None:
                actor = "worker"
                action = accepted_assessment(worker(event, candidates), note, candidates)
            if teacher is not None and action in {None, "hold"}:
                actor = "teacher"
                action = accepted_assessment(teacher(event, candidates), note, candidates)
            if action == "hold" or (worker is None and teacher is None):
                reason = "insufficient_evidence"
            elif action is None:
                reason = "assessment_unavailable"
            elif event["role"] not in roles[action]:
                reason = "approval_required"
            elif ticket["status"] != transitions[action]["from"]:
                reason = "invalid_transition"
            else:
                ticket.update(status=transitions[action]["to"], revision=ticket["revision"] + 1,
                              last_event=event_id)
                status, reason = "applied", action
        decisions[event_id] = {"status": status, "reason": reason, "ticket": ticket_id}
        trace.append({"event": event_id, "decider": actor, **decisions[event_id]})
    return {"status": "completed", "writes": {
        "state.json": json.dumps(state, ensure_ascii=False),
        "report.json": json.dumps({"decisions": decisions}, ensure_ascii=False),
    }}, trace
