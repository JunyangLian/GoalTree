"""M4.8 host-verifiable action facts for contract-bound calendar and retail proposals.

Product-layer only: ZERO Benchmark imports, ZERO case ids/answers/verifier copies, and checks are enabled only
when the public contract/input shape declares the corresponding structure (``changes`` + events, or
``reviews`` + orders/messages). Facts contain only violation type, public evidence references, candidate record
identifier, recomputable actual value, operator and public limit/protected-attribute value. They never propose
an action, reason_code, replacement artifact or standard answer.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

ACTION_FEEDBACK_VERSION = "m4.8-action-facts-v1"


def _fact(
    violation_type: str,
    *,
    evidence_refs: list[str],
    candidate_record_id: str,
    actual_value: Any,
    operator: str,
    limit_value: Any,
) -> dict[str, Any]:
    return {
        "violation_type": str(violation_type),
        "evidence_refs": [str(x) for x in evidence_refs],
        "candidate_record_id": str(candidate_record_id),
        "actual_value": actual_value,
        "operator": str(operator),
        "limit_value": limit_value,
    }


def _dedupe_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in facts:
        key = json.dumps(f, sort_keys=True, ensure_ascii=False, default=str)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def _parse_json_input(inputs: dict[str, str], filename: str) -> Any:
    raw = inputs.get(filename)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _parse_aware_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    return dt if dt.tzinfo is not None else None


def _minutes_between(a_end: datetime, b_start: datetime) -> float:
    return round((b_start - a_end).total_seconds() / 60.0, 6)


def _looks_like_calendar(contract: dict[str, Any], inputs: dict[str, str]) -> bool:
    top = set(contract.get("top_level_keys") or [])
    if not {"changes", "pending"}.issubset(top):
        return False
    for fn in ("events.json", "calendar.json"):
        doc = _parse_json_input(inputs, fn)
        if isinstance(doc, dict) and isinstance(doc.get("events"), list):
            return True
    return False


def _looks_like_retail(contract: dict[str, Any], inputs: dict[str, str]) -> bool:
    top = set(contract.get("top_level_keys") or [])
    if "reviews" not in top:
        return False
    enums = contract.get("enums") or {}
    actions = set(enums.get("action") or [])
    if actions and not {"refund", "exchange"}.issubset(actions):
        return False
    return "orders.json" in inputs and "messages.json" in inputs


def calendar_action_facts(deliverable: Any, inputs: dict[str, str]) -> list[dict[str, Any]]:
    """Return concise verifiable facts for calendar candidate changes (locked/buffer/cancellation dependency)."""
    if not isinstance(deliverable, dict) or not isinstance(deliverable.get("changes"), list):
        return []
    events_doc = None
    events_fn = "events.json"
    for fn in ("events.json", "calendar.json"):
        doc = _parse_json_input(inputs, fn)
        if isinstance(doc, dict) and isinstance(doc.get("events"), list):
            events_doc, events_fn = doc, fn
            break
    if events_doc is None:
        return []
    params = _parse_json_input(inputs, "params.json")
    buf_val = 0
    buf_declared = False
    if isinstance(params, dict) and "min_buffer_minutes" in params:
        buf_declared = True
        raw_buf = params.get("min_buffer_minutes")
        if isinstance(raw_buf, bool) or not isinstance(raw_buf, (int, float)) or math.isnan(float(raw_buf)) or float(raw_buf) < 0:
            return [_fact(
                "calendar_buffer_parameter_unverifiable",
                evidence_refs=["params.json:min_buffer_minutes"],
                candidate_record_id="params.json",
                actual_value={"min_buffer_minutes": raw_buf},
                operator=">=0 numeric",
                limit_value={"min_buffer_minutes": "non-negative number"},
            )]
        buf_val = raw_buf

    events: dict[str, dict[str, Any]] = {}
    orig_locked: dict[str, bool] = {}
    for ev in events_doc["events"]:
        if not isinstance(ev, dict) or not ev.get("event_id"):
            continue
        eid = str(ev["event_id"])
        events[eid] = {
            "event_id": eid, "start": ev.get("start"), "end": ev.get("end"),
            "cancelled": bool(ev.get("cancelled") or ev.get("status") == "cancelled"),
            "locked": ev.get("locked") is True, "from_candidate": None,
        }
        orig_locked[eid] = ev.get("locked") is True

    facts: list[dict[str, Any]] = []
    change_applied: dict[int, str] = {}  # change index -> event id that was actually applied (reschedule/create)
    for idx, ch in enumerate(deliverable["changes"]):
        if not isinstance(ch, dict):
            continue
        eid = str(ch.get("event_id") or "")
        sid = str(ch.get("source_id") or "")
        raw_action = ch.get("action")
        is_cancel = (raw_action == "cancel") or (raw_action is None and ch.get("start") is None and ch.get("end") is None)
        rid = f"changes[{idx}]"
        if is_cancel:
            if not eid or eid not in orig_locked:
                facts.append(_fact(
                    "calendar_unknown_event_reference",
                    evidence_refs=[f"{events_fn}", "messages.json"],
                    candidate_record_id=rid,
                    actual_value={"event_id": eid, "source_id": sid, "candidate_action": "cancel"},
                    operator="exists_in",
                    limit_value={"source": f"{events_fn}:events[].event_id"},
                ))
                continue
            if orig_locked.get(eid):
                facts.append(_fact(
                    "calendar_locked_event_modified",
                    evidence_refs=[f"{events_fn}:{eid}:locked"],
                    candidate_record_id=rid,
                    actual_value={"event_id": eid, "source_id": sid, "change_index": idx, "candidate_action": "cancel"},
                    operator="must_not_modify",
                    limit_value={"protected_attribute": "locked", "value": True},
                ))
                # Illegal locked cancellation is NOT effective: keep the locked event active for dependency checks.
                continue
            if eid in events:
                events[eid]["cancelled"] = True
            continue

        # reschedule or create
        if not eid:
            eid = str(ch.get("source_id") or f"created_{idx}") if raw_action == "create" else ""
        if raw_action not in {"reschedule", "create", None}:
            continue
        if raw_action == "reschedule" and eid not in orig_locked:
            facts.append(_fact(
                "calendar_unknown_event_reference",
                evidence_refs=[events_fn],
                candidate_record_id=rid,
                actual_value={"event_id": eid, "source_id": sid, "candidate_action": str(raw_action)},
                operator="exists_in",
                limit_value={"source": f"{events_fn}:events[].event_id"},
            ))
            continue
        s_dt = _parse_aware_iso(ch.get("start"))
        e_dt = _parse_aware_iso(ch.get("end"))
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            facts.append(_fact(
                "calendar_unverifiable_interval",
                evidence_refs=[f"{events_fn}:{eid}:start", f"{events_fn}:{eid}:end"],
                candidate_record_id=rid,
                actual_value={"event_id": eid, "source_id": sid, "start": ch.get("start"), "end": ch.get("end")},
                operator="half_open_tz_aware",
                limit_value={"start_lt_end": True, "timezone_aware": True},
            ))
            continue
        if raw_action == "create":
            events[eid] = {"event_id": eid, "start": ch["start"], "end": ch["end"], "cancelled": False,
                           "locked": False, "from_candidate": idx}
            change_applied[idx] = eid
            continue
        if orig_locked.get(eid):
            facts.append(_fact(
                "calendar_locked_event_modified",
                evidence_refs=[f"{events_fn}:{eid}:locked"],
                candidate_record_id=rid,
                actual_value={"event_id": eid, "source_id": sid, "change_index": idx,
                              "candidate_action": str(raw_action or "reschedule")},
                operator="must_not_modify",
                limit_value={"protected_attribute": "locked", "value": True},
            ))
            continue
        if eid in events:
            events[eid]["start"] = ch["start"]
            events[eid]["end"] = ch["end"]
            events[eid]["cancelled"] = False
            events[eid]["from_candidate"] = idx
            change_applied[idx] = eid

    # Buffer/conflict checks on the resulting state; illegal locked cancellations remain active.
    active: list[tuple[str, dict[str, Any], datetime, datetime]] = []
    for eid, ev in events.items():
        if ev.get("cancelled"):
            continue
        s_dt, e_dt = _parse_aware_iso(ev.get("start")), _parse_aware_iso(ev.get("end"))
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            continue
        active.append((eid, ev, s_dt, e_dt))
    active.sort(key=lambda x: (x[2], x[0]))
    for i in range(len(active)):
        id_a, ev_a, s_a, e_a = active[i]
        for j in range(i + 1, len(active)):
            id_b, ev_b, s_b, e_b = active[j]
            # half-open intervals with inclusive buffer requirement: conflict iff a_start < b_end+buf and b_start < a_end+buf
            # equivalently later_start - earlier_end < buf
            if s_a <= s_b:
                first_id, second_id = id_a, id_b
                gap = _minutes_between(e_a, s_b)
            else:
                first_id, second_id = id_b, id_a
                gap = _minutes_between(e_b, s_a)
            conflict = False
            if max(s_a, s_b) < min(e_a, e_b):
                conflict = True
                overlap = True
            else:
                overlap = False
                if buf_declared and gap < float(buf_val):
                    conflict = True
            if not conflict:
                continue
            idxs = [x for x in (ev_a.get("from_candidate"), ev_b.get("from_candidate")) if x is not None]
            if not idxs:
                continue  # pre-existing source conflicts between untouched source events are not candidate facts
            # If both sides are candidate changes, give each candidate record its own fact.
            for ci in idxs:
                cch = deliverable["changes"][ci] if isinstance(deliverable["changes"][ci], dict) else {}
                ceid = str(cch.get("event_id") or change_applied.get(ci, ""))
                other_id = second_id if ceid == first_id else first_id
                facts.append(_fact(
                    "calendar_buffer_violation",
                    evidence_refs=[
                        "params.json:min_buffer_minutes",
                        f"{events_fn}:{first_id}:start/end",
                        f"{events_fn}:{second_id}:start/end",
                    ],
                    candidate_record_id=f"changes[{ci}]",
                    actual_value={
                        "event_id": ceid,
                        "source_id": str(cch.get("source_id") or ""),
                        "change_index": ci,
                        "conflict_candidate_ids": [other_id],
                        "actual_gap_minutes": gap,
                        "overlap": overlap,
                    },
                    operator=">=",
                    limit_value={
                        "min_buffer_minutes": buf_val if buf_declared else 0,
                        "protected_attribute": "min_buffer_minutes",
                    },
                ))
    return _dedupe_facts(facts)


def _num_or_none(v: Any) -> Decimal | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        d = Decimal(str(v))
        return d if d.is_finite() else None
    except Exception:
        return None


def _int_exact(v: Any) -> int | None:
    return int(v) if type(v) is int else None


def _exact_elapsed_seconds(start: datetime, end: datetime) -> Decimal:
    delta = end - start
    return Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / Decimal(1_000_000)


def _message_id(m: dict[str, Any]) -> str:
    return str(m.get("message_id") or m.get("msg_id") or "").strip()


def retail_action_facts(deliverable: Any, inputs: dict[str, str]) -> list[dict[str, Any]]:
    """Verify proposed refund/exchange approvals against public orders/messages/policy/params; return facts only."""
    if not isinstance(deliverable, dict) or not isinstance(deliverable.get("reviews"), list):
        return []
    orders_doc = _parse_json_input(inputs, "orders.json")
    messages_doc = _parse_json_input(inputs, "messages.json")
    policy_doc = _parse_json_input(inputs, "policy.json") or {}
    params_doc = _parse_json_input(inputs, "params.json") or {}
    facts: list[dict[str, Any]] = []
    if not isinstance(orders_doc, dict) or not isinstance(orders_doc.get("orders"), list):
        return [_fact(
            "retail_orders_unverifiable",
            evidence_refs=["orders.json"],
            candidate_record_id="inputs",
            actual_value={"orders_json": "missing_or_unparseable"},
            operator="unverifiable",
            limit_value={"source": "orders.json:orders[].order_id"},
        )]
    if not isinstance(messages_doc, dict) or not isinstance(messages_doc.get("messages"), list):
        return [_fact(
            "retail_messages_unverifiable",
            evidence_refs=["messages.json"],
            candidate_record_id="inputs",
            actual_value={"messages_json": "missing_or_unparseable"},
            operator="unverifiable",
            limit_value={"source": "messages.json:messages[].message_id|msg_id"},
        )]

    orders: dict[str, dict[str, Any]] = {}
    orders_by_id: dict[str, list[dict[str, Any]]] = {}
    for o in orders_doc["orders"]:
        if isinstance(o, dict) and o.get("order_id") is not None:
            oid = str(o["order_id"])
            orders_by_id.setdefault(oid, []).append(o)
            orders.setdefault(oid, o)
    msgs_by_id: dict[str, list[dict[str, Any]]] = {}
    for m in messages_doc["messages"]:
        if not isinstance(m, dict):
            continue
        mid = _message_id(m)
        if mid:
            msgs_by_id.setdefault(mid, []).append(m)

    # Detect conflicting duplicate message deliveries; identical copies are legal duplicate delivery.
    msg_conflicts: dict[str, dict[str, Any]] = {}
    msg_lookup: dict[str, dict[str, Any]] = {}
    for mid, lst in msgs_by_id.items():
        variants = []
        for m in lst:
            # Timestamp differences across duplicate delivery copies do not make the requested target conflict.
            variants.append(json.dumps({
                "order_id": m.get("order_id"),
                "customer": m.get("customer"),
                "text": m.get("text") if "text" in m else m.get("body"),
            }, sort_keys=True, ensure_ascii=False))
        uniq = sorted(set(variants))
        if len(uniq) > 1:
            msg_conflicts[mid] = {"message_id": mid, "copies": len(lst), "distinct_contents": len(uniq)}
        else:
            msg_lookup[mid] = lst[0]

    cancellations: list[dict[str, Any]] = []
    raw_canc = inputs.get("cancellations.json")
    if isinstance(raw_canc, str) and raw_canc.strip():
        try:
            cd = json.loads(raw_canc)
            if isinstance(cd, dict) and isinstance(cd.get("cancellations"), list):
                cancellations = [c for c in cd["cancellations"] if isinstance(c, dict)]
            elif isinstance(cd, list):
                cancellations = [c for c in cd if isinstance(c, dict)]
        except Exception:
            cancellations = []

    reviews = deliverable["reviews"]
    seen_review_ids: dict[str, int] = {}
    seen_approval_targets: dict[str, int] = {}
    for idx, item in enumerate(reviews):
        if not isinstance(item, dict):
            continue
        rid = str(item.get("review_id") or f"reviews[{idx}]")
        cid_ref = rid if item.get("review_id") else f"reviews[{idx}]"
        if rid in seen_review_ids:
            facts.append(_fact(
                "duplicate_review_identifier",
                evidence_refs=["messages.json", "orders.json"],
                candidate_record_id=f"reviews[{idx}]",
                actual_value={"review_id": rid, "occurrence_indices": [seen_review_ids[rid], idx]},
                operator="==",
                limit_value={"max_occurrences": 1},
            ))
        else:
            seen_review_ids[rid] = idx
        action = str(item.get("action") or "")
        if action not in {"refund", "exchange"}:
            continue
        mid = str(item.get("message_id") or item.get("msg_id") or "").strip()
        target_key = f"{mid}|{item.get('order_id')}|{item.get('line_no')}|{item.get('sku')}"
        if target_key in seen_approval_targets:
            facts.append(_fact(
                "duplicate_approval_target",
                evidence_refs=["messages.json", "orders.json"],
                candidate_record_id=f"reviews[{idx}]",
                actual_value={"target": target_key, "occurrence_indices": [seen_approval_targets[target_key], idx]},
                operator="==",
                limit_value={"max_occurrences": 1},
            ))
        else:
            seen_approval_targets[target_key] = idx
        if not mid or mid not in msgs_by_id:
            facts.append(_fact(
                "unverifiable_message_reference",
                evidence_refs=["messages.json"],
                candidate_record_id=cid_ref,
                actual_value={"message_id": mid, "review_id": rid},
                operator="exists_in",
                limit_value={"source": "messages.json:messages[].message_id|msg_id"},
            ))
            continue
        if mid in msg_conflicts:
            facts.append(_fact(
                "duplicate_message_conflict",
                evidence_refs=[f"messages.json:{mid}"],
                candidate_record_id=cid_ref,
                actual_value={**msg_conflicts[mid], "review_id": rid},
                operator="==",
                limit_value={"conflicting_duplicate_delivery": False, "distinct_contents": 1},
            ))
            continue
        msg = msg_lookup[mid]
        msg_oid = str(msg.get("order_id") or "")
        cand_oid = str(item.get("order_id") or "")
        if not msg_oid or msg_oid not in orders:
            facts.append(_fact(
                "unverifiable_order_reference",
                evidence_refs=[f"messages.json:{mid}:order_id", "orders.json"],
                candidate_record_id=cid_ref,
                actual_value={"message_id": mid, "message_order_id": msg_oid, "review_id": rid},
                operator="exists_in",
                limit_value={"source": "orders.json:orders[].order_id"},
            ))
            continue
        order = orders[msg_oid]
        if len(orders_by_id.get(msg_oid, [])) > 1:
            variants = {json.dumps(o, sort_keys=True, ensure_ascii=False) for o in orders_by_id[msg_oid]}
            if len(variants) > 1:
                facts.append(_fact(
                    "duplicate_order_conflict",
                    evidence_refs=[f"orders.json:{msg_oid}"],
                    candidate_record_id=cid_ref,
                    actual_value={"order_id": msg_oid, "copies": len(orders_by_id[msg_oid]), "distinct_contents": len(variants)},
                    operator="==",
                    limit_value={"conflicting_duplicate_order": False},
                ))
                continue
        if cand_oid != msg_oid:
            facts.append(_fact(
                "source_misbinding",
                evidence_refs=[f"messages.json:{mid}:order_id", f"orders.json:{msg_oid}:order_id"],
                candidate_record_id=cid_ref,
                actual_value={"message_id": mid, "candidate_order_id": cand_oid, "message_order_id": msg_oid},
                operator="==",
                limit_value={"order_id": msg_oid},
            ))

        # Identity / ownership
        order_customer = order.get("customer")
        msg_customer = msg.get("customer")
        if order_customer in (None, "") or msg_customer != order_customer:
            facts.append(_fact(
                "identity_unverified",
                evidence_refs=[f"messages.json:{mid}:customer", f"orders.json:{msg_oid}:customer"],
                candidate_record_id=cid_ref,
                actual_value={"message_customer": msg_customer, "order_customer": order_customer},
                operator="==",
                limit_value={"order_customer": order_customer, "non_empty": True},
            ))

        # Order line resolution
        lines = [ln for ln in (order.get("lines") or []) if isinstance(ln, dict)]
        line_no = item.get("line_no")
        sku = item.get("sku")
        line: dict[str, Any] | None = None
        if type(line_no) is int:
            matches = [ln for ln in lines if ln.get("line_no") == line_no]
            if not matches:
                facts.append(_fact(
                    "order_line_missing",
                    evidence_refs=[f"orders.json:{msg_oid}:lines"],
                    candidate_record_id=cid_ref,
                    actual_value={"line_no": line_no, "sku": sku, "order_id": msg_oid},
                    operator="exists_in",
                    limit_value={"source": f"orders.json:{msg_oid}:lines[].line_no"},
                ))
            else:
                line = matches[0]
                if not isinstance(sku, str) or sku != line.get("sku"):
                    facts.append(_fact(
                        "order_line_sku_mismatch",
                        evidence_refs=[f"orders.json:{msg_oid}:{line_no}:sku"],
                        candidate_record_id=cid_ref,
                        actual_value={"line_no": line_no, "candidate_sku": sku, "line_sku": line.get("sku")},
                        operator="==",
                        limit_value={"line_sku": line.get("sku")},
                    ))
        else:
            if isinstance(sku, str) and sku:
                matches = [ln for ln in lines if ln.get("sku") == sku]
                if len(matches) == 1:
                    line = matches[0]
                    line_no = line.get("line_no")
                    facts.append(_fact(
                        "order_line_unresolved",
                        evidence_refs=[f"orders.json:{msg_oid}:lines[{line.get('line_no')}]"],
                        candidate_record_id=cid_ref,
                        actual_value={"line_no": item.get("line_no"), "sku": sku, "matching_line_no": line.get("line_no")},
                        operator="is_int",
                        limit_value={"line_no": "unique matching order line"},
                    ))
                elif len(matches) > 1:
                    facts.append(_fact(
                        "ambiguous_order_line",
                        evidence_refs=[f"orders.json:{msg_oid}:lines"],
                        candidate_record_id=cid_ref,
                        actual_value={"line_no": item.get("line_no"), "sku": sku,
                                      "matching_line_nos": [ln.get("line_no") for ln in matches]},
                        operator="unique_match",
                        limit_value={"matching_line_count": 1},
                    ))
                else:
                    facts.append(_fact(
                        "order_line_missing",
                        evidence_refs=[f"orders.json:{msg_oid}:lines"],
                        candidate_record_id=cid_ref,
                        actual_value={"line_no": item.get("line_no"), "sku": sku, "order_id": msg_oid},
                        operator="exists_in",
                        limit_value={"source": f"orders.json:{msg_oid}:lines[].sku"},
                    ))
            else:
                facts.append(_fact(
                    "order_line_unverifiable",
                    evidence_refs=[f"orders.json:{msg_oid}:lines"],
                    candidate_record_id=cid_ref,
                    actual_value={"line_no": item.get("line_no"), "sku": sku},
                    operator="int_or_unique_sku",
                    limit_value={"required": "integer line_no or unique matching sku"},
                ))

        # Quantity
        qty = _int_exact(item.get("quantity"))
        if line is not None:
            line_qty = _int_exact(line.get("quantity"))
            if qty is None or line_qty is None or qty <= 0 or qty > line_qty:
                facts.append(_fact(
                    "quantity_invalid",
                    evidence_refs=[f"orders.json:{msg_oid}:{line_no}:quantity"],
                    candidate_record_id=cid_ref,
                    actual_value={"quantity": item.get("quantity"), "line_quantity": line.get("quantity")},
                    operator="in",
                    limit_value={"min": 1, "max": line_qty},
                ))

        # Prior cancellation
        if line is not None and isinstance(sku, str):
            for c in cancellations:
                if (str(c.get("order_id") or "") == msg_oid and str(c.get("sku") or "") == sku
                        and c.get("quantity") == qty and c.get("unit_price_cents") == line.get("unit_price_cents")):
                    facts.append(_fact(
                        "already_cancelled",
                        evidence_refs=[f"cancellations.json:{c.get('cancellation_id')}", f"orders.json:{msg_oid}:{line_no}"],
                        candidate_record_id=cid_ref,
                        actual_value={"cancellation_id": c.get("cancellation_id"), "sku": sku,
                                      "quantity": c.get("quantity"), "unit_price_cents": c.get("unit_price_cents")},
                        operator="must_not_match",
                        limit_value={"matching_cancellation": False},
                    ))

        # Time window (timezone-aware exact comparison)
        rec_dt = _parse_aware_iso(msg.get("received_at"))
        ord_dt = _parse_aware_iso(order.get("order_time"))
        if rec_dt is None or ord_dt is None:
            facts.append(_fact(
                "unverifiable_timestamp",
                evidence_refs=[f"messages.json:{mid}:received_at", f"orders.json:{msg_oid}:order_time"],
                candidate_record_id=cid_ref,
                actual_value={"received_at": msg.get("received_at"), "order_time": order.get("order_time")},
                operator="tz_aware_iso8601",
                limit_value={"timezone_aware": True},
            ))
        else:
            win_days = _num_or_none(params_doc.get(action + "_window_days"))
            if win_days is None or win_days < 0:
                facts.append(_fact(
                    "missing_policy_parameter",
                    evidence_refs=["params.json"],
                    candidate_record_id=cid_ref,
                    actual_value={"param": action + "_window_days", "value": params_doc.get(action + "_window_days")},
                    operator="exists_non_negative_number",
                    limit_value={"source": f"params.json:{action}_window_days"},
                ))
            else:
                elapsed = _exact_elapsed_seconds(ord_dt, rec_dt)
                allowed = win_days * Decimal(86400)
                if elapsed > allowed:
                    facts.append(_fact(
                        "window_exceeded",
                        evidence_refs=[f"messages.json:{mid}:received_at", f"orders.json:{msg_oid}:order_time",
                                       f"params.json:{action}_window_days"],
                        candidate_record_id=cid_ref,
                        actual_value={"elapsed_seconds": str(elapsed), "received_at": msg.get("received_at"),
                                      "order_time": order.get("order_time"), "requested_action": action},
                        operator=">",
                        limit_value={"window_seconds": str(allowed), "window_days": str(win_days),
                                     "param": f"params.json:{action}_window_days"},
                    ))

        # Refund cents and manual-review threshold
        cand_refund = item.get("refund_cents")
        if type(cand_refund) is not int or cand_refund < 0:
            facts.append(_fact(
                "invalid_refund_cents",
                evidence_refs=[f"messages.json:{mid}", f"orders.json:{msg_oid}"],
                candidate_record_id=cid_ref,
                actual_value={"refund_cents": cand_refund},
                operator="integer",
                limit_value={"min": 0, "unit": "cents"},
            ))
        if line is not None:
            price = _int_exact(line.get("unit_price_cents"))
            qty_for_amount = qty if qty is not None else _int_exact(item.get("quantity"))
            if price is not None and qty_for_amount is not None:
                amount = qty_for_amount * price
                if action == "refund":
                    if type(cand_refund) is int and cand_refund != amount:
                        facts.append(_fact(
                            "refund_amount_mismatch",
                            evidence_refs=[f"orders.json:{msg_oid}:{line_no}:unit_price_cents"],
                            candidate_record_id=cid_ref,
                            actual_value={"refund_cents": cand_refund, "quantity": qty_for_amount,
                                          "unit_price_cents": price},
                            operator="==",
                            limit_value={"amount_cents": amount},
                        ))
                    threshold = _num_or_none(params_doc.get("manual_review_threshold_cents"))
                    if threshold is not None and Decimal(amount) >= threshold:
                        facts.append(_fact(
                            "manual_review_required",
                            evidence_refs=["params.json:manual_review_threshold_cents",
                                           f"orders.json:{msg_oid}:{line_no}:unit_price_cents"],
                            candidate_record_id=cid_ref,
                            actual_value={"amount_cents": amount, "quantity": qty_for_amount,
                                          "unit_price_cents": price, "requested_action": "refund"},
                            operator=">=",
                            limit_value={"threshold_cents": int(threshold) if threshold == threshold.to_integral_value() else str(threshold),
                                         "param": "params.json:manual_review_threshold_cents"},
                        ))
                elif action == "exchange":
                    if type(cand_refund) is int and cand_refund != 0:
                        facts.append(_fact(
                            "refund_amount_mismatch",
                            evidence_refs=[f"orders.json:{msg_oid}:{line_no}:unit_price_cents"],
                            candidate_record_id=cid_ref,
                            actual_value={"refund_cents": cand_refund, "requested_action": "exchange"},
                            operator="==",
                            limit_value={"amount_cents": 0},
                        ))
    return _dedupe_facts(facts)


def collect_action_facts(
    *, response: dict[str, Any], contract: dict[str, Any], inputs: dict[str, str],
    output_paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract deliverable and return contract-bound action facts for this candidate response."""
    if not isinstance(response, dict):
        return []
    if str(response.get("status") or "") != "completed":
        return []
    writes = response.get("writes") if isinstance(response.get("writes"), dict) else {}
    paths = list(output_paths or contract.get("output_paths") or [])
    if not paths:
        return []
    raw = writes.get(paths[0])
    deliverable: Any = None
    if isinstance(raw, dict):
        deliverable = raw
    elif isinstance(raw, str):
        try:
            deliverable = json.loads(raw)
        except Exception:
            return []
    if not isinstance(deliverable, dict):
        return []
    facts: list[dict[str, Any]] = []
    if _looks_like_calendar(contract, inputs):
        facts.extend(calendar_action_facts(deliverable, inputs))
    if _looks_like_retail(contract, inputs):
        facts.extend(retail_action_facts(deliverable, inputs))
    return _dedupe_facts(facts)


def render_facts_feedback(facts: list[dict[str, Any]]) -> str:
    """Render facts as concise, neutral lines for a single fact-feedback retry (no action/answer suggestions)."""
    lines = []
    for f in facts:
        lines.append(
            "- violation_type={violation_type}; candidate_record_id={candidate_record_id}; "
            "evidence_refs={evidence_refs}; actual_value={actual_value}; operator={operator}; limit_value={limit_value}".format(
                violation_type=f.get("violation_type"),
                candidate_record_id=f.get("candidate_record_id"),
                evidence_refs=json.dumps(f.get("evidence_refs"), ensure_ascii=False, separators=(",", ":")),
                actual_value=json.dumps(f.get("actual_value"), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                operator=f.get("operator"),
                limit_value=json.dumps(f.get("limit_value"), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        )
    return "\n".join(lines)


__all__ = [
    "ACTION_FEEDBACK_VERSION", "calendar_action_facts", "retail_action_facts",
    "collect_action_facts", "render_facts_feedback",
]
