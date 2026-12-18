
import json

import pytest

from kernel.asset_loan_flow import LoanFlowError, compile_loan_flow, execute_loan_flow, handbook_digest
from kernel.repeatable import RepeatableRunner


HANDBOOK = "Reserve and audit equipment."
FILES = {key: key + ".json" for key in ("assets", "requests", "state", "policy", "report", "outbox")}
FILES["handbook"] = "handbook.txt"
OUTPUTS = [FILES[key] for key in ("state", "report", "outbox")]


def spec():
    return compile_loan_flow({"kind": "asset_loans", "version": 1,
                              "handbook_sha256": handbook_digest(HANDBOOK), "files": FILES})


def request(key, *, start=10, end=12, role="member", priority="standard", site="studio"):
    return {"id": key, "requester": key + "-owner", "kind": "camera", "site": site,
            "start": start, "end": end, "role": role, "priority": priority}


def inputs(requests, *, order=None):
    policy = {"allowed_roles": ["member"], "closed_assets": ["A"],
              "priority_order": order or ["urgent", "standard"]}
    return {
        "handbook.txt": HANDBOOK,
        "assets.json": json.dumps({
            "A": {"kind": "camera", "site": "studio", "enabled": True},
            "B": {"kind": "camera", "site": "studio", "enabled": True},
            "C": {"kind": "camera", "site": "remote", "enabled": True},
        }),
        "state.json": "{}",
        "requests.json": json.dumps(requests),
        "policy.json": json.dumps(policy),
    }


def unpack(result):
    return tuple(json.loads(result["writes"][path]) for path in OUTPUTS)


def test_bundle_uses_current_priority_permissions_and_the_committed_candidate_values():
    data = inputs([request("S"), request("U", priority="urgent"),
                   request("V", start=12, end=13), request("W", role="guest"),
                   request("X", site="unavailable")])
    result, trace = execute_loan_flow(spec(), data)
    state, audit, outbox = unpack(result)
    assert set(state) == {"U", "V"}
    assert audit["events"]["S"]["reason"] == "time_conflict"
    assert audit["events"]["W"]["reason"] == "approval_required"
    assert audit["events"]["X"]["reason"] == "asset_unavailable"
    assert set(outbox["confirmations"]) == set(state)
    for key, booking in state.items():
        assert booking["asset"] == audit["events"][key]["asset"] == "B"
        assert outbox["confirmations"][key] == {
            "recipient": booking["requester"], "asset": booking["asset"],
            "start": booking["start"], "end": booking["end"],
        }
    assert {row["request"] for row in trace if row["confirmation_prepared"]} == {"U", "V"}


def test_replay_preserves_existing_reservations_without_confirmations():
    data = inputs([request("R1"), request("R2", start=12, end=14)])
    first, _ = execute_loan_flow(spec(), data)
    revised = inputs([request("R1"), request("R2", start=12, end=15)])
    revised["state.json"] = first["writes"]["state.json"]
    second, _ = execute_loan_flow(spec(), revised)
    state, audit, outbox = unpack(second)
    assert state == unpack(first)[0]
    assert audit["events"]["R1"]["reason"] == "already_reserved"
    assert audit["events"]["R2"]["reason"] == "request_conflict"
    assert outbox == {"confirmations": {}}


def test_fully_held_batch_still_has_an_audit_and_empty_outbox():
    data = inputs([request("X", role="guest"), request("Y", start=11, end=11)])
    result, _ = execute_loan_flow(spec(), data)
    assert result["status"] == "completed"
    state, audit, outbox = unpack(result)
    assert not state
    assert not outbox["confirmations"]
    assert [event["reason"] for event in audit["events"].values()] == [
        "approval_required", "invalid_window"]


def test_changed_handbook_and_write_contract_block_without_proposals():
    runner = RepeatableRunner(None, None, offline=True, family="asset_loans")
    data = inputs([request("Q")])
    result = runner.execute_asset_loan_contract({"executable": spec()}, data, ["state.json"])
    assert result == {"status": "needs_review", "reason": "other"}
    data["handbook.txt"] = "New handbook"
    result = runner.execute_asset_loan_contract({"executable": spec()}, data, OUTPUTS)
    assert result == {"status": "needs_review", "reason": "other"}
    assert "changed" in runner.last_trace[0]["reason"]


def test_compiler_rejects_colliding_and_escaping_paths():
    for name in ("STATE.json", "../state.json"):
        broken = spec()
        broken["files"]["outbox"] = name
        with pytest.raises(LoanFlowError):
            compile_loan_flow(broken)


class Teacher:
    model = "fixture"

    def complete(self, prompt, max_tokens):
        return json.dumps({"files": FILES})


def test_compiler_validates_all_artifacts_of_demo_before_freezing(tmp_path):
    runner = RepeatableRunner(Teacher(), None, root=tmp_path, family="asset_loans")
    data = inputs([request("Q")])
    expected, _ = execute_loan_flow(spec(), data)
    wrong = {**expected, "writes": {**expected["writes"], "outbox.json": '{"confirmations":{}}'}}
    assert runner.learn_asset_loan_contract(wrong, data)["status"] == "needs_review"
    learned = runner.learn_asset_loan_contract(expected, data)
    assert learned["status"] == "completed"
    assert learned["workflow"]["executable"] == spec()

    offline = RepeatableRunner(None, None, offline=True, family="asset_loans")
    assert offline.execute_asset_loan_contract(learned["workflow"], data, OUTPUTS) == expected
    assert {call["model"] for call in offline.stages} == {"engine:asset_loans"}
