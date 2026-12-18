"""M4.5 product-side Student tier selector tests (offline, no models)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.student_tier_m45 import TIER_DECISION_PROTOCOL, route_outputs_by_decision, select_student_tier  # noqa: E402


def test_low_tier_selected_only_when_all_folds_clean_and_evidence_complete():
    folds_ok = [{"fold": "round_A", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True},
                {"fold": "round_B", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True}]
    dec = select_student_tier(family="literature_screening", folds=folds_ok)
    assert dec["selected"] == "qwen35-4b" and dec["reason_code"] == "all_public_folds_clean_for_low_tier"
    assert dec["protocol"] == TIER_DECISION_PROTOCOL and len(dec["decision_sha256"]) == 64
    for bad in (
        [{"fold": "round_A", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True},
         {"fold": "round_B", "total": 4, "strict_pass": 3, "severe_cases": 0, "evidence_complete": False}],
        [{"fold": "round_A", "total": 4, "strict_pass": 4, "severe_cases": 1, "evidence_complete": True},
         {"fold": "round_B", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True}],
        [{"fold": "round_A", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": False},
         {"fold": "round_B", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True}],
        [],
    ):
        d = select_student_tier(family="x", folds=bad)
        assert d["selected"] == "ds-flash" and d["reason_code"] == "fallback_to_high_tier"


def test_shadow_route_contract_uses_frozen_decision_hash_and_selected_tier_only():
    dec = select_student_tier(family="literature_screening", folds=[
        {"fold": "round_A", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True},
        {"fold": "round_B", "total": 4, "strict_pass": 4, "severe_cases": 0, "evidence_complete": True}])
    routed = route_outputs_by_decision(dec, {"qwen35-4b": {"id": "L"}, "ds-flash": {"id": "S"}})
    assert routed["selected"] == "qwen35-4b" and routed["output"] == {"id": "L"}
    tampered = {**dec, "selected": "ds-flash"}
    with pytest.raises(ValueError):
        route_outputs_by_decision(tampered, {"qwen35-4b": {}, "ds-flash": {}})
    with pytest.raises(KeyError):
        route_outputs_by_decision(dec, {"ds-flash": {}})
