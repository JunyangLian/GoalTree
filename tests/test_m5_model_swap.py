"""M5 tests: shared resolution, key isolation, pool_upsert deployment invalidation, rollback, demo matrix."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
from pathlib import Path

import pytest

GOALTREE_ROOT = Path(__file__).resolve().parent.parent
for _p in (GOALTREE_ROOT, GOALTREE_ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from kernel.model_registry import ModelRegistryStore, build_client_for_registration, compute_model_config_fingerprint  # noqa: E402
from kernel.model_resolution import build_client_for_deployment, resolve_role_deployments  # noqa: E402
from kernel.role_router import RoleCapabilityStore  # noqa: E402
from kernel.web import RequestError, Workbench  # noqa: E402
from scripts import m5_model_swap_demo  # noqa: E402


def test_m5_local_matrix_demo_evidence(tmp_path):
    out = tmp_path / "m5_demo"
    ev = m5_model_swap_demo.run_demo(out)
    assert (out / "evidence.json").is_file()
    assert (out / "role_request_evidence.json").is_file()
    assert (out / "failure_and_rollback.json").is_file()
    # Randomized model IDs must not contain role or common vendor names
    banned = ("teacher", "student", "qwen", "glm", "deepseek", "flash", "ark", "silicon", "openai", "anthropic")
    for item in ev["randomized_models"].values():
        assert not any(b in (item["registry_id"] + item["model_id"]).lower() for b in banned)
    # A/B/C/D/E evidence
    a, b, c, d = ev["scenarios"]["A"], ev["scenarios"]["B"], ev["scenarios"]["C"], ev["scenarios"]["D"]
    assert a["task"]["status"] == "completed" and a["counts"]["teacher_model_requests"] > 0
    assert a["counts"]["student_model_requests"] > 0 and a["output_written"] is True
    assert a["task"]["adaptive_summary"]["injected_teaching_sha256"] == a["teaching_asset"]["rendered_sha256"]
    assert b["teach_called"] is False and b["counts"]["new_student_model_requests"] > 0
    assert b["counts"]["old_student_model_requests"] == 0
    assert any(x.get("revalidation_status") == "needs_revalidation" for x in b["old_asset_state"])
    assert c["old_asset_source_unchanged"] is True and c["old_workflow_sha_unchanged"] is True
    assert c["counts"]["new_teacher_model_requests"] > 0 and c["counts"]["old_teacher_model_requests"] == 0
    assert c["counts"]["student_model_requests"] > 0
    assert d["counts"]["old_student_model_requests"] > 0 and d["counts"]["new_student_model_requests"] == 0
    assert any(x.get("revalidation_status") == "valid" and x.get("published") for x in d["asset_state_after_switch_back"])
    # Capability records isolated by deployment
    s1_keys = d["capability_records"]["deployments"]["S1"]
    s2_keys = d["capability_records"]["deployments"]["S2"]
    assert s1_keys and s2_keys and not set(s1_keys) & set(s2_keys)
    # Rollback + running task snapshot + restart
    rb = ev["rollback"]
    assert rb["roles_match_rollback_target"] is True
    assert rb["running_task_completed_with_startup_snapshot"] == "completed"
    assert rb["rolled_back_default_model_used_in_running_task"] is False
    assert rb["output_written"] is True
    assert any(x.get("revalidation_status") == "valid" for x in rb["asset_state_after_rollback"])
    assert any(x.get("revalidation_status") == "needs_revalidation" for x in rb["asset_state_after_rollback"])
    assert ev["restart"]["roles_persisted"] is True
    # Role reversal on same eligible deployment
    rev = ev["role_reversal"]
    assert rev["same_deployment"]["registry_id"] in rev["teacher_flow_roles"]["role_resolution"]["roles"]["teacher"]["selected"]
    assert rev["teacher_flow_business_requests"] > 0
    assert rev["task"]["role_decision"]["student"]["model_id"] == rev["same_deployment"]["model_id"]
    assert rev["capability_records_by_role"]["student"] and rev["capability_records_by_role"]["teacher"] == []
    # Anomalies specific reasons
    an = ev["anomalies"]
    assert an["incompatible_protocol"]["ok"] is False and "unsupported_provider_type" in an["incompatible_protocol"]["reason"]
    assert an["required_capability_missing"]["native_tools_required_ok"] is False
    assert an["required_capability_missing"]["json_only_without_native_tools_ok"] is True
    assert an["required_capability_missing"]["context_required_ok"] is False
    assert an["response_identity_mismatch"]["status"] == "blocked"
    assert "response_model_mismatch" in an["response_identity_mismatch"]["reason"]
    assert an["privacy_denial"]["resolve_ok"] is False and an["privacy_denial"]["outbound_denied"] is True
    # Entry parity with Workbench
    ep = ev["entry_parity"]
    assert ep["entry_ok"] is True and ep["registry_read_only"] is True
    for role in ("teacher", "student"):
        assert ep["entry"][role]["selected"] == ep["workbench"][role]["selected"]
        assert ep["entry"][role]["deployment_fingerprint"] == ep["workbench"][role]["deployment_fingerprint"]
        assert ep["entry"][role]["selection_reason"] == ep["workbench"][role]["reason"]
    # No raw credentials in evidence JSON (only opaque labels like svcA_key; field names like missing_fields may appear)
    import re as _re
    text = (out / "evidence.json").read_text(encoding="utf-8")
    assert "Bearer " not in text
    assert not _re.search(r'"api_key"\s*:\s*"[^"]+"', text)
    assert '"secret"' not in text.lower()


def test_entry_key_isolation_key_ref_and_unknown_price(tmp_path, monkeypatch):
    key_a, key_b = "m5-key-alpha", "m5-key-beta"
    srv_a, url_a, state_a = m5_model_swap_demo.start_mock_server("svcA", key_a, "svcA_key")
    srv_b, url_b, state_b = m5_model_swap_demo.start_mock_server("svcB", key_b, "svcB_key")
    try:
        state_a.models.add("wire-m5-a")
        state_b.models.add("wire-m5-b")
        store = ModelRegistryStore(tmp_path / "models.json")
        store.upsert_model({
            "registry_id": "dep-a", "display_name": "Dep A", "base_url": url_a, "model_id": "wire-m5-a",
            "api_key": key_a, "allowed_roles": ["teacher"], "deployment_location": "local", "privacy_scope": "core",
        })
        monkeypatch.setenv("M5_STUDENT_KEY_REF", key_b)
        store.upsert_model({
            "registry_id": "dep-b", "display_name": "Dep B", "base_url": url_b, "model_id": "wire-m5-b",
            "key_ref": "M5_STUDENT_KEY_REF", "allowed_roles": ["student"], "deployment_location": "local",
            "privacy_scope": "core",
        })
        public = json.dumps(store.public_view())
        assert key_a not in public and key_b not in public and "M5_STUDENT_KEY_REF" in public
        assert store.public_view()["models_by_id"]["dep-b"]["has_key"] is True
        # Unknown price stays null
        assert store.public_view()["models_by_id"]["dep-b"]["pricing"]["input_per_million"] is None
        store.set_roles(role_bindings={"main": "dep-a", "teacher": "dep-a", "student": "dep-b"})
        res = m5_model_swap_demo.resolve_pool_local(
            tmp_path / "models.json", task_signature="retail_after_sales",
            required_roles=("teacher", "student"), workflow_exists=False,
        )
        assert res["ok"] is True and res["registry_read_only"] is True
        smoke = m5_model_swap_demo.run_smoke_local(res, tmp_path / "models.json", role="student",
                                            prompt='Return ONLY JSON: {"sum": 42}')
        assert smoke["ok"] is True
        assert any(r["requested_model"] == "wire-m5-b" and r["auth_ok"] and r["auth_key_label"] == "svcB_key"
                   for r in state_b.requests)
        assert all(not (r["requested_model"] == "wire-m5-b" and r["endpoint_label"] == "svcA")
                   for r in state_a.requests)
        assert state_a.requests == []  # no teacher key/request copied to student call
    finally:
        srv_a.shutdown(); srv_a.server_close(); srv_b.shutdown(); srv_b.server_close()


def test_build_agent_never_silently_falls_back_to_main_when_pool_resolution_fails(tmp_path):
    ws = tmp_path / "ws"; ws.mkdir()
    app = Workbench(ws, harness_profile="workbench", shell_backend="host",
                    workflow_offline=False, models_path=tmp_path / "models.json")
    # Default pool bindings: student=qwen35-4b unconfigured; main=ds-flash missing key in this isolated workspace
    with pytest.raises(RequestError, match="模型池.*解析失败|拒绝静默回退|角色解析"):
        app._build_agent("", "ask", 4, workflow={"family": "retail_after_sales", "adaptive_routing": True})
    with pytest.raises(RequestError, match="模型池主模型解析失败|拒绝静默回退"):
        app._build_agent("", "ask", 4)


def test_pool_upsert_same_registry_id_invalidates_and_rollback_restores_assets_and_caps(tmp_path):
    out = tmp_path / "m5_upsert"
    out.mkdir()
    ws = out / "ws"; ws.mkdir()
    key_a, key_b = "m5-upsert-key-a", "m5-upsert-key-b"
    srv_a, url_a, state_a = m5_model_swap_demo.start_mock_server("svcA", key_a, "svcA_key")
    srv_b, url_b, state_b = m5_model_swap_demo.start_mock_server("svcB", key_b, "svcB_key")
    try:
        state_a.models.update({"wire-old", "wire-teach"}); state_b.models.add("wire-new")
        models_path = out / "models.json"
        app = Workbench(ws, harness_profile="workbench", shell_backend="host", workflow_offline=False,
                        models_path=models_path)
        srv = m5_model_swap_demo.ProductServer(app)
        try:
            m5_model_swap_demo._upsert_model(srv, rid="teacher-1", display="T", wire="wire-teach", base_url=url_a,
                                            api_key=key_a, allowed_roles=["teacher", "main"])
            m5_model_swap_demo._upsert_model(srv, rid="student-1", display="S", wire="wire-old", base_url=url_a,
                                            api_key=key_a, allowed_roles=["student", "main"], context_window=32768)
            m5_model_swap_demo._probe_model(srv, "teacher-1")
            m5_model_swap_demo._probe_model(srv, "student-1")
            m5_model_swap_demo._set_roles(srv, main="teacher-1", teacher="teacher-1", student="student-1", reviewer=None)
            fp_old = app.model_registry.data["models"]["student-1"]["deployment_fingerprint"]
            asset = m5_model_swap_demo._seed_teaching_asset(app, fp=fp_old, student_model="wire-old")
            entry, ep = app.model_registry.get_model_and_endpoint("student-1")
            for _ in range(4):
                app.role_capabilities.record_outcome(entry=entry, endpoint=ep, task_signature="retail_after_sales",
                                                     role="student", passed=True, tokens=100)
            old_record = app.role_capabilities.get_record(entry=entry, endpoint=ep,
                                                          task_signature="retail_after_sales", role="student")
            assert old_record and old_record["sample_count"] == 4
            # Same registry ID: change endpoint + model version via pool_upsert (direct execute bypassing UI roles)
            res = app.pool_upsert({
                "registry_id": "student-1", "base_url": url_b, "model_id": "wire-new",
                "api_key": key_b, "auth_mode": "bearer", "allowed_roles": ["student", "main"],
                "deployment_location": "local", "privacy_scope": "core",
            })
            assert res["deployment_changed"] is True
            assert res["capability_invalidated"]
            assert res["student_switch"]["student_changed"] is True
            assert res["student_switch"]["teaching_invalidated"] >= 1
            new_entry, new_ep = app.model_registry.get_model_and_endpoint("student-1")
            assert compute_model_config_fingerprint(new_entry, new_ep) != fp_old
            assert app.role_capabilities.get_record(entry=new_entry, endpoint=new_ep,
                                                    task_signature="retail_after_sales", role="student") is None
            assets_after = [a for a in app.workflow_assets()["teaching"] if a.get("task_signature") == "retail_after_sales"]
            assert any(a.get("revalidation_status") == "needs_revalidation" and not a.get("published") for a in assets_after)
            # Direct execution after upsert BEFORE re-probe must fail closed (stale, no old evidence/asset reuse)
            roles_stale = app.workflow_roles(task_signature="retail_after_sales", workflow_exists=True, execution_stage="execute")
            assert roles_stale["configured"] is False
            assert "probe_stale_needs_recalibration" in str(roles_stale["role_resolution"]["roles"]["student"].get("selection_reason"))
            st = m5_model_swap_demo._probe_model(srv, "student-1")
            assert (st.get("result") or {}).get("probe", {}).get("status") == "verified"
            # After isolated re-probe, direct execution uses the new deployment and not the old student asset
            roles = app.workflow_roles(task_signature="retail_after_sales", workflow_exists=True, execution_stage="execute")
            assert roles["configured"] is True
            assert roles["role_resolution"]["roles"]["student"]["model_id"] == "wire-new"
            assert roles["role_resolution"]["roles"]["student"]["deployment_fingerprint"] != fp_old
            # Rollback restores old deployment, asset validity and capability evidence
            rb = srv.req("/api/models/pool/rollback", {})
            assert rb[0] == 200
            rb_pool = rb[1]["pool"]
            assert rb_pool["role_bindings"]["student"] == "student-1"
            entry_after, ep_after = app.model_registry.get_model_and_endpoint("student-1")
            assert ep_after["base_url"].rstrip("/") == url_a.rstrip("/")
            assert compute_model_config_fingerprint(entry_after, ep_after) == fp_old
            rec_restored = app.role_capabilities.get_record(entry=entry_after, endpoint=ep_after,
                                                            task_signature="retail_after_sales", role="student")
            assert rec_restored and rec_restored["sample_count"] == 4 and rec_restored["status"] == "active"
            assets_restored = [a for a in app.workflow_assets()["teaching"] if a.get("task_signature") == "retail_after_sales"]
            assert any(a.get("revalidation_status") == "valid" and a.get("published") for a in assets_restored)
        finally:
            srv.close()
    finally:
        srv_a.shutdown(); srv_a.server_close(); srv_b.shutdown(); srv_b.server_close()
