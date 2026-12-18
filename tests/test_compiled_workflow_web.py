"""Integration tests for compiled_workflow_v1 in GoalTree Web Workbench."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from kernel.repeatable import WorkflowStore
from kernel.web import Workbench
from run_compiled_workflow_demo import (
    COMPILED_PIPELINE_CODE,
    DEMO_EXPECTED,
    DEMO_RECEIPTS,
    EXPENSE_POLICY,
    REPLAY_CASES,
    CompiledExpenseDemoClient,
    prepare_workspace,
)


def _wait_task(app: Workbench, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = app.task(task_id).view()
        if snap["status"] in {"completed", "failed", "stopped"}:
            return snap
        time.sleep(0.05)
    return app.task(task_id).view()


def test_compile_and_freeze_rejects_unadmitted_candidate(tmp_path):
    prepare_workspace(tmp_path)
    app = Workbench(
        tmp_path,
        model_factory=CompiledExpenseDemoClient,
        harness_profile="workbench",
        shell_backend="host",
        load_env=False,
    )
    bad_spec = {
        "kind": "compiled_workflow_v1",
        "version": 1,
        "family": "corporate_expense_audit",
        "pinned_digests": {},
        "pipeline_code": COMPILED_PIPELINE_CODE,
        "extract_contract": {
            "required": True,
            "student_prompt": "Always return empty.",
            "input_files": ["receipts.json"],
            "item_schema": {"required_fields": ["receipt_id", "category", "amount_cny"]},
        },
        "audit_policy": {"check_invariants": True, "high_risk_conditions": [], "sample_rate": 0.0},
    }
    bad_replay = [{
        "id": "must_fail",
        "inputs": REPLAY_CASES[0]["inputs"],
        "expected_writes": {"expense_audit.json": "{}"},  # mismatches expected R-ADMIT-1 write
    }]
    res = app.compile_and_freeze_workflow({
        "name": "bad-expense",
        "family": "corporate_expense_audit",
        "spec": bad_spec,
        "replay_cases": bad_replay,
    })
    assert res["status"] == "rejected"
    assert res["admission"]["admitted"] is False
    assert WorkflowStore(tmp_path).list() == []


def test_workbench_compiles_freezes_executes_and_detects_drift(tmp_path):
    prepare_workspace(tmp_path)
    app = Workbench(
        tmp_path,
        model_factory=CompiledExpenseDemoClient,
        harness_profile="workbench",
        shell_backend="host",
        load_env=False,
    )
    compiled = app.compile_and_freeze_workflow({
        "name": "corporate-expense-audit",
        "family": "corporate_expense_audit",
        "task_description": "Audit corporate receipts against policy.json",
        "demo_inputs": {"policy.json": EXPENSE_POLICY, "receipts.json": DEMO_RECEIPTS},
        "demo_expected_writes": {"expense_audit.json": DEMO_EXPECTED},
        "policy_files": ["policy.json"],
        "replay_cases": REPLAY_CASES,
        "outputs": ["expense_audit.json"],
    })
    assert compiled["status"] == "admitted"
    wf = compiled["workflow"]
    assert wf["executable_kind"] == "compiled_workflow_v1"

    catalog = app.workflow_catalog()
    assert any(item["name"] == wf["name"] and item["executable_kind"] == "compiled_workflow_v1" for item in catalog)

    submitted = app.submit({
        "policy": "auto",
        "workflow": {"name": wf["name"], "version": wf["version"], "sha256": wf["sha256"]},
    })
    snap = _wait_task(app, submitted["id"])
    assert snap["status"] == "completed"
    ws = snap["workflow_summary"]
    assert ws["executable_kind"] == "compiled_workflow_v1"
    assert ws["audit_summary"]["audits_run"] == 1
    assert ws["audit_summary"]["overrides"] == 1
    assert any(t.get("stage") == "semantic_audit" and t.get("verdict") == "OVERRIDE" for t in ws["trace"])

    written = json.loads((tmp_path / "expense_audit.json").read_text(encoding="utf-8"))
    assert written["reviews"]["R-LIVE-2"]["amount_cny"] == 950
    assert written["reviews"]["R-LIVE-2"]["decision"] == "reject"

    # Simulate policy drift in workspace -> Workbench stops safely before writing
    (tmp_path / "policy.json").write_text(
        json.dumps({"version": "v2", "category_caps_cny": {"meal": 400, "hotel": 1000, "rail": 1200}}),
        encoding="utf-8",
    )
    drifted = app.submit({
        "policy": "auto",
        "workflow": {"name": wf["name"], "version": wf["version"], "sha256": wf["sha256"]},
    })
    drift_snap = _wait_task(app, drifted["id"])
    assert drift_snap["status"] == "failed"
    assert drift_snap["workflow_summary"]["status"] == "drift_detected"
    assert "policy.json:changed" in drift_snap["workflow_summary"]["changed_files"]
