
import json

import pytest

from kernel.repeatable import RepeatableRunner
from kernel.ticket_flow import (TicketFlowError, compile_ticket_flow, execute_ticket_flow,
                              policy_digest)


POLICY = "Checked ticket policy"
TRANSITIONS = {
    "resolve": {"from": "open", "to": "resolved", "criterion": "Completed work and tested result"},
    "reopen": {"from": "resolved", "to": "open", "criterion": "Confirmed recurrence"},
}
ROLES = {"resolve": ["operator"], "reopen": ["operator"]}
STATE = {"A": {"revision": 2, "status": "open", "last_event": "old", "owner": "night"}}


def spec():
    return compile_ticket_flow({"kind": "ticket_events", "version": 1,
                                "policy_sha256": policy_digest(POLICY),
                                "transitions": TRANSITIONS})


def event(event_id="E1", *, revision=2, role="operator", kind="resolve", ticket="A"):
    return {"id": event_id, "ticket": ticket, "base_revision": revision, "role": role,
            "kind": kind, "note": "Replaced and tested successfully"}


def batch(events, roles=ROLES):
    return {"state.json": json.dumps(STATE), "roles.json": json.dumps(roles),
            "events.json": json.dumps(events), "policy.txt": POLICY}


def accept(event, candidates):
    return {"action": next(iter(candidates)), "quote": event["note"]}


def unpack(result):
    writes = result["writes"]
    return json.loads(writes["state.json"]), json.loads(writes["report.json"])["decisions"]


def test_current_roles_control_writes_even_with_positive_model_evidence():
    inputs = batch([event(), event("E2", role="lead")], {"resolve": ["lead"], "reopen": []})
    result, _ = execute_ticket_flow(spec(), inputs, teacher=accept)
    state, decisions = unpack(result)
    assert decisions["E1"]["reason"] == "approval_required"
    assert decisions["E2"]["status"] == "applied"
    assert state["A"] == {"revision": 3, "status": "resolved", "last_event": "E2", "owner": "night"}


def test_replay_and_stale_skip_model_and_valid_events_apply_in_order():
    events = [event("old", revision=1), event("unknown", ticket="X"), event("good"),
              event("stale"), event("recur", revision=3, kind="reopen")]
    judged = []

    def assess(row, options):
        judged.append(row["id"])
        return accept(row, options)

    result, _ = execute_ticket_flow(spec(), batch(events), worker=assess)
    state, decisions = unpack(result)
    assert judged == ["good", "recur"]
    assert [row["reason"] for row in decisions.values()] == [
        "already_applied", "unknown_ticket", "resolve", "stale_revision", "reopen"]
    assert state["A"]["revision"] == 4
    assert state["A"]["status"] == "open"


def test_invalid_quote_and_wrong_action_do_not_mutate_state():
    outcomes = iter([{"action": "resolve", "quote": "made up"},
                     {"action": "reopen", "quote": event()["note"]}])
    result, trace = execute_ticket_flow(
        spec(), batch([event(), event("E2")]), worker=lambda *_: next(outcomes))
    state, decisions = unpack(result)
    assert state == STATE
    assert [row["reason"] for row in decisions.values()] == ["assessment_unavailable"] * 2
    assert [row["decider"] for row in trace] == ["worker"] * 2


def test_policy_drift_and_duplicate_events_fail_before_any_judgment():
    inputs = batch([event()])
    inputs["policy.txt"] += " updated"
    with pytest.raises(TicketFlowError, match="policy changed"):
        execute_ticket_flow(spec(), inputs, teacher=accept)
    with pytest.raises(TicketFlowError, match="unique"):
        execute_ticket_flow(spec(), batch([event(), event()]), teacher=accept)


class Client:
    model = "fixture"

    def __init__(self, replies):
        self.replies = iter(replies)
        self.prompts = []

    def complete(self, prompt, max_tokens):
        self.prompts.append(prompt)
        return json.dumps(next(self.replies))


def test_compile_replays_verified_demo_and_freezes_the_same_executable(tmp_path):
    inputs = batch([event()])
    expected, _ = execute_ticket_flow(spec(), inputs, teacher=accept)
    teacher = Client([{"transitions": TRANSITIONS}, accept(event(), TRANSITIONS)])
    runner = RepeatableRunner(teacher, None, root=tmp_path, family="ticket_updates",
                              enable_worker=False, enable_escalation=True)
    learned = runner.learn_ticket_contract(expected, inputs)
    assert learned["status"] == "completed"
    assert learned["workflow"]["executable"] == spec()
    assert [call["stage"] for call in runner.stages] == ["learn", "ticket_demo_assess"]
    execution = RepeatableRunner(Client([accept(event(), TRANSITIONS)]), None,
                                 family="ticket_updates", enable_worker=False)
    assert execution.execute_ticket_contract(learned["workflow"], inputs) == expected


def test_compiler_cannot_freeze_workflow_with_wrong_demo_effect(tmp_path):
    inputs = batch([event()])
    expected, _ = execute_ticket_flow(spec(), inputs, teacher=accept)
    teacher = Client([{"transitions": TRANSITIONS}, {"action": "hold", "quote": ""}])
    runner = RepeatableRunner(teacher, None, root=tmp_path, family="ticket_updates")
    assert runner.learn_ticket_contract(expected, inputs)["status"] == "needs_review"
    assert not (tmp_path / ".kernel" / "workflows").exists()


def test_transfer_envelope_and_note_parts_preserve_order_and_effect():
    normal = event()
    normal["note"] = "New latch installed. Five tests passed."
    structured = {**normal, "note": {"parts": ["New latch installed.", "Five tests passed."]}}
    inputs = batch({"events": [structured], "source": "export"})
    inputs["policy_review.json"] = '{"current":"R1","approved":"R1"}'
    seen = []

    def assess(row, candidates):
        seen.append(row["note"])
        return accept(row, candidates)

    packed, _ = execute_ticket_flow(spec(), inputs, teacher=assess, export_formats=True)
    flat, _ = execute_ticket_flow(spec(), batch([normal]), teacher=accept)
    assert seen == [normal["note"]]
    assert unpack(packed) == unpack(flat)
    with pytest.raises(TicketFlowError, match="state map, an event list"):
        execute_ticket_flow(spec(), inputs, teacher=accept)


@pytest.mark.parametrize("events", [
    {"events": [event()], "changes": []},
    [event(), {**event("E2"), "note": {"parts": ["Tested", {"passed": True}]}}],
])
def test_malformed_export_is_rejected_before_any_event_is_assessed(events):
    inputs = batch(events)
    inputs["policy_review.json"] = '{"current":"R1","approved":"R1"}'
    teacher = Client([])
    runner = RepeatableRunner(teacher, None, family="ticket_updates_transfer", enable_worker=False)
    workflow = {"family": "ticket_updates_transfer", "executable": spec()}
    assert runner.execute_ticket_contract(workflow, inputs) == {
        "status": "needs_review", "reason": "conflicting_required",
    }
    assert not teacher.prompts


def test_unapproved_policy_cannot_execute_or_start_compilation(tmp_path):
    inputs = batch([event()])
    inputs["policy_review.json"] = '{"current":"R2","approved":"R1"}'
    teacher = Client([])
    runner = RepeatableRunner(teacher, None, root=tmp_path, family="ticket_updates_policy_migration",
                              enable_worker=False)
    workflow = {"family": "ticket_updates_policy_migration", "executable": spec()}
    review = {"status": "needs_review", "reason": "conflicting_required"}
    assert runner.execute_ticket_contract(workflow, inputs) == review
    assert runner.learn_ticket_contract({}, inputs) == review
    assert not teacher.prompts
    assert not (tmp_path / ".kernel" / "workflows").exists()
