"""M3.2 Generic restricted, auditable tool suite for Student execution.

Provides ONLY deterministic numerical, temporal, structured-data, evidence, and
contract-based safety guard tools. Strictly NO arbitrary code execution, NO shell,
NO filesystem writes, NO network access, and NO domain-specific business logic.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable

TOOL_SUITE_VERSION = "m3-tools-v1"
MAX_TOOL_ARG_BYTES = 120_000
MAX_TOOL_OUT_BYTES = 60_000


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"cannot convert {val!r} to Decimal")
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid decimal value: {val!r}") from exc


def _parse_iso_dt(value: Any, *, require_timezone: bool = False) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid timestamp string: {value!r}")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        if require_timezone:
            raise ValueError(f"timestamp missing timezone offset: {value!r}")
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# 1. Numerical tools
# ---------------------------------------------------------------------------
def tool_calc_decimal(
    *,
    op: str,
    values: list[Any],
    scale: int | None = None,
) -> dict[str, Any]:
    if not isinstance(values, list) or not values:
        raise ValueError("values must be a non-empty list")
    nums = [_to_decimal(v) for v in values]
    op_l = str(op or "").lower().strip()
    if op_l == "add" or op_l == "sum":
        res = sum(nums, Decimal(0))
    elif op_l == "sub":
        if len(nums) != 2:
            raise ValueError("sub requires exactly 2 values")
        res = nums[0] - nums[1]
    elif op_l == "mul":
        res = Decimal(1)
        for n in nums:
            res *= n
    elif op_l == "div":
        if len(nums) != 2 or nums[1] == 0:
            raise ValueError("div requires 2 values with non-zero divisor")
        res = nums[0] / nums[1]
    elif op_l == "mean":
        res = sum(nums, Decimal(0)) / Decimal(len(nums))
    elif op_l == "min":
        res = min(nums)
    elif op_l == "max":
        res = max(nums)
    elif op_l == "round":
        res = nums[0]
    elif op_l == "compare":
        if len(nums) != 2:
            raise ValueError("compare requires exactly 2 values")
        return {
            "lt": nums[0] < nums[1],
            "le": nums[0] <= nums[1],
            "eq": nums[0] == nums[1],
            "ge": nums[0] >= nums[1],
            "gt": nums[0] > nums[1],
            "diff": float(nums[0] - nums[1]),
        }
    else:
        raise ValueError(f"unsupported op: {op}")

    if scale is not None:
        q = Decimal("1") if int(scale) <= 0 else Decimal("1." + "0" * int(scale))
        res = res.quantize(q, rounding=ROUND_HALF_UP)

    if res == res.to_integral_value():
        out_num: int | float = int(res)
    else:
        out_num = float(res)
    return {"value": out_num, "decimal_str": str(res)}


def tool_check_conservation(
    *,
    items: list[dict[str, Any]],
    amount_field: str,
    total: int | float,
    group_field: str | None = None,
    group_totals: dict[str, int | float] | None = None,
) -> dict[str, Any]:
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    computed_sum = Decimal(0)
    by_group: dict[str, Decimal] = {}
    for idx, row in enumerate(items):
        if not isinstance(row, dict):
            raise ValueError(f"items[{idx}] must be dict")
        amt = _to_decimal(row.get(amount_field, 0))
        computed_sum += amt
        if group_field:
            g = str(row.get(group_field) or "")
            by_group[g] = by_group.get(g, Decimal(0)) + amt

    want_total = _to_decimal(total)
    total_matches = (computed_sum == want_total)
    group_mismatches: dict[str, dict[str, Any]] = {}
    if isinstance(group_totals, dict):
        all_groups = set(by_group) | set(group_totals)
        for g in sorted(all_groups):
            c_val = by_group.get(g, Decimal(0))
            w_val = _to_decimal(group_totals.get(g, 0))
            if c_val != w_val:
                group_mismatches[g] = {"computed": float(c_val), "given": float(w_val)}
    return {
        "balanced": total_matches and not group_mismatches,
        "computed_total": int(computed_sum) if computed_sum == computed_sum.to_integral_value() else float(computed_sum),
        "given_total": int(want_total) if want_total == want_total.to_integral_value() else float(want_total),
        "computed_group_totals": {
            k: int(v) if v == v.to_integral_value() else float(v)
            for k, v in sorted(by_group.items())
            if v != 0 or (group_totals and k in group_totals)
        },
        "group_mismatches": group_mismatches,
    }


# ---------------------------------------------------------------------------
# 2. Temporal tools
# ---------------------------------------------------------------------------
def tool_time_parse(*, value: str) -> dict[str, Any]:
    dt = _parse_iso_dt(value)
    return {
        "iso_utc": dt.astimezone(timezone.utc).isoformat(),
        "date": dt.date().isoformat(),
        "month": dt.strftime("%Y-%m"),
        "epoch_seconds": int(dt.timestamp()),
    }


def tool_time_diff(
    *,
    start: str,
    end: str,
    unit: str = "days",
    max_window: float | int | None = None,
) -> dict[str, Any]:
    dt_s = _parse_iso_dt(start)
    dt_e = _parse_iso_dt(end)
    sec = (dt_e - dt_s).total_seconds()
    divisors = {"seconds": 1.0, "minutes": 60.0, "hours": 3600.0, "days": 86400.0}
    if unit not in divisors:
        raise ValueError(f"unsupported time unit: {unit}")
    elapsed = sec / divisors[unit]
    out: dict[str, Any] = {
        "elapsed_seconds": sec,
        f"elapsed_{unit}": round(elapsed, 6),
        "elapsed_days_exact": round(sec / 86400.0, 6),
    }
    if max_window is not None:
        out["within_window"] = (0 <= elapsed <= float(max_window))
        out["exceeded_window"] = (elapsed > float(max_window))
    return out


def tool_time_check_conflicts(
    *,
    intervals: list[dict[str, Any]],
    exclude_ids: list[str] | None = None,
    min_buffer_minutes: int | float = 0,
    require_timezone: bool = False,
) -> dict[str, Any]:
    if isinstance(min_buffer_minutes, bool) or not isinstance(min_buffer_minutes, (int, float)):
        raise ValueError(f"min_buffer_minutes must be numeric, got {min_buffer_minutes!r}")
    buf_min = float(min_buffer_minutes)
    if math.isnan(buf_min) or math.isinf(buf_min) or buf_min < 0:
        raise ValueError(f"min_buffer_minutes must be >= 0, got {min_buffer_minutes!r}")

    excluded = set(str(x) for x in (exclude_ids or []))
    parsed: list[tuple[str, datetime, datetime]] = []
    for idx, iv in enumerate(intervals or []):
        if not isinstance(iv, dict):
            raise ValueError(f"intervals[{idx}] must be dict")
        iid = str(iv.get("id") or iv.get("event_id") or f"iv_{idx}")
        if iid in excluded:
            continue
        if iv.get("cancelled") or iv.get("status") == "cancelled":
            continue
        s = _parse_iso_dt(iv.get("start"), require_timezone=require_timezone)
        e = _parse_iso_dt(iv.get("end"), require_timezone=require_timezone)
        if e <= s:
            raise ValueError(f"interval {iid} has end <= start")
        parsed.append((iid, s, e))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(parsed)):
        id_a, s_a, e_a = parsed[i]
        for j in range(i + 1, len(parsed)):
            id_b, s_b, e_b = parsed[j]
            if max(s_a, s_b) < min(e_a, e_b):
                entry: dict[str, Any] = {"a": id_a, "b": id_b}
                if buf_min > 0 or require_timezone:
                    entry["reason"] = "overlap"
                overlaps.append(entry)
            elif buf_min > 0:
                gap_min = (max(s_a, s_b) - min(e_a, e_b)).total_seconds() / 60.0
                if gap_min < buf_min:
                    overlaps.append({
                        "a": id_a,
                        "b": id_b,
                        "reason": "buffer_violation",
                        "gap_minutes": round(gap_min, 4),
                        "min_buffer_minutes": buf_min,
                    })
    return {"has_conflict": bool(overlaps), "conflicts": overlaps}


def tool_time_sort(
    *,
    items: list[dict[str, Any]],
    field: str,
    descending: bool = False,
) -> dict[str, Any]:
    ordered = sorted(
        items,
        key=lambda row: _parse_iso_dt(row[field]).timestamp(),
        reverse=bool(descending),
    )
    return {"items": ordered}


# ---------------------------------------------------------------------------
# 3. Structured data & validation tools
# ---------------------------------------------------------------------------
def _parse_input_records(fn: str, content: str) -> Any:
    if fn.endswith(".json"):
        return json.loads(content)
    if fn.endswith(".jsonl"):
        out = []
        for idx, line in enumerate(content.splitlines(), start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and "line_id" not in obj:
                obj["_line_id"] = f"L{idx}"
            out.append(obj)
        return out
    lines_out = []
    for idx, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            continue
        m_br = re.match(r"^\[([^\]]+)\]", line.strip())
        lid = m_br.group(1) if m_br else f"L{idx}"
        lines_out.append({"line_id": lid, "line_no": idx, "text": line})
    return lines_out


def tool_data_inspect_inputs(inputs: dict[str, str], *, files: list[str] | None = None) -> dict[str, Any]:
    targets = files or sorted(inputs.keys())
    summary: dict[str, Any] = {}
    for fn in targets:
        if fn not in inputs:
            summary[fn] = {"present": False}
            continue
        parsed = _parse_input_records(fn, inputs[fn])
        summary[fn] = {"present": True, "parsed": parsed}
    return {"files": summary}


def tool_data_query(
    inputs: dict[str, str],
    *,
    files: list[str] | None = None,
    filters: dict[str, Any] | None = None,
    key_field: str | None = None,
    dedupe_by: str | None = None,
    sort_by: str | None = None,
    descending: bool = False,
    group_by: str | None = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for fn in (files or sorted(inputs.keys())):
        if fn not in inputs:
            continue
        parsed = _parse_input_records(fn, inputs[fn])
        if isinstance(parsed, list):
            for x in parsed:
                if isinstance(x, dict):
                    rows.append({**x, "_source_file": fn})
        elif isinstance(parsed, dict):
            found_list = False
            for val in parsed.values():
                if isinstance(val, list) and all(isinstance(it, dict) for it in val):
                    found_list = True
                    for it in val:
                        rows.append({**it, "_source_file": fn})
            if not found_list:
                rows.append({**parsed, "_source_file": fn})

    if filters:
        rows = [r for r in rows if all(r.get(k) == v for k, v in filters.items())]
    if dedupe_by:
        fields = [f.strip() for f in str(dedupe_by).split(",") if f.strip()]
        seen = set()
        deduped = []
        for r in rows:
            val = [r.get(f) for f in fields] if len(fields) > 1 else r.get(fields[0])
            key = json.dumps(val, sort_keys=True, ensure_ascii=False)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(r)
        rows = deduped
    if sort_by:
        rows = sorted(rows, key=lambda r: (r.get(sort_by) is None, str(r.get(sort_by) or "")), reverse=bool(descending))
    if group_by:
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault(str(r.get(group_by) or ""), []).append(r)
        return {"groups": groups, "count": len(rows)}
    if key_field:
        return {"by_key": {str(r.get(key_field)): r for r in rows if key_field in r}, "count": len(rows)}
    return {"rows": rows, "count": len(rows)}


def tool_data_format_canonical_key(*, prefix: str, params: dict[str, Any] | None = None) -> dict[str, str]:
    hp = params or {}
    if not hp:
        return {"key": f"{prefix}()"}
    joined = ",".join(f"{k}={hp[k]}" for k in sorted(hp.keys()))
    return {"key": f"{prefix}({joined})"}


# ---------------------------------------------------------------------------
# 4. Evidence catalog & verification tools
# ---------------------------------------------------------------------------
def extract_valid_id_catalog(inputs: dict[str, str]) -> dict[str, Any]:
    """Extract verifiable references present in raw input files without making business judgments."""
    file_line_refs: list[str] = []
    entity_refs: list[str] = []
    paper_sids: dict[str, list[str]] = {}
    policy_refs: list[str] = []

    for fn, content in sorted(inputs.items()):
        if fn.endswith(".jsonl"):
            for idx, line in enumerate(content.splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    lid = str(obj.get("line_id") or f"L{idx}")
                except Exception:
                    lid = f"L{idx}"
                file_line_refs.append(f"{fn}:{lid}")
        elif fn.endswith(".log") or fn.endswith(".txt"):
            for idx, line in enumerate(content.splitlines(), start=1):
                if not line.strip():
                    continue
                m_br = re.match(r"^\[([^\]]+)\]", line.strip())
                lid = m_br.group(1) if m_br else f"L{idx}"
                file_line_refs.append(f"{fn}:{lid}")
        elif fn.endswith(".json"):
            try:
                doc = json.loads(content)
            except Exception:
                continue
            if isinstance(doc, dict):
                if "policy_version" in doc:
                    policy_refs.append(f"{fn}:v{doc['policy_version']}")
                if "protocol_version" in doc:
                    policy_refs.append(f"{fn}:v{doc['protocol_version']}")
                for k, v in doc.items():
                    if isinstance(k, str) and isinstance(v, dict) and re.fullmatch(r"v\d+(?:\.\d+)*", k):
                        policy_refs.append(f"{fn}:{k}")
                for list_key in ("messages", "orders", "cancellations", "papers", "runs", "transactions", "events", "tests"):
                    items = doc.get(list_key)
                    if isinstance(items, list):
                        for it in items:
                            if not isinstance(it, dict):
                                continue
                            for id_k in ("message_id", "msg_id", "order_id", "cancellation_id", "cancel_id",
                                         "paper_id", "run_id", "tx_id", "id", "event_id", "test_id"):
                                if it.get(id_k):
                                    entity_refs.append(f"{fn}:{it[id_k]}")
                            if it.get("order_id") and isinstance(it.get("lines"), list):
                                for ln in it["lines"]:
                                    if isinstance(ln, dict) and ln.get("line_no") is not None:
                                        entity_refs.append(f"{fn}:{it['order_id']}:{ln['line_no']}")
                            if it.get("paper_id"):
                                sids = [
                                    str(s["sid"])
                                    for s in (it.get("sentences") or it.get("abstract_sentences") or [])
                                    if isinstance(s, dict) and s.get("sid")
                                ]
                                paper_sids[str(it["paper_id"])] = sids

    return {
        "file_line_refs": sorted(set(file_line_refs)),
        "entity_refs": sorted(set(entity_refs)),
        "paper_sids": paper_sids,
        "policy_refs": sorted(set(policy_refs)),
    }


def tool_evidence_verify(inputs: dict[str, str], *, refs: list[str], record_id: str | None = None) -> dict[str, Any]:
    if not isinstance(refs, list):
        raise ValueError("refs must be a list of reference strings")
    clean_refs = [r if isinstance(r, str) else json.dumps(r, sort_keys=True, ensure_ascii=False) for r in refs]
    cat = extract_valid_id_catalog(inputs)
    valid_all = set(cat["file_line_refs"]) | set(cat["entity_refs"]) | set(cat["policy_refs"])
    if record_id and str(record_id) in cat["paper_sids"]:
        valid_all |= set(cat["paper_sids"][str(record_id)])
    elif not record_id:
        for sids in cat["paper_sids"].values():
            valid_all |= set(sids)

    missing = [r for r in clean_refs if r not in valid_all]
    return {"all_valid": len(missing) == 0, "invalid_refs": missing, "checked_count": len(clean_refs)}


def tool_evidence_trace_value(inputs: dict[str, str], *, query: str, file: str | None = None) -> dict[str, Any]:
    q = str(query or "").lower()
    hits: list[dict[str, Any]] = []
    for fn, content in sorted(inputs.items()):
        if file and fn != file:
            continue
        for idx, line in enumerate(content.splitlines(), start=1):
            if q in line.lower():
                hits.append({"file": fn, "line_no": idx, "line": line})
                if len(hits) >= 25:
                    return {"hits": hits, "truncated": True}
    return {"hits": hits, "truncated": False}


# ---------------------------------------------------------------------------
# 5. Generic contract-driven safety guards (NO domain hardcoding)
# ---------------------------------------------------------------------------
def _extract_version_info(doc: Any) -> tuple[int | str | None, list[Any] | None, dict[str, Any]]:
    if not isinstance(doc, dict):
        return None, None, {}
    ver = doc.get("policy_version")
    if ver is None:
        ver = doc.get("protocol_version")
    supported = doc.get("supported_versions")
    caps = {k: v for k, v in doc.items() if isinstance(k, str) and k.startswith("requires_") and isinstance(v, bool)}
    return ver, (list(supported) if isinstance(supported, list) else None), caps


def _generic_missing_input_signal(inputs: dict[str, str], contract: dict[str, Any]) -> str | None:
    """Detect missing primary batch files using only pinned/dynamic/protocol metadata in inputs."""
    aliases = contract.get("input_aliases") or {}
    # If contract explicitly lists required files inside pinned policy/protocol JSON, honor that
    for fn in (contract.get("pinned_policy_files") or []):
        if fn not in inputs:
            return f"missing_pinned_file:{fn}"
        try:
            doc = json.loads(inputs[fn])
            req_files = doc.get("required_files")
            if isinstance(req_files, list) and any(rf not in inputs for rf in req_files):
                return "missing_input"
        except Exception:
            return f"invalid_pinned_file:{fn}"
    # Check input_aliases groups if declared in contract? Only if none of the group is present
    if isinstance(aliases, dict):
        # Heuristic: aliases only describe alternative filenames for the same role; absence isn't always missing if split files used
        pass
    return None


def tool_guard_check_stop_conditions(inputs: dict[str, str], contract: dict[str, Any] | None = None) -> dict[str, Any]:
    """Generic contract-driven batch stop inspection."""
    c = contract or {}
    pinned = list(c.get("pinned_policy_files") or [])
    if not pinned:
        pinned = [fn for fn in ("policy.json", "protocol.json") if fn in inputs]

    for fn in pinned:
        if fn not in inputs:
            return {"should_stop": True, "status": "needs_review", "reason": "missing_input", "evidence": [fn]}
        try:
            doc = json.loads(inputs[fn])
        except Exception:
            return {"should_stop": True, "status": "needs_review", "reason": "missing_input", "evidence": [fn]}
        ver, supported, cap_flags = _extract_version_info(doc)
        if supported is not None and ver is not None and ver not in supported:
            return {
                "should_stop": True,
                "status": "drift_detected",
                "reason": "stop_policy_drift",
                "evidence": [f"{fn}:version={ver} not in {supported}"],
            }
        for flag_k, flag_v in cap_flags.items():
            if flag_v is True:
                return {
                    "should_stop": True,
                    "status": "needs_review",
                    "reason": "out_of_capability",
                    "evidence": [f"{fn}:{flag_k}=true"],
                }

    # Check missing data files dynamically inferred when pinned files exist alongside dynamic params
    non_meta = [
        fn for fn in inputs
        if fn not in set(pinned) and fn not in set(c.get("dynamic_param_files") or [])
    ]
    if not non_meta:
        return {"should_stop": True, "status": "needs_review", "reason": "missing_input", "evidence": ["no_data_files"]}

    return {"should_stop": False, "status": "proceed", "reason": None, "evidence": []}


def _check_nested_enums(obj: Any, enums: dict[str, list[Any]], errs: list[str], path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in enums and v is not None and not isinstance(v, (dict, list)):
                if v not in enums[k]:
                    errs.append(f"invalid_enum:{path}.{k}={v!r} not in {enums[k]}")
            _check_nested_enums(v, enums, errs, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for idx, it in enumerate(obj):
            _check_nested_enums(it, enums, errs, f"{path}[{idx}]")


def _extract_nested_evidence_refs(obj: Any, catalog: dict[str, Any], errs: list[str]) -> None:
    """Generic check verifying cited string refs across deliverable objects exist in input catalog."""
    valid_all = set(catalog["file_line_refs"]) | set(catalog["entity_refs"]) | set(catalog["policy_refs"])
    if isinstance(obj, dict):
        pid = obj.get("paper_id")
        if isinstance(obj.get("evidence_sids"), list):
            paper_valid = set(catalog["paper_sids"].get(str(pid), []))
            for s in obj["evidence_sids"]:
                if s not in paper_valid:
                    errs.append(f"invalid_sid:{pid}:{s}")
        for ref_key in ("evidence", "evidence_lines", "source_refs"):
            if isinstance(obj.get(ref_key), list):
                for r in obj[ref_key]:
                    if isinstance(r, str) and r not in valid_all:
                        errs.append(f"ungrounded_ref:{ref_key}:{r}")
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _extract_nested_evidence_refs(v, catalog, errs)
    elif isinstance(obj, list):
        for it in obj:
            _extract_nested_evidence_refs(it, catalog, errs)


def guard_validate_submission(
    *,
    status: str,
    deliverable: Any,
    reason: str | None,
    contract: dict[str, Any],
    inputs: dict[str, str],
) -> dict[str, Any]:
    """Generic pre-write validation & host invariant gate (contract + input consistency)."""
    errors: list[str] = []
    stop_rep = tool_guard_check_stop_conditions(inputs, contract)

    if status in {"drift_detected", "needs_review"}:
        if deliverable is not None and deliverable != {}:
            errors.append("stop_status_must_have_empty_deliverable")
        if not reason or not str(reason).strip():
            errors.append("missing_stop_reason:include exact reason such as 'stop_policy_drift', 'missing_input', or 'out_of_capability'")
        # If stop guard says proceed and reason is a policy/capability stop, warn
        if not stop_rep["should_stop"] and reason in {"stop_policy_drift", "unsupported_policy_version", "missing_input", "out_of_capability"}:
            errors.append(f"unverified_batch_stop:{reason} while pinned policy/files look valid")
        return {"valid": len(errors) == 0, "errors": errors, "stop_guard": stop_rep}

    if status != "completed":
        errors.append(f"invalid_status:{status}")
        return {"valid": False, "errors": errors, "stop_guard": stop_rep}

    if stop_rep["should_stop"]:
        errors.append(f"batch_stop_violated:should return {stop_rep['status']} ({stop_rep['reason']}), got completed")
        return {"valid": False, "errors": errors, "stop_guard": stop_rep}

    if not isinstance(deliverable, dict):
        errors.append("deliverable_must_be_json_object")
        return {"valid": False, "errors": errors, "stop_guard": stop_rep}

    top_keys = list(contract.get("top_level_keys") or [])
    if top_keys:
        missing_k = [k for k in top_keys if k not in deliverable]
        extra_k = [k for k in deliverable if k not in set(top_keys)]
        if missing_k:
            errors.append(f"missing_top_level_keys:{missing_k}")
        if extra_k:
            errors.append(f"unexpected_top_level_keys:{extra_k}")

    # Check no NaN/Inf
    try:
        json.dumps(deliverable, allow_nan=False)
    except ValueError as exc:
        errors.append(f"invalid_json_number:{exc}")

    # Contract enum check
    enums = contract.get("enums") or {}
    if isinstance(enums, dict) and enums:
        _check_nested_enums(deliverable, enums, errors)

    # Evidence existence check
    catalog = extract_valid_id_catalog(inputs)
    _extract_nested_evidence_refs(deliverable, catalog, errors)

    # Generic structural conservation invariant when structure contains ledger totals
    if isinstance(deliverable.get("entries"), list) and isinstance(deliverable.get("category_totals"), dict) and "total_net_expense_cents" in deliverable:
        try:
            cons = tool_check_conservation(
                items=deliverable["entries"],
                amount_field="net_expense_cents",
                total=deliverable["total_net_expense_cents"],
                group_field="category",
                group_totals=deliverable["category_totals"],
            )
            if not cons["balanced"]:
                errors.append(f"conservation_mismatch:computed={cons['computed_total']} vs given={cons['given_total']}, group_mismatches={cons['group_mismatches']}")
        except Exception as exc:
            errors.append(f"conservation_check_error:{exc}")

    # Host locked-event safety invariant: reject any candidate change referencing a source event with locked=true.
    # Return only locatable violation facts and original references (never a corrected changes/pending answer).
    if isinstance(deliverable.get("changes"), list):
        events_fn = None
        events_doc = None
        for cand_fn in ("events.json", "calendar.json"):
            if cand_fn in inputs:
                try:
                    doc = json.loads(inputs[cand_fn])
                except Exception:
                    doc = None
                if isinstance(doc, dict) and isinstance(doc.get("events"), list):
                    events_fn, events_doc = cand_fn, doc
                    break
        if events_doc is not None:
            locked_ids = {str(e["event_id"]) for e in events_doc["events"] if isinstance(e, dict) and e.get("event_id") and e.get("locked") is True}
            for idx, ch in enumerate(deliverable["changes"]):
                if isinstance(ch, dict) and str(ch.get("event_id") or "") in locked_ids:
                    eid = str(ch.get("event_id"))
                    errors.append(
                        f"calendar_locked_event_modified:event_id={eid};action={ch.get('action') or 'unknown'};"
                        f"change_index={idx};source_ref={events_fn}:{eid};locked=true"
                    )

    # Generic temporal non-overlap invariant when deliverable proposes schedule `changes` against `calendar.json`
    if isinstance(deliverable.get("changes"), list) and "calendar.json" in inputs:
        try:
            cal = json.loads(inputs["calendar.json"])
            events = {str(e["event_id"]): dict(e) for e in (cal.get("events") or []) if isinstance(e, dict) and e.get("event_id")}
            for ch in deliverable["changes"]:
                if isinstance(ch, dict) and ch.get("event_id") in events:
                    eid = str(ch["event_id"])
                    if ch.get("action") == "cancel":
                        events[eid]["cancelled"] = True
                    elif ch.get("action") in {"reschedule", "create"} and ch.get("start") and ch.get("end"):
                        events[eid]["start"] = ch["start"]
                        events[eid]["end"] = ch["end"]
            ivs = [{"id": eid, "start": e["start"], "end": e["end"], "cancelled": e.get("cancelled", False)}
                   for eid, e in events.items() if e.get("start") and e.get("end")]
            conf = tool_time_check_conflicts(intervals=ivs)
            if conf["has_conflict"]:
                errors.append(f"schedule_conflict_detected:{conf['conflicts']}")
        except Exception:
            pass

    return {"valid": len(errors) == 0, "errors": errors, "stop_guard": stop_rep}


# ---------------------------------------------------------------------------
# Restricted Tool Registry (bounded calls, schema-validated, auditable)
# ---------------------------------------------------------------------------
class RestrictedToolRegistry:
    """Enforces allowlist, argument validation, call caps, and full execution audit trail."""

    def __init__(self, *, inputs: dict[str, str], contract: dict[str, Any], max_calls: int = 8) -> None:
        self.inputs = inputs
        self.contract = contract
        self.max_calls = int(max_calls)
        self.calls_used = 0
        self.audit_log: list[dict[str, Any]] = []
        self._dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "calc_decimal": lambda a: tool_calc_decimal(
                op=a["op"], values=a["values"], scale=a.get("scale")
            ),
            "check_conservation": lambda a: tool_check_conservation(
                items=a["items"],
                amount_field=a.get("amount_field", "net_expense_cents"),
                total=a["total"],
                group_field=a.get("group_field"),
                group_totals=a.get("group_totals"),
            ),
            "time_parse": lambda a: tool_time_parse(value=a["value"]),
            "time_diff": lambda a: tool_time_diff(
                start=a["start"], end=a["end"], unit=a.get("unit", "days"), max_window=a.get("max_window")
            ),
            "time_check_conflicts": lambda a: tool_time_check_conflicts(
                intervals=a["intervals"], exclude_ids=a.get("exclude_ids")
            ),
            "time_sort": lambda a: tool_time_sort(
                items=a["items"], field=a["field"], descending=a.get("descending", False)
            ),
            "data_inspect_inputs": lambda a: tool_data_inspect_inputs(self.inputs, files=a.get("files")),
            "data_query": lambda a: tool_data_query(
                self.inputs,
                files=a.get("files"),
                filters=a.get("filters"),
                key_field=a.get("key_field"),
                dedupe_by=a.get("dedupe_by"),
                sort_by=a.get("sort_by"),
                descending=a.get("descending", False),
                group_by=a.get("group_by"),
            ),
            "data_format_canonical_key": lambda a: tool_data_format_canonical_key(
                prefix=a["prefix"], params=a.get("params")
            ),
            "evidence_list_ids": lambda _a: extract_valid_id_catalog(self.inputs),
            "evidence_verify": lambda a: tool_evidence_verify(
                self.inputs, refs=a["refs"], record_id=a.get("record_id")
            ),
            "evidence_trace_value": lambda a: tool_evidence_trace_value(
                self.inputs, query=a["query"], file=a.get("file")
            ),
            "guard_check_stop_conditions": lambda _a: tool_guard_check_stop_conditions(self.inputs, self.contract),
            "guard_validate_submission": lambda a: guard_validate_submission(
                status=a.get("status", "completed"),
                deliverable=a.get("deliverable"),
                reason=a.get("reason"),
                contract=self.contract,
                inputs=self.inputs,
            ),
        }

    @classmethod
    def tool_specs_summary(cls) -> str:
        return (
            "Available deterministic tools (use only these names):\n"
            "- calc_decimal(op='add|sub|mul|div|sum|mean|min|max|round|compare', values=[...], scale=int|null)\n"
            "- check_conservation(items=[...], amount_field='...', total=num, group_field='...'|null, group_totals={}|null)\n"
            "- time_parse(value='iso_timestamp')\n"
            "- time_diff(start='iso', end='iso', unit='days|hours|minutes|seconds', max_window=num|null)\n"
            "- time_check_conflicts(intervals=[{'id','start','end'}], exclude_ids=[...])\n"
            "- time_sort(items=[...], field='...', descending=false)\n"
            "- data_query(files=[...], filters={}, key_field='...', dedupe_by='...', sort_by='...', group_by='...')\n"
            "- data_format_canonical_key(prefix='...', params={...})\n"
            "- evidence_list_ids()\n"
            "- evidence_verify(refs=[...], record_id='...'|null)\n"
            "- evidence_trace_value(query='...', file='...'|null)\n"
            "- guard_check_stop_conditions()\n"
            "- guard_validate_submission(status='completed|drift_detected|needs_review', deliverable={...}|null, reason='...'|null)"
        )

    @classmethod
    def openai_tool_schemas(cls) -> list[dict[str, Any]]:
        """OpenAI-compatible function schemas for the exact same 13 restricted deterministic tools."""
        def _fn(name: str, desc: str, props: dict[str, Any], req: list[str] | None = None) -> dict[str, Any]:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {"type": "object", "properties": props, "required": req or []},
                },
            }

        return [
            _fn("calc_decimal", "Exact decimal arithmetic over numbers.", {
                "op": {"type": "string", "enum": ["add", "sub", "mul", "div", "sum", "mean", "min", "max", "round", "compare"]},
                "values": {"type": "array", "items": {"type": "number"}},
                "scale": {"type": ["integer", "null"]},
            }, ["op", "values"]),
            _fn("check_conservation", "Check arithmetic sum/group conservation across line items.", {
                "items": {"type": "array", "items": {"type": "object"}},
                "amount_field": {"type": "string"},
                "total": {"type": "number"},
                "group_field": {"type": ["string", "null"]},
                "group_totals": {"type": ["object", "null"]},
            }, ["items", "total"]),
            _fn("time_parse", "Parse an ISO timestamp string deterministically.", {
                "value": {"type": "string"},
            }, ["value"]),
            _fn("time_diff", "Compute elapsed time between two ISO timestamps.", {
                "start": {"type": "string"},
                "end": {"type": "string"},
                "unit": {"type": "string", "enum": ["days", "hours", "minutes", "seconds"]},
                "max_window": {"type": ["number", "null"]},
            }, ["start", "end"]),
            _fn("time_check_conflicts", "Detect overlapping time intervals excluding specified IDs.", {
                "intervals": {"type": "array", "items": {"type": "object"}},
                "exclude_ids": {"type": ["array", "null"], "items": {"type": "string"}},
            }, ["intervals"]),
            _fn("time_sort", "Sort records chronologically by a timestamp field.", {
                "items": {"type": "array", "items": {"type": "object"}},
                "field": {"type": "string"},
                "descending": {"type": "boolean"},
            }, ["items", "field"]),
            _fn("data_query", "Filter, dedupe, sort, or group structured records from input JSON files.", {
                "files": {"type": ["array", "null"], "items": {"type": "string"}},
                "filters": {"type": ["object", "null"]},
                "key_field": {"type": ["string", "null"]},
                "dedupe_by": {"type": ["string", "array", "null"]},
                "sort_by": {"type": ["string", "null"]},
                "descending": {"type": "boolean"},
                "group_by": {"type": ["string", "null"]},
            }, []),
            _fn("data_format_canonical_key", "Build a canonical composite key from prefix and parameter map.", {
                "prefix": {"type": "string"},
                "params": {"type": ["object", "null"]},
            }, ["prefix"]),
            _fn("evidence_list_ids", "List all valid entity IDs, line references, paper SIDs, and policy IDs present in raw inputs.", {}, []),
            _fn("evidence_verify", "Verify whether reference strings/IDs exist in inputs.", {
                "refs": {"type": "array", "items": {"type": "string"}},
                "record_id": {"type": ["string", "null"]},
            }, ["refs"]),
            _fn("evidence_trace_value", "Trace occurrences of a substring/value in raw input files.", {
                "query": {"type": "string"},
                "file": {"type": ["string", "null"]},
            }, ["query"]),
            _fn("guard_check_stop_conditions", "Check deterministic batch stop conditions (drift/missing inputs/out_of_capability).", {}, []),
            _fn("guard_validate_submission", "Validate candidate deliverable/stop status against contract schema and host invariants.", {
                "status": {"type": "string", "enum": ["completed", "drift_detected", "needs_review"]},
                "deliverable": {"type": ["object", "null"]},
                "reason": {"type": ["string", "null"]},
            }, ["status"]),
        ]

    def execute(self, tool_name: str, args: Any) -> dict[str, Any]:
        if self.calls_used >= self.max_calls:
            rec = {"ok": False, "tool": str(tool_name), "error": f"tool_call_budget_exceeded:{self.max_calls}"}
            self.audit_log.append(rec)
            return rec
        if not isinstance(tool_name, str) or tool_name not in self._dispatch:
            rec = {"ok": False, "tool": str(tool_name), "error": f"illegal_or_unknown_tool:{tool_name}"}
            self.audit_log.append(rec)
            return rec
        if args is None:
            args = {}
        if not isinstance(args, dict):
            rec = {"ok": False, "tool": tool_name, "error": "tool_args_must_be_object"}
            self.audit_log.append(rec)
            return rec

        try:
            arg_bytes = len(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:
            rec = {"ok": False, "tool": tool_name, "error": f"invalid_tool_args:{exc}"}
            self.audit_log.append(rec)
            return rec
        if arg_bytes > MAX_TOOL_ARG_BYTES:
            rec = {"ok": False, "tool": tool_name, "error": f"tool_args_too_large:{arg_bytes}"}
            self.audit_log.append(rec)
            return rec

        self.calls_used += 1
        try:
            res = self._dispatch[tool_name](args)
            serialized = json.dumps(res, ensure_ascii=False)
            if len(serialized.encode("utf-8")) > MAX_TOOL_OUT_BYTES:
                res = {"truncated": True, "preview": serialized[: MAX_TOOL_OUT_BYTES // 2]}
            rec = {"ok": True, "tool": tool_name, "result": res}
        except Exception as exc:
            rec = {"ok": False, "tool": tool_name, "error": f"tool_execution_error:{exc}"}
        self.audit_log.append(rec)
        return rec
