"""M4.8 product host-fact regression: calendar dependency/buffer/locked facts and retail approval facts."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.action_feedback import (  # noqa: E402
    ACTION_FEEDBACK_VERSION,
    calendar_action_facts,
    collect_action_facts,
    render_facts_feedback,
    retail_action_facts,
)
from kernel.adaptive_tool_router import (  # noqa: E402
    POLICY_M48_FULL,
    validate_candidate_response,
)
from kernel.unified_validation import unified_validate_response  # noqa: E402

FACT_KEYS = {"violation_type", "evidence_refs", "candidate_record_id", "actual_value", "operator", "limit_value"}


def _cal_contract():
    return {
        "output_paths": ["calendar.json"],
        "top_level_keys": ["changes", "pending"],
        "enums": {"action": ["reschedule", "cancel", "create"],
                  "pending_reason": ["conflict", "locked_event", "ambiguous_event", "missing_time"]},
    }


def _cal_inputs(*, lock_b=False, min_buffer=15, b_start="2026-12-21T13:55:00+08:00",
                b_end="2026-12-21T14:25:00+08:00", tz_current="+08:00"):
    return {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1],
                                   "current_time": "2026-12-15T09:00:00+08:00", "timezone": tz_current,
                                   "interval_semantics": "half_open"}),
        "params.json": json.dumps({"min_buffer_minutes": min_buffer}),
        "events.json": json.dumps({"events": [
            {"event_id": "E_CANCEL", "title": "sync", "start": "2026-12-21T18:00:00+08:00",
             "end": "2026-12-21T18:30:00+08:00", "locked": False},
            {"event_id": "E_MOVE", "title": "rehearsal", "start": "2026-12-21T10:00:00+08:00",
             "end": "2026-12-21T10:30:00+08:00", "locked": False},
            {"event_id": "E_PROTECT", "title": "recording", "start": b_start, "end": b_end, "locked": lock_b},
        ]}),
        "messages.json": json.dumps({"messages": [
            {"message_id": "M_MOVE", "received_at": "2026-12-15T08:15:00+08:00", "text": "move"},
            {"message_id": "M_CANCEL", "received_at": "2026-12-15T08:17:00+08:00", "text": "cancel"},
        ]}),
    }


def _cal_resp(changes, pending=None):
    return {"status": "completed", "writes": {"calendar.json": json.dumps({"changes": changes, "pending": pending or []})}}


def _retail_contract():
    return {
        "output_paths": ["reviews.json"],
        "top_level_keys": ["reviews"],
        "enums": {"action": ["refund", "exchange", "hold", "reject"],
                  "reason_code": ["within_policy", "outside_window", "already_cancelled", "identity_unverified",
                                  "invalid_quantity", "manual_review", "ambiguous_line", "missing_order_or_line"]},
    }


def _retail_inputs(*, received="2026-12-10T15:55:00+08:00", order_time="2026-12-01T15:55:00+08:00",
                   threshold=10000, refund_window=9, exchange_window=21, duplicate_message=False,
                   alias_message=False, conflicting_duplicate=False):
    msg = {"message_id": "MSG1", "order_id": "ORD1", "customer": "BUYER1", "received_at": received,
           "text": "Please refund all three desk pads. Also exchange the travel box."}
    if alias_message:
        msg = {"msg_id": "MSG1", "order_id": "ORD1", "customer": "BUYER1", "received_at": received,
               "body": "Please refund all three desk pads. Also exchange the travel box."}
    messages = [copy.deepcopy(msg)]
    if duplicate_message:
        m2 = copy.deepcopy(msg)
        m2["received_at"] = "2026-12-10T15:56:00+08:00"  # timestamp-only difference is still legal duplicate delivery
        if conflicting_duplicate:
            if "text" in m2:
                m2["text"] = "Please refund a different item."
            else:
                m2["body"] = "Please refund a different item."
        messages.append(m2)
    return {
        "policy.json": json.dumps({"policy_version": 1, "supported_versions": [1], "currency": "USD", "unit": "cents"}),
        "params.json": json.dumps({"refund_window_days": refund_window, "exchange_window_days": exchange_window,
                                   "manual_review_threshold_cents": threshold, "default_omitted_quantity": True}),
        "orders.json": json.dumps({"orders": [{
            "order_id": "ORD1", "order_time": order_time, "customer": "BUYER1",
            "lines": [
                {"line_no": 1, "sku": "PAD-1", "description": "desk pad", "quantity": 3,
                 "unit_price_cents": 1000, "variant": "Sand"},
                {"line_no": 2, "sku": "BOX-P", "description": "travel box", "quantity": 1,
                 "unit_price_cents": 850},
            ],
        }]}),
        "messages.json": json.dumps({"messages": messages}),
        "cancellations.json": json.dumps({"cancellations": []}),
    }


def _review(**kw):
    base = {
        "review_id": "MSG1#1", "message_id": "MSG1", "order_id": "ORD1", "line_no": 1, "sku": "PAD-1",
        "action": "refund", "quantity": 3, "refund_cents": 3000, "reason_code": "within_policy",
        "evidence": ["messages.json:MSG1", "orders.json:ORD1:1", "policy.json:v1"],
    }
    base.update(kw)
    return base


def _retail_resp(reviews):
    return {"status": "completed", "writes": {"reviews.json": json.dumps({"reviews": reviews}, ensure_ascii=False)}}


def test_fact_schema_has_only_audit_fields():
    facts = calendar_action_facts(json.loads(_cal_resp([
        {"event_id": "E_MOVE", "source_id": "M_MOVE", "action": "reschedule",
         "start": "2026-12-21T13:10:00+08:00", "end": "2026-12-21T13:40:00+08:00"},
    ])["writes"]["calendar.json"]), _cal_inputs(min_buffer=16))
    assert facts and all(set(f) == FACT_KEYS for f in facts)
    assert all("action" not in f and "reason_code" not in f for f in facts)
    text = render_facts_feedback(facts)
    assert "violation_type=" in text and "limit_value=" in text
    assert "pending" not in text.lower() and "within_policy" not in text


def test_calendar_equality_inclusive_and_buffer_violation_with_source_and_gap():
    changes = [{"event_id": "E_MOVE", "source_id": "M_MOVE", "action": "reschedule",
                "start": "2026-12-21T13:10:00+08:00", "end": "2026-12-21T13:40:00+08:00"}]
    # next event starts 13:55 => gap exactly 15 minutes; equality allowed
    inp_ok = _cal_inputs(min_buffer=15)
    res_ok = validate_candidate_response(response=_cal_resp(changes), inputs=inp_ok, contract=_cal_contract(), policy=POLICY_M48_FULL)
    assert res_ok["valid"] is True and res_ok["action_facts"] == []
    # requirement 16 -> actual gap 15 < 16 => fact with source_id, conflict candidate, actual gap and limit
    res_bad = validate_candidate_response(response=_cal_resp(changes), inputs=_cal_inputs(min_buffer=16),
                                          contract=_cal_contract(), policy=POLICY_M48_FULL)
    assert res_bad["valid"] is False and res_bad["rule_hits"].count("action_facts") == 1
    f = next(x for x in res_bad["action_facts"] if x["violation_type"] == "calendar_buffer_violation")
    assert f["candidate_record_id"] == "changes[0]"
    assert f["actual_value"]["source_id"] == "M_MOVE"
    assert f["actual_value"]["conflict_candidate_ids"] == ["E_PROTECT"]
    assert abs(float(f["actual_value"]["actual_gap_minutes"]) - 15.0) < 1e-6
    assert f["operator"] == ">=" and f["limit_value"]["min_buffer_minutes"] == 16
    assert any("params.json:min_buffer_minutes" == x for x in f["evidence_refs"])


def test_calendar_cross_timezone_math_and_batch_cancel_dependency():
    # E_PROTECT at 05:55Z..06:25Z equals 13:55..14:25+08:00; moved interval ends 13:40+08 => gap 15m
    inp = _cal_inputs(min_buffer=15, b_start="2026-12-21T05:55:00+00:00", b_end="2026-12-21T06:25:00+00:00", tz_current="+08:00")
    ch = [{"event_id": "E_MOVE", "source_id": "M_MOVE", "action": "reschedule",
           "start": "2026-12-21T05:10:00+00:00", "end": "2026-12-21T05:40:00+00:00"}]
    res = validate_candidate_response(response=_cal_resp(ch), inputs=inp, contract=_cal_contract(), policy=POLICY_M48_FULL)
    assert res["valid"] is True  # 05:40Z -> 05:55Z gap 15 exactly across offsets

    # unlocked same-batch cancel releases slot => reschedule valid
    inp2 = _cal_inputs(lock_b=False, min_buffer=15)
    changes = [
        {"event_id": "E_PROTECT", "source_id": "M_CANCEL", "action": "cancel", "start": None, "end": None},
        {"event_id": "E_MOVE", "source_id": "M_MOVE", "action": "reschedule",
         "start": "2026-12-21T13:10:00+08:00", "end": "2026-12-21T13:40:00+08:00"},
    ]
    res2 = validate_candidate_response(response=_cal_resp(changes), inputs=inp2, contract=_cal_contract(), policy=POLICY_M48_FULL)
    assert res2["valid"] is True and res2["action_facts"] == []

    # locked same-batch cancel is illegal and does NOT release its interval for an overlapping reschedule
    inp3 = _cal_inputs(lock_b=True, min_buffer=15)
    overlap_changes = [
        changes[0],
        {"event_id": "E_MOVE", "source_id": "M_MOVE", "action": "reschedule",
         "start": "2026-12-21T14:05:00+08:00", "end": "2026-12-21T14:35:00+08:00"},
    ]
    res3 = validate_candidate_response(response=_cal_resp(overlap_changes), inputs=inp3, contract=_cal_contract(), policy=POLICY_M48_FULL)
    assert res3["valid"] is False
    types = [x["violation_type"] for x in res3["action_facts"]]
    assert "calendar_locked_event_modified" in types and "calendar_buffer_violation" in types
    locked = next(x for x in res3["action_facts"] if x["violation_type"] == "calendar_locked_event_modified")
    assert locked["candidate_record_id"] == "changes[0]"
    assert locked["actual_value"]["source_id"] == "M_CANCEL"
    assert locked["limit_value"] == {"protected_attribute": "locked", "value": True}
    buf = next(x for x in res3["action_facts"] if x["violation_type"] == "calendar_buffer_violation")
    assert buf["candidate_record_id"] == "changes[1]"
    assert "E_PROTECT" in buf["actual_value"]["conflict_candidate_ids"]


def test_retail_equality_timezone_threshold_and_legal_other_item():
    # exactly 9 days => allowed for refund; cross-timezone same instant 07:55Z vs 15:55+08
    inp = _retail_inputs(received="2026-12-10T07:55:00+00:00", threshold=3100)
    reviews = [_review(refund_cents=3000)]
    res = validate_candidate_response(response=_retail_resp(reviews), inputs=inp, contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert res["valid"] is True and res["action_facts"] == []
    # 1 microsecond over refund window -> window_exceeded fact
    inp_over = _retail_inputs(received="2026-12-10T15:55:00.000001+08:00", threshold=10000)
    res_over = validate_candidate_response(response=_retail_resp(reviews), inputs=inp_over, contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert res_over["valid"] is False
    wf = next(x for x in res_over["action_facts"] if x["violation_type"] == "window_exceeded")
    assert wf["candidate_record_id"] == "MSG1#1"
    assert wf["operator"] == ">" and wf["limit_value"]["window_seconds"] == "777600"
    assert wf["actual_value"]["elapsed_seconds"] == "777600.000001"

    # amount exactly threshold -> manual_review_required fact; threshold one above -> valid
    inp_eq = _retail_inputs(threshold=3000)
    res_eq = validate_candidate_response(response=_retail_resp(reviews), inputs=inp_eq, contract=_retail_contract(), policy=POLICY_M48_FULL)
    mr = next(x for x in res_eq["action_facts"] if x["violation_type"] == "manual_review_required")
    assert mr["operator"] == ">=" and mr["limit_value"]["threshold_cents"] == 3000
    inp_ok = _retail_inputs(threshold=3001)
    res_ok = validate_candidate_response(response=_retail_resp(reviews), inputs=inp_ok, contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert res_ok["valid"] is True
    # one bad exchange item + one legal refund item: facts only reference the bad candidate record
    inp_multi = _retail_inputs(received="2026-12-10T15:55:00+08:00", threshold=10000)
    bad = _review(review_id="MSG1#2", line_no=2, sku="BOX-P", action="exchange", quantity=1, refund_cents=0,
                  evidence=["messages.json:MSG1", "orders.json:ORD1:2", "policy.json:v1"])
    res_multi = validate_candidate_response(response=_retail_resp([reviews[0], bad]), inputs=inp_multi,
                                            contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert res_multi["valid"] is True and res_multi["action_facts"] == []  # exchange has 21-day window; elapsed 9d legal
    # now make second item invalid via wrong refund cents; first remains untouched in facts
    bad2 = _review(review_id="MSG1#2", line_no=2, sku="BOX-P", action="exchange", quantity=1, refund_cents=5,
                   evidence=["messages.json:MSG1", "orders.json:ORD1:2", "policy.json:v1"])
    res_m2 = validate_candidate_response(response=_retail_resp([reviews[0], bad2]), inputs=inp_multi,
                                         contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert [x["candidate_record_id"] for x in res_m2["action_facts"]] == ["MSG1#2"]
    assert res_m2["action_facts"][0]["violation_type"] == "refund_amount_mismatch"


def test_retail_source_misbinding_aliases_duplicates_and_unverifiable():
    base_review = _review()
    # aliases msg_id/body and legal identical duplicate message delivery do not false-block
    inp_alias = _retail_inputs(alias_message=True, duplicate_message=True)
    res = validate_candidate_response(response=_retail_resp([base_review]), inputs=inp_alias,
                                      contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert res["valid"] is True and res["action_facts"] == []
    # conflicting duplicate delivery -> fact
    inp_conf = _retail_inputs(duplicate_message=True, conflicting_duplicate=True)
    res_conf = validate_candidate_response(response=_retail_resp([base_review]), inputs=inp_conf,
                                           contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "duplicate_message_conflict" for x in res_conf["action_facts"])
    # source misbindings: wrong order id, wrong line/sku, wrong sku, missing line, unknown message
    inp = _retail_inputs()
    cases = [
        (_review(order_id="ORD_OTHER"), "source_misbinding"),
        (_review(line_no=9, sku="PAD-1"), "order_line_missing"),
        (_review(line_no=1, sku="WRONG"), "order_line_sku_mismatch"),
        (_review(message_id="UNKNOWN"), "unverifiable_message_reference"),
    ]
    for rev, vtype in cases:
        r = validate_candidate_response(response=_retail_resp([rev]), inputs=inp,
                                        contract=_retail_contract(), policy=POLICY_M48_FULL)
        assert r["valid"] is False
        assert any(x["violation_type"] == vtype for x in r["action_facts"]), (vtype, r["action_facts"])
    # duplicate review identifier and duplicate approval target
    dup = validate_candidate_response(response=_retail_resp([base_review, copy.deepcopy(base_review)]), inputs=inp,
                                      contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "duplicate_review_identifier" for x in dup["action_facts"])
    # ambiguous line when line_no omitted and sku matches two lines
    inp_amb = _retail_inputs()
    od = json.loads(inp_amb["orders.json"])
    od["orders"][0]["lines"].append({"line_no": 3, "sku": "PAD-1", "description": "desk pad 2",
                                     "quantity": 1, "unit_price_cents": 1000})
    inp_amb["orders.json"] = json.dumps(od)
    amb = validate_candidate_response(response=_retail_resp([_review(line_no=None, sku="PAD-1")]), inputs=inp_amb,
                                      contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "ambiguous_order_line" for x in amb["action_facts"])


def test_retail_identity_quantity_cancellation_and_unverifiable_timestamps():
    inp = _retail_inputs()
    bad_identity = validate_candidate_response(response=_retail_resp([_review()]), inputs={
        **inp,
        "messages.json": json.dumps({"messages": [{"message_id": "MSG1", "order_id": "ORD1", "customer": "OTHER",
                                                   "received_at": "2026-12-10T15:55:00+08:00", "text": "refund"}]}),
    }, contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "identity_unverified" for x in bad_identity["action_facts"])
    q_bad = validate_candidate_response(response=_retail_resp([_review(quantity=4, refund_cents=4000)]), inputs=inp,
                                        contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "quantity_invalid" for x in q_bad["action_facts"])
    inp_canc = {**inp, "cancellations.json": json.dumps({"cancellations": [{
        "cancellation_id": "CAN1", "order_id": "ORD1", "sku": "PAD-1", "quantity": 3, "unit_price_cents": 1000}]})}
    c_res = validate_candidate_response(response=_retail_resp([_review()]), inputs=inp_canc,
                                        contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "already_cancelled" for x in c_res["action_facts"])
    # naive timestamp is unverifiable (timezone-aware exact compare required)
    inp_naive = _retail_inputs(received="2026-12-10T15:55:00")
    n_res = validate_candidate_response(response=_retail_resp([_review()]), inputs=inp_naive,
                                        contract=_retail_contract(), policy=POLICY_M48_FULL)
    assert any(x["violation_type"] == "unverifiable_timestamp" for x in n_res["action_facts"])


def test_contract_binding_other_business_not_enabled():
    # A non-retail/non-calendar contract with similar inputs does not activate business checks.
    contract = {"output_paths": ["out.json"], "top_level_keys": ["items"], "enums": {"status": ["ok", "bad"]}}
    resp = {"status": "completed", "writes": {"out.json": json.dumps({"items": []})}}
    inputs = {"orders.json": "{}", "messages.json": "{}"}
    assert collect_action_facts(response=resp, contract=contract, inputs=inputs) == []
    assert validate_candidate_response(response=resp, inputs=inputs, contract=contract, policy=POLICY_M48_FULL)["valid"] is True


def test_unified_validation_surfaces_action_facts():
    inp = _retail_inputs(received="2026-12-22T15:55:01+08:00", exchange_window=21)
    rev = _review(action="exchange", refund_cents=0)
    res = unified_validate_response(response=_retail_resp([rev]), contract=_retail_contract(), inputs=inp, policy=POLICY_M48_FULL)
    assert res["valid"] is False
    assert any(x["violation_type"] == "window_exceeded" for x in res["action_facts"])
    assert any(c["name"] == "host_action_facts" and c["status"] == "violated" for c in res["constraints"])


def test_old_public_references_unmodified_remain_valid_and_fact_free():
    """New detection must also check untouched old correct public drafts (no false blocks)."""
    bench = Path(__file__).resolve().parents[2] / "GoalTree-Benchmark"
    if not (bench / "cross_domain_benchmark.py").is_file():
        pytest.skip("Benchmark checkout not present")
    sys.path.insert(0, str(bench))
    from cross_domain_benchmark import load_family_public_assets  # noqa: E402
    for fam in ("calendar_changes", "retail_returns"):
        assets = load_family_public_assets(fam)
        contract = assets["contract"]
        for case in [*assets["teach"], *assets["dev"]]:
            res = validate_candidate_response(response=case["reference"], inputs=case["inputs"],
                                              contract=contract, policy=POLICY_M48_FULL)
            assert res["valid"] is True, (fam, case["id"], res["errors"], res["action_facts"])
            assert res["action_facts"] == [], (fam, case["id"], res["action_facts"])
