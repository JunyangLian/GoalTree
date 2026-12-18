
from copy import deepcopy
import json

from kernel.repeatable import RepeatableRunner
from kernel.schedule_flow import FIELD_GROUPS, policy_digest
from kernel.workflow_routing import plan_route, workflow_sha256


REQUEST = "Prepare the employee shift assignments."
OUTPUTS = ["route.json", "schedule.json", "state.json"]


def setup(request=REQUEST, *, revision="R2"):
    policy = "Schedule all shifts."
    workflow = {
        "name": "schedule", "family": "shift_scheduling",
        "steps": ["Read and solve"], "parameters": ["roster"], "outputs": ["schedule.json"],
        "checks": ["coverage"], "escalations": ["infeasible"],
        "executable": {
            "kind": "shift_schedule", "version": 1, "policy_sha256": policy_digest(policy),
            "fields": {group: {key: key for key in keys} for group, keys in FIELD_GROUPS.items()},
        },
    }
    installed = {}
    entries = {}
    for name, version in (("shift-v1", "R1"), ("shift-v2", "R2")):
        identity = {"type": "staffing", "policy_key": "staffing", "policy_revision": version}
        installed[name] = dict(identity, intent="Assign staff to shifts.",
                               required_files=["policy.txt", "roster.json"], outputs=["schedule.json"])
        entries[name] = dict(identity, workflow=deepcopy(workflow), sha256=workflow_sha256(workflow))
    installed["equipment-v1"] = {
        "type": "equipment", "intent": "Reserve shared gear.", "policy_key": "equipment",
        "policy_revision": "L1", "required_files": ["assets.json"], "outputs": ["state.json"],
    }
    registry = {"version": 1, "workflows": entries,
                "intent_terms": {"staffing": ["employee shift"], "equipment": ["gear"]}}
    problem = {
        "shifts": {"A": {"start": 8, "end": 9, "skill": "desk"}},
        "staff": {"Jo": {"available": ["A"], "skills": ["desk"], "max_shifts": 1, "avoid": []}},
        "previous": {}, "policy": {"avoid_cost": 0, "change_cost": 0, "closed": []},
    }
    inputs = {"request.txt": request, "workflow_catalog.json": json.dumps(installed),
              "environment.json": json.dumps({"policy_revisions": {"staffing": revision}}),
              "roster.json": json.dumps(problem), "policy.txt": policy, "state.json": "{}"}
    return inputs, registry


def staffing(*_):
    return {"intent": "staffing", "evidence": "employee shift assignments"}


def test_program_selects_compatible_version_and_checks_registry_hash():
    inputs, registry = setup()
    route, trace, workflow = plan_route(inputs, OUTPUTS, registry, staffing)
    assert route == {"decision": "reuse", "reason": "matched", "workflow": "shift-v2"}
    assert trace["policy_revision"] == "R2"
    assert trace["workflow_sha256"] == workflow_sha256(workflow)
    registry["workflows"]["shift-v2"]["workflow"]["name"] = "changed"
    route, _, workflow = plan_route(inputs, OUTPUTS, registry, staffing)
    assert route["reason"] == "invalid_workflow_binding"
    assert workflow is None


def test_policy_mismatch_and_missing_inputs_hold_even_after_clear_intent():
    inputs, registry = setup(revision="R3")
    assert plan_route(inputs, OUTPUTS, registry, staffing)[0]["reason"] == "policy_changed"
    inputs, registry = setup()
    inputs.pop("roster.json")
    assert plan_route(inputs, OUTPUTS, registry, staffing)[0]["reason"] == "missing_inputs"
    inputs, registry = setup()
    catalog = json.loads(inputs["workflow_catalog.json"])
    catalog["shift-pilot"] = catalog["shift-v2"]
    inputs["workflow_catalog.json"] = json.dumps(catalog)
    assert plan_route(inputs, OUTPUTS, registry, staffing)[0]["reason"] == "ambiguous_workflow"


def test_unsupported_intent_and_guess_have_no_executable():
    inputs, registry = setup("Please process this batch; I have not chosen a job.")
    route, _, workflow = plan_route(inputs, OUTPUTS, registry, staffing)
    assert route["reason"] == "ambiguous_intent"
    assert workflow is None
    route, _, workflow = plan_route(inputs, OUTPUTS, registry,
                                    lambda *_: {"intent": "review", "reason": "no_match"})
    assert route["reason"] == "no_match"
    assert workflow is None


class Client:
    model = "fixture"

    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def complete(self, prompt, max_tokens):
        self.prompts.append(prompt)
        return self.reply


def test_guarded_execution_hides_versions_and_runs_only_selected_engine():
    inputs, registry = setup()
    client = Client(json.dumps(staffing()))
    runner = RepeatableRunner(client, None, family="workflow_selection")
    result = runner.execute_guarded_route("teacher", inputs, OUTPUTS, registry)
    assert set(result["writes"]) == {"route.json", "schedule.json"}
    assert json.loads(result["writes"]["schedule.json"])["assignments"] == {"A": "Jo"}
    assert len(client.prompts) == 1
    prompt = client.prompts[0]
    assert all(value not in prompt for value in ("shift-v2", "workflow_sha256", "state.json"))
    assert runner.last_trace[0]["workflow"] == "shift-v2"
    assert runner.stages[0]["intent_reply"] == {
        "intent": "staffing", "reason": None, "evidence_in_request": True,
    }


def test_invalid_response_and_child_extra_write_remain_review_only(monkeypatch):
    inputs, registry = setup()
    client = Client("{")
    runner = RepeatableRunner(client, None, family="workflow_selection")
    result = runner.execute_guarded_route("teacher", inputs, OUTPUTS, registry)
    assert set(result["writes"]) == {"route.json"}
    assert json.loads(result["writes"]["route.json"])["reason"] == "intent_unavailable"
    client.reply = json.dumps(staffing())

    def unsafe_child(workflow, sources):
        assert set(sources) == {"roster.json", "policy.txt"}
        return {"status": "completed", "writes": {"schedule.json": "{}", "state.json": "{}"}}

    monkeypatch.setattr(runner, "execute_schedule_contract", unsafe_child)
    result = runner.execute_guarded_route("teacher", inputs, OUTPUTS, registry)
    assert set(result["writes"]) == {"route.json"}
    assert json.loads(result["writes"]["route.json"])["reason"] == "execution_blocked"



def test_independent_grounding_accepts_original_language_without_registered_terms():
    request = "\u8bf7\u5b89\u6392\u660e\u5929\u503c\u73ed\u4eba\u5458\u3002"
    inputs, registry = setup(request)

    def assign(*_):
        return {"intent": "staffing", "evidence": request}

    old_route, _, _ = plan_route(inputs, OUTPUTS, registry, assign)
    assert old_route["decision"] == "review"
    route, trace, _ = plan_route(inputs, OUTPUTS, registry, assign, verify=assign)
    assert route["workflow"] == "shift-v2"
    assert trace["intent_verification"] == "agreed"


def test_only_quoted_evidence_cannot_authorize_a_workflow():
    request = 'My old note said "employee shift assignments". This is only for reference.'
    inputs, registry = setup(request)
    checks = []

    def verify(*args):
        checks.append(args)
        return staffing()

    route, trace, selected = plan_route(inputs, OUTPUTS, registry, staffing, verify=verify)
    assert route["decision"] == "review"
    assert trace["detail"] == "quoted evidence alone"
    assert selected is None and not checks

    active = 'Please start "employee shift assignments" now.'
    inputs, registry = setup(active)
    contextual = lambda *_: {"intent": "staffing", "evidence": active}
    assert plan_route(inputs, OUTPUTS, registry, contextual, verify=contextual)[0]["workflow"] == "shift-v2"


def test_disagreement_failure_and_explicit_review_prevent_execution():
    request = "Compare employee shift assignments with the gear request before choosing."
    inputs, registry = setup(request)
    reviews = [
        ({"intent": "equipment", "evidence": "gear request"}, "ambiguous_intent"),
        ({"intent": "review", "reason": "no_match"}, "no_match"),
        ({"intent": "staffing", "evidence": "made up"}, "intent_verification_failed"),
        (None, "intent_verification_failed"),
    ]
    for reply, reason in reviews:
        route, _, selected = plan_route(inputs, OUTPUTS, registry, staffing, verify=lambda *_: reply)
        assert route["reason"] == reason
        assert selected is None


def test_semantic_check_uses_teacher_only_after_structural_checks():
    request = "\u8bf7\u5b89\u6392\u660e\u5929\u503c\u73ed\u4eba\u5458\u3002"
    reply = json.dumps({"intent": "staffing", "evidence": request})
    worker, teacher = Client(reply), Client(reply)
    inputs, registry = setup(request, revision="R3")
    runner = RepeatableRunner(teacher, worker, family="workflow_selection_language")
    result = runner.execute_guarded_route("worker", inputs, OUTPUTS, registry, verify_intent=True)
    assert set(result["writes"]) == {"route.json"}
    assert not teacher.prompts

    inputs, registry = setup(request)
    result = runner.execute_guarded_route("worker", inputs, OUTPUTS, registry, verify_intent=True)
    assert set(result["writes"]) == {"route.json", "schedule.json"}
    assert [row["stage"] for row in runner.stages[-4:]] == [
        "route_intent", "route_intent_verify", "execute", "execute"]
    _, context = teacher.prompts[-1].split("\n\n", 1)
    assert set(json.loads(context)) == {"request", "intents"}


def test_fixed_ambiguous_hold_gets_one_independent_recheck():
    request = "Give each counter window a qualified person and save it."
    inputs, registry = setup(request)
    worker = Client('{"intent":"review","reason":"ambiguous_intent"}')
    teacher = Client(json.dumps({"intent": "staffing", "evidence": request}))
    runner = RepeatableRunner(teacher, worker, family="workflow_selection_hold_recheck")
    baseline = runner.execute_guarded_route("worker", inputs, OUTPUTS, registry,
                                            verify_intent=True, replay_hold="ambiguous_intent")
    assert set(baseline["writes"]) == {"route.json"}
    result = runner.execute_guarded_route("worker", inputs, OUTPUTS, registry,
                                          verify_intent=True, reconsider_hold=True,
                                          replay_hold="ambiguous_intent")
    assert set(result["writes"]) == {"route.json", "schedule.json"}
    assert runner.last_trace[0]["hold_reconsideration"] == "authorized"
    assert len(teacher.prompts) == 1
    assert not worker.prompts
    first_calls = [row for row in runner.stages if row["stage"] == "route_intent"]
    assert len(first_calls) == 2
    assert first_calls[0] == first_calls[1]
    assert [row["stage"] for row in runner.stages].count("route_hold_reconsider") == 1
    assert not any(row["stage"] == "route_intent_verify" for row in runner.stages)


def test_hold_recheck_preserves_no_match_and_fails_closed():
    inputs, registry = setup('Old note: "employee shift assignments". Only summarize it.')
    teacher = Client(json.dumps(staffing()))
    worker = Client("{}")
    runner = RepeatableRunner(teacher, worker, family="workflow_selection_hold_recheck")
    assert set(runner.execute_guarded_route(
        "worker", inputs, OUTPUTS, registry, verify_intent=True, reconsider_hold=True,
        replay_hold="no_match")["writes"]) == {"route.json"}
    assert not teacher.prompts
    for response in (staffing(), {"intent": "staffing", "evidence": "invented text"},
                     {"intent": "review", "reason": "no_match"}):
        teacher.reply = json.dumps(response)
        result = runner.execute_guarded_route(
            "worker", inputs, OUTPUTS, registry, verify_intent=True, reconsider_hold=True,
            replay_hold="ambiguous_intent")
        assert set(result["writes"]) == {"route.json"}
    assert len(teacher.prompts) == 3
    assert not worker.prompts


def test_reconsidered_authorization_still_needs_compatible_workflow_and_inputs():
    teacher = Client(json.dumps(staffing()))
    runner = RepeatableRunner(teacher, None, family="workflow_selection_hold_recheck")
    inputs, registry = setup(revision="R3")
    for error in ("policy_changed", "missing_inputs", "invalid_workflow_binding"):
        result = runner.execute_guarded_route(
            "teacher", inputs, OUTPUTS, registry, verify_intent=True, reconsider_hold=True,
            replay_hold="ambiguous_intent")
        assert set(result["writes"]) == {"route.json"}
        assert json.loads(result["writes"]["route.json"])["reason"] == error
        if error == "policy_changed":
            inputs, registry = setup()
            roster = inputs.pop("roster.json")
        elif error == "missing_inputs":
            inputs["roster.json"] = roster
            registry["workflows"]["shift-v2"]["sha256"] = "invalid"
