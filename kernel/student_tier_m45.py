"""M4.5 product-side Student tier selector (4B free vs Flash) from frozen public calibration evidence.

Only uses public old-dev calibration records supplied by the caller; no model names hardcoded as business rules,
no task ids/answers, no score peeking at evaluation time.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

TIER_DECISION_PROTOCOL = "m45-tier-selection-v1"


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def select_student_tier(*, family: str, folds: list[dict[str, Any]], low_tier_id: str = "qwen35-4b",
                        high_tier_id: str = "ds-flash", risk_hint: dict[str, Any] | None = None) -> dict[str, Any]:
    """Choose low tier only when EVERY public fold has 4/4 strict pass, zero severe errors and complete evidence."""
    clean = []
    eligible = True
    reasons: list[str] = []
    for f in folds:
        fold = str(f.get("fold") or "")
        total = int(f.get("total") or 0)
        strict = int(f.get("strict_pass") or 0)
        severe = int(f.get("severe_cases") or 0)
        ev_complete = bool(f.get("evidence_complete"))
        ok = (total == 4 and strict == 4 and severe == 0 and ev_complete)
        clean.append({"fold": fold, "total": total, "strict_pass": strict, "severe_cases": severe,
                      "evidence_complete": ev_complete, "eligible_low": ok,
                      **({"evidence_note": f.get("evidence_note")} if f.get("evidence_note") else {})})
        if not ok:
            eligible = False
            reasons.append(f"{fold}: strict={strict}/{total}, severe={severe}, evidence_complete={ev_complete}")
    if not folds:
        eligible = False
        reasons.append("no_calibration_folds")
    selected = low_tier_id if eligible else high_tier_id
    decision = {
        "protocol": TIER_DECISION_PROTOCOL, "family": family, "selected": selected,
        "low_tier_id": low_tier_id, "high_tier_id": high_tier_id,
        "reason_code": "all_public_folds_clean_for_low_tier" if eligible else "fallback_to_high_tier",
        "reasons": reasons, "folds": clean,
        "high_tier_historical_risk_hint": risk_hint or {},
    }
    decision["decision_sha256"] = _sha(decision)
    return decision


def route_outputs_by_decision(decision: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
    """Shadow routing contract: return the output reference for the frozen selected tier only."""
    if decision.get("protocol") != TIER_DECISION_PROTOCOL:
        raise ValueError("tier_protocol_mismatch")
    recomputed = _sha({k: v for k, v in decision.items() if k != "decision_sha256"})
    if recomputed != decision.get("decision_sha256"):
        raise ValueError("tier_decision_hash_mismatch")
    sel = str(decision.get("selected"))
    if sel not in outputs:
        raise KeyError(f"selected_output_missing:{sel}")
    return {"selected": sel, "output": outputs[sel], "decision_sha256": decision["decision_sha256"]}


__all__ = ["TIER_DECISION_PROTOCOL", "select_student_tier", "route_outputs_by_decision"]
