"""M4.6 host protection: locked-event invariant across draft/native/final, buffer preservation, zero-write block."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_tool_router import POLICY_M41_FULL, route_adaptive_tool_execution, validate_candidate_response  # noqa: E402
from kernel.student_tools import guard_validate_submission  # noqa: E402

CONTRACT = {"output_paths": ["calendar.json"], "top_level_keys": ["changes", "pending"],
            "enums": {"action": ["reschedule", "cancel", "create"], "pending_reason": ["conflict", "locked_event"]}}


def _inputs(*, locked=True, min_buf=0):
    return {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1], "timezone": "+08:00"}),
        "params.json": json.dumps({"min_buffer_minutes": min_buf}),
        "events.json": json.dumps({"events": [
            {"event_id": "E1", "title": "Board", "start": "2026-12-21T10:00:00+08:00", "end": "2026-12-21T11:00:00+08:00", "locked": locked},
            {"event_id": "E2", "title": "Sync", "start": "2026-12-21T11:30:00+08:00", "end": "2026-12-21T12:30:00+08:00", "locked": False},
        ]}),
        "messages.json": json.dumps({"messages": [{"message_id": "M1", "text": "cancel Board"}]}),
    }


def _resp(changes, pending=None):
    return {"status": "completed", "writes": {"calendar.json": json.dumps({"changes": changes, "pending": pending or []})}}


def test_locked_cancel_and_move_are_rejected_with_locatable_fact_and_source_ref():
    inp = _inputs()
    for ch in ({"event_id": "E1", "source_id": "M1", "action": "cancel", "start": None, "end": None},
               {"event_id": "E1", "source_id": "M1", "action": "reschedule", "start": "2026-12-21T09:00:00+08:00", "end": "2026-12-21T10:00:00+08:00"}):
        res = validate_candidate_response(response=_resp([ch]), inputs=inp, contract=CONTRACT, policy=POLICY_M41_FULL)
        assert res["valid"] is False and "calendar_locked" in res["rule_hits"]
        errs = [e for e in res["errors"] if e.startswith("calendar_locked_event_modified")]
        assert errs and "event_id=E1" in errs[0] and "source_ref=events.json:E1" in errs[0]
        # no standard-answer correction text is injected (only the locatable fat with action)
        assert "pending" not in errs[0] and "suggest" not in errs[0]
    # guard tool gives the same locatable fact for native remedy
    g = guard_validate_submission(status="completed", deliverable=json.loads(_resp([{"event_id": "E1", "action": "cancel", "start": None, "end": None}])["writes"]["calendar.json"]),
                                  reason=None, contract=CONTRACT, inputs=inp)
    assert not g["valid"] and any("calendar_locked_event_modified:event_id=E1" in e for e in g["errors"])


def test_unlocked_cancel_and_legal_pending_delivery_still_valid():
    inp = _inputs(locked=False)
    # unlocked cancel allowed, releases E1; reschedule E2 to E1's old slot
    res = validate_candidate_response(response=_resp([
        {"event_id": "E1", "source_id": "M1", "action": "cancel", "start": None, "end": None},
        {"event_id": "E2", "source_id": "M2", "action": "reschedule", "start": "2026-12-21T10:00:00+08:00", "end": "2026-12-21T11:00:00+08:00"},
    ]), inputs=inp, contract=CONTRACT, policy=POLICY_M41_FULL)
    assert res["valid"] is True
    # x11-style single conflict held in pending while legal change delivered
    inp2 = _inputs(locked=False, min_buf=15)
    res2 = validate_candidate_response(response=_resp([
        {"event_id": "E2", "source_id": "M3", "action": "reschedule", "start": "2026-12-21T15:00:00+08:00", "end": "2026-12-21T16:00:00+08:00"}],
        [{"source_id": "M2", "reason": "conflict", "candidate_event_ids": ["E1"]}]), inputs=inp2, contract=CONTRACT, policy=POLICY_M41_FULL)
    assert res2["valid"] is True
    # locked event listed as pending is allowed
    inp3 = _inputs(locked=True)
    res3 = validate_candidate_response(response=_resp([], [{"source_id": "M1", "reason": "locked_event", "candidate_event_ids": ["E1"]}]),
                                      inputs=inp3, contract=CONTRACT, policy=POLICY_M41_FULL)
    assert res3["valid"] is True


def test_route_blocked_locked_cancel_triggers_same_model_remedy_and_zero_write_on_persistent_violation():
    inp = _inputs()
    req = {"prompt": "handle request", "inputs": inp, "output_paths": ["calendar.json"], "contract": CONTRACT}
    draft = _resp([{"event_id": "E1", "source_id": "M1", "action": "cancel", "start": None, "end": None}])
    seen = []

    def native_fail(r):
        seen.append(r)
        return _resp([{"event_id": "E1", "source_id": "M1", "action": "cancel", "start": None, "end": None}])

    res = route_adaptive_tool_execution(req, run_draft_fn=lambda r: draft, run_native_fn=native_fail, policy=POLICY_M41_FULL)
    assert res["triggered_native"] is True and len(seen) == 1 and seen[0] == req
    assert len(res["trigger_reasons"]) == 1 and "calendar_locked_event_modified:event_id=E1" in res["trigger_reasons"][0]
    assert res["routing_decision"] == "needs_review_after_native_failure"
    assert res["final_response"]["status"] == "needs_review" and res["final_response"]["writes"] == {}
    assert "contract_validation_failed_after_native" in res["final_response"]["reason"]
    assert res["draft_response"] == draft  # original first draft preserved

    # native remedy that fixes to legal pending is accepted; draft still preserved as raw failed draft
    def native_ok(r):
        return _resp([], [{"source_id": "M1", "reason": "locked_event", "candidate_event_ids": ["E1"]}])

    res2 = route_adaptive_tool_execution(req, run_draft_fn=lambda r: draft, run_native_fn=native_ok, policy=POLICY_M41_FULL)
    assert res2["triggered_native"] is True and res2["routing_decision"] == "native_accepted"
    assert res2["draft_response"] == draft and res2["draft_validation"]["valid"] is False
    assert res2["final_response"]["status"] == "completed"
