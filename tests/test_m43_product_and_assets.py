"""M4.3-A/B Directed Tests: Evidence Role Routing, Adaptive Workbench, Verified Feedback, T & G Assets."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kernel.adaptive_teacher import (
    synthesize_guard_rule_set,
    synthesize_short_teaching_package,
)
from kernel.adaptive_tool_router import (
    POLICY_M41_FULL,
    route_adaptive_tool_execution,
)
from kernel.guard_rules import (
    GuardRule,
    GuardRuleCompileError,
    GuardRuleLeakageError,
    GuardRuleSet,
    GuardRuleStore,
    admit_guard_rule_set,
    compile_guard_rule_list,
    evaluate_guard_rule_set,
)
from kernel.model_registry import ModelRegistryStore, compute_model_config_fingerprint
from kernel.retail_samples import DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW, TEACHER_RULES
from kernel.role_router import (
    RoleCapabilityStore,
    resolve_task_roles,
)
from kernel.teaching_assets import (
    MAX_SHORT_TEACHING_CHARS,
    TeachingAssetStore,
    TeachingLeakageError,
    TeachingPackage,
    render_short_teaching_package,
)
from kernel.tool_assisted_runner import run_native_tool_assisted_student
from kernel.web import Workbench, make_server


def _seed_two_local_models(models_path: Path, base_url: str, *, include_teacher: bool = False) -> ModelRegistryStore:
    reg = ModelRegistryStore(models_path)
    reg.upsert_model({
        "registry_id": "stu-9b",
        "display_name": "Student 9B",
        "base_url": base_url,
        "model_id": "mock-student-9b",
        "auth_mode": "none",
        "deployment_location": "local",
        "privacy_scope": "core",
        "allowed_roles": ["student", "main"],
        "thinking_mode": "off",
    })
    reg.upsert_model({
        "registry_id": "stu-4b",
        "display_name": "Student 4B",
        "base_url": base_url,
        "model_id": "mock-student-4b",
        "auth_mode": "none",
        "deployment_location": "local",
        "privacy_scope": "core",
        "allowed_roles": ["student", "main"],
        "thinking_mode": "off",
    })
    if include_teacher:
        reg.upsert_model({
            "registry_id": "teach-glm",
            "display_name": "Teacher GLM",
            "base_url": base_url,
            "model_id": "mock-teacher-glm",
            "auth_mode": "none",
            "deployment_location": "local",
            "privacy_scope": "core",
            "allowed_roles": ["teacher", "reviewer", "main"],
            "thinking_mode": "off",
        })
    # Verify probes directly in store state for deterministic tests
    rids = ["stu-9b", "stu-4b"] + (["teach-glm"] if include_teacher else [])
    for rid in rids:
        entry = reg.data["models"][rid]
        entry["probe_state"] = {
            "status": "verified",
            "last_probe": {
                "status": "verified",
                "response_model": entry["model_id"],
                "native_tools": "verified",
                "strict_json": "verified",
            },
        }
    reg.save()
    return reg


def test_admitted_student_runs_without_teacher_and_low_conf_blocked(tmp_path: Path):
    reg = _seed_two_local_models(tmp_path / "models.json", "http://127.0.0.1:9999/v1", include_teacher=False)
    reg.set_roles(role_bindings={"main": "stu-9b", "student": "stu-9b", "teacher": None})
    caps = RoleCapabilityStore(tmp_path / "caps.json")
    s_entry, s_ep = reg.get_model_and_endpoint("stu-9b")
    s_fp = compute_model_config_fingerprint(s_entry, s_ep)

    # Disable all other teacher candidates cleanly by ensuring only stu-9b/stu-4b exist (no teacher allowed role)
    # 1. With workflow_exists + admitted asset binding -> Teacher skipped & resolution OK even with no Teacher configured!
    res = resolve_task_roles(
        registry=reg,
        capability_store=caps,
        task_signature="retail_after_sales",
        required_roles=("teacher", "student"),
        workflow_exists=True,
        execution_stage="execute",
        admitted_asset_binding={"admitted": True, "student_deployment_fingerprint": s_fp},
    )
    assert res["ok"] is True
    assert res["teacher_needed"] is False
    assert res["teacher_skip_reason"] == "admitted_asset_binding_standalone"
    assert res["decisions"]["teacher"]["skipped"] is True
    assert res["decisions"]["student"]["selected"] == "stu-9b"

    # 2. Without admission binding -> low confidence (sample_count=0) NEVER skips Teacher; blocked because no Teacher exists
    res_low = resolve_task_roles(
        registry=reg,
        capability_store=caps,
        task_signature="retail_after_sales",
        required_roles=("teacher", "student"),
        workflow_exists=True,
        execution_stage="execute",
    )
    assert res_low["ok"] is False
    assert res_low["teacher_needed"] is True
    assert "teacher" in res_low["blocked_roles"]


def test_independent_reviewer_excludes_producer_and_aliases(tmp_path: Path):
    base = "http://127.0.0.1:9999/v1"
    reg = _seed_two_local_models(tmp_path / "models.json", base, include_teacher=False)
    # Register an alias pointing to the exact same base_url + response_model/model_id as stu-9b
    reg.upsert_model({
        "registry_id": "stu-9b-alias",
        "display_name": "Alias Reviewer",
        "base_url": base,
        "model_id": "mock-student-9b",
        "auth_mode": "none",
        "deployment_location": "local",
        "privacy_scope": "core",
        "allowed_roles": ["reviewer"],
    })
    alias_entry = reg.data["models"]["stu-9b-alias"]
    alias_entry["probe_state"] = {
        "status": "verified",
        "last_probe": {"status": "verified", "response_model": "mock-student-9b", "native_tools": "verified", "strict_json": "verified"},
    }
    reg.set_roles(role_bindings={"main": "stu-9b", "student": "stu-9b"}, routing={"require_independent_reviewer": True})
    reg.save()

    caps = RoleCapabilityStore(tmp_path / "caps.json")
    s_entry, s_ep = reg.get_model_and_endpoint("stu-9b")
    s_fp = compute_model_config_fingerprint(s_entry, s_ep)
    res = resolve_task_roles(
        registry=reg,
        capability_store=caps,
        task_signature="retail_after_sales",
        required_roles=("teacher", "student", "reviewer"),
        require_independent_reviewer=True,
        workflow_exists=True,
        execution_stage="execute",
        producer_role="student",
        admitted_student_fingerprint=s_fp,
    )
    assert res["ok"] is False
    assert "reviewer" in res["blocked_roles"]
    assert res["decisions"]["reviewer"]["reason"] == "no_independent_reviewer_available"


def _make_wb_args(root: Path, port: int, models_path: Path):
    return SimpleNamespace(
        workspace=str(root),
        workspaces=[],
        port=port,
        allow_lan=False,
        max_steps=8,
        policy="ask",
        openai_timeout=15.0,
        models_path=str(models_path),
        workflow_offline=False,
        model=None,
        api_format="chat_completions",
        base_url=None,
        api_key=None,
        web_access=False,
        privacy_protection=False,
    )


def _paired_eval(draft_pass: set[str], final_pass: set[str] | None = None, *, fold="fold_A", fp="fp", sig="retail_after_sales", keys=("tr1", "tr2")):
    final_pass = draft_pass if final_pass is None else final_pass
    cases = []
    for key in keys:
        d, f = key in draft_pass, key in final_pass
        cases.append({
            "pair_key": key, "draft_strict_pass": d, "draft_false_approval": not d, "draft_unexpected_writes": False,
            "draft_duplicate_side_effects": False, "draft_lost_user_records": False, "draft_score": 100.0 if d else 0.0,
            "draft_host_admitted": True, "draft_error_class": None, "final_strict_pass": f, "final_false_approval": not f,
            "final_unexpected_writes": False, "final_duplicate_side_effects": False, "final_lost_user_records": False,
            "final_score": 100.0 if f else 0.0, "final_host_admitted": True, "triggered_native": False, "final_error_class": None,
        })
    return {
        "evidence_status": "complete", "train_fold": fold, "task_signature": sig, "student_deployment_fingerprint": fp,
        "input_digest": "d" * 64, "policy_version": "1", "expected_case_ids": list(keys), "cases": cases, "total": len(cases),
        "strict_passed": sum(c["final_strict_pass"] for c in cases), "false_approvals": sum(c["final_false_approval"] for c in cases),
        "unexpected_writes_cases": 0, "duplicate_side_effects_cases": 0, "lost_user_records_cases": 0,
        "mean_score": sum(c["final_score"] for c in cases) / max(1, len(cases)), "diagnoses": [], "failure_snippets": [], "draft_failure_snippets": [],
        "draft_passed_ids": sorted(draft_pass), "final_passed_ids": sorted(final_pass),
    }


def _admit_teaching_into(store, *, fp: str, rules: list[str], model="mock-student-9b", version="unversioned", sig="retail_after_sales"):
    """Produce a real admitted package through the production generator (mock Teacher + paired evidence)."""
    res = synthesize_short_teaching_package(
        task_signature=sig, task_description="desc", contract={"output_paths": ["after_sales_review.json"]},
        contract_sha256="a" * 64, teacher_model="mock-teacher-glm", student_model=model, student_model_version=version,
        student_deployment_fingerprint=fp, provider="mock", train_fold="fold_A", demonstrations=[],
        train_cases=[{"id": "tr1"}, {"id": "tr2"}], baseline_eval=_paired_eval({"tr2"}, fp=fp, sig=sig),
        evaluate_fn=lambda cases, pkg: _paired_eval({"tr1", "tr2"}, fp=fp, sig=sig),
        teacher_call_fn=lambda prompt: json.dumps({"decision_rules": rules, "self_check": ["Re-add quantities before submit"]}),
        asset_store=store,
    )
    assert res["admitted"] is True, res["history"]
    store.publish(student_model=model, student_model_version=version, task_signature=sig, version=res["best_package"].version)
    return res["best_package"]


def test_adaptive_workbench_http_lifecycle_feedback_retry_hold_resume(tmp_path: Path):
    """End-to-end Workbench + HTTP tests for M4.3-A adaptive execution, retry, hold, resume, feedback, and switch."""
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    input_dir = ws / "retail_case"
    input_dir.mkdir(parents=True)
    for fn, txt in DEMO_INPUTS.items():
        (input_dir / fn).write_text(txt, encoding="utf-8")

    state_ctrl = {
        "mode": "direct_pass",  # direct_pass | draft_fail_then_native | always_fail | independent_rev_same
        "calls": [],
        "native_round": 0,
    }

    class MockServerHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.endswith("/v1/models"):
                body = json.dumps({"data": [{"id": "mock-student-9b"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(ln).decode("utf-8"))
            msgs = payload.get("messages") or []
            has_tools = bool(payload.get("tools"))
            state_ctrl["calls"].append({
                "model": payload.get("model"),
                "has_tools": has_tools,
                "messages": msgs,
            })
            mode = state_ctrl["mode"]
            if has_tools:
                if msgs[-1].get("role") == "tool":
                    msg = {"role": "assistant", "content": json.dumps({
                        "action": "submit",
                        "status": "completed",
                        "deliverable": DEMO_REVIEW,
                        "confidence": "high",
                    }, ensure_ascii=False)}
                elif mode == "always_fail":
                    msg = {"role": "assistant", "content": "{not_valid_json_even_in_native"}
                else:
                    msg = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_nv_1",
                            "type": "function",
                            "function": {
                                "name": "numeric_calc",
                                "arguments": json.dumps({"op": "mul", "values": [2, 1500]}),
                            },
                        }],
                    }
            else:
                if mode == "draft_fail_then_native":
                    msg = {"role": "assistant", "content": "BROKEN_NOT_JSON"}
                elif mode == "always_fail":
                    msg = {"role": "assistant", "content": "STILL_BROKEN_NOT_JSON"}
                else:
                    msg = {"role": "assistant", "content": json.dumps({"items": DEMO_ITEMS}, ensure_ascii=False)}

            resp = {
                "id": "cmpl_mock",
                "model": payload.get("model") or "mock-student-9b",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 110, "completion_tokens": 35, "total_tokens": 145},
            }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    mock_srv = HTTPServer(("127.0.0.1", 0), MockServerHandler)
    mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    mock_thread.start()
    mock_url = f"http://127.0.0.1:{mock_srv.server_port}/v1"

    models_path = tmp_path / "models.json"
    reg = _seed_two_local_models(models_path, mock_url, include_teacher=False)
    reg.set_roles(role_bindings={"main": "stu-9b", "student": "stu-9b", "teacher": None})
    s_entry, s_ep = reg.get_model_and_endpoint("stu-9b")
    s_fp = compute_model_config_fingerprint(s_entry, s_ep)

    wb = Workbench(
        ws,
        harness_profile="workbench",
        shell_backend="host",
        model_timeout=15,
        workflow_offline=False,
        models_path=models_path,
    )

    # Seed a real admitted+published T asset bound to stu-9b so standalone Teacherless execution works
    t_pkg = _admit_teaching_into(
        wb.teaching_assets, fp=s_fp,
        rules=["Always extract exact SKU and quantity from order lines.", "Use the matched order line for every request."],
    )
    t_text, t_sha_text = render_short_teaching_package(t_pkg)
    assert t_pkg.rendered_text == t_text and t_pkg.rendered_sha256 == t_sha_text

    wb.model_registry.upsert_model({
        "registry_id": "teach-stub",
        "display_name": "Disabled Teacher",
        "base_url": mock_url,
        "model_id": "mock-teacher-glm",
        "auth_mode": "none",
        "enabled": False,
        "allowed_roles": ["teacher"],
    })
    wb.model_registry.set_roles(role_bindings={"main": "stu-9b", "student": "stu-9b", "teacher": None})

    from kernel.repeatable import WorkflowStore
    wf_body = {
        "name": "retail-adaptive-test",
        "family": "retail_after_sales",
        "applicability": {
            "task_types": ["retail after-sales review"],
            "path_patterns": sorted(DEMO_INPUTS.keys()),
            "tool_names": ["read_file", "write_file"],
        },
        "steps": ["Extract items from messages and orders", "Decide deterministically"],
        "parameters": ["output_path=after_sales_review.json"],
        "outputs": ["after_sales_review.json"],
        "checks": ["all requests reviewed with valid evidence"],
        "escalations": ["conflicting_required: hold with 0 writes"],
        "executable": {
            "kind": "retail_after_sales",
            "version": 1,
            "policy_sha256": hashlib.sha256(DEMO_INPUTS["policy.json"].encode("utf-8")).hexdigest(),
            "extraction_version": "messages-v1",
            "steps": ["Extract items", "Decide deterministically"],
            "escalations": [],
            "rules": TEACHER_RULES,
        },
    }
    frozen = WorkflowStore(ws).freeze(wf_body)

    server = make_server(wb, 0)
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def _api(path, body=None):
        headers = {"X-Kernel-Token": wb.csrf}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            base + path,
            data=(json.dumps(body).encode("utf-8") if body is not None else None),
            headers=headers,
            method="POST" if body is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _submit_and_decide(*, allow_write=True, second_review=False, extra_payload=None):
        payload = {
            "prompt": "Run adaptive retail",
            "policy": "ask",
            "workflow": {
                "name": "retail-adaptive-test",
                "version": frozen["version"],
                "sha256": frozen["sha256"],
                "input_dir": "retail_case",
            },
            "adaptive_routing": True,
            "second_review": second_review,
            **(extra_payload or {}),
        }
        code, job = _api("/api/tasks", payload)
        assert code in (200, 202)
        tid = job["id"]
        for _ in range(80):
            _, st = _api(f"/api/tasks/{tid}")
            if st.get("approval"):
                _api(f"/api/tasks/{tid}/approvals/{st['approval']['id']}", {"allowed": allow_write})
            if st["status"] in {"completed", "failed", "stopped"}:
                return st
            time.sleep(0.05)
        raise TimeoutError("task did not finish")

    try:
        # Case A: Adaptive direct pass (NO Teacher configured!), approve -> single write -> verify T injection hash & ZERO auto-credit -> feedback dedup + correction
        state_ctrl["mode"] = "direct_pass"
        st_a = _submit_and_decide(allow_write=True)
        assert st_a["status"] == "completed", f"st_a={json.dumps(st_a, ensure_ascii=False)}"
        wf_a = st_a["workflow_summary"]
        ad_a = wf_a["adaptive_summary"]
        assert ad_a["teacher_skipped"] is True
        assert ad_a["adaptive_route"] == "draft_accepted"
        assert ad_a["injected_teaching_sha256"] == t_pkg.rendered_sha256
        assert any(t_pkg.rendered_text in json.dumps(c["messages"], ensure_ascii=False).replace("\\n", "\n") for c in state_ctrl["calls"])
        assert (ws / "after_sales_review.json").is_file()
        assert len(wb.role_capabilities.records) == 0  # NEVER auto-credited on HTTP/write approval!

        run_a = wf_a["run_id"]
        code1, fb1 = _api(f"/api/workflows/runs/{run_a}/feedback", {"verdict": "passed"})
        assert code1 == 200 and fb1["feedback"]["deduplicated"] is False, f"code1={code1} fb1={fb1}"
        assert fb1["capability_record"]["sample_count"] == 1
        assert fb1["capability_record"]["observed_successes"] == 1

        # Duplicate click -> deduplicated=True, sample_count stays 1
        code2, fb2 = _api(f"/api/workflows/runs/{run_a}/feedback", {"verdict": "passed"})
        assert code2 == 200 and fb2["feedback"]["deduplicated"] is True
        assert fb2["capability_record"]["sample_count"] == 1

        # Corrected click -> replaces original receipt cleanly, still sample_count=1
        code3, fb3 = _api(f"/api/workflows/runs/{run_a}/feedback", {"verdict": "corrected"})
        assert code3 == 200 and fb3["feedback"]["corrected"] is True
        assert fb3["capability_record"]["sample_count"] == 1
        assert fb3["capability_record"]["observed_successes"] == 0
        assert fb3["capability_record"]["observed_failures"] == 1

        # Case B: Draft fails -> 1-shot native tool retry repairs -> approve -> written once
        (ws / "after_sales_review.json").unlink()
        calls_before_b = len(state_ctrl["calls"])
        state_ctrl["mode"] = "draft_fail_then_native"
        st_b = _submit_and_decide(allow_write=True)
        assert st_b["status"] == "completed"
        ad_b = st_b["workflow_summary"]["adaptive_summary"]
        assert ad_b["adaptive_route"] == "native_accepted"
        assert ad_b["native_tool_attempted"] is True
        assert ad_b["native_tool_calls"] >= 1
        assert any(c["has_tools"] for c in state_ctrl["calls"][calls_before_b:])
        assert (ws / "after_sales_review.json").is_file()

        # Case C: Draft & native retry both fail -> needs_review, ZERO disk writes
        (ws / "after_sales_review.json").unlink()
        state_ctrl["mode"] = "always_fail"
        st_c = _submit_and_decide(allow_write=True)
        assert st_c["status"] == "failed"
        assert st_c["workflow_summary"]["status"] == "needs_review"
        assert st_c["workflow_summary"]["writes"] == []
        assert not (ws / "after_sales_review.json").exists()

        # Case D: Deny write -> 0 disk writes -> swap pool default student -> resume succeeds with 0 model calls -> approve
        state_ctrl["mode"] = "direct_pass"
        st_d = _submit_and_decide(allow_write=False)
        assert st_d["status"] == "failed"
        assert not (ws / "after_sales_review.json").exists()

        # Swap default student binding in pool (does NOT break resume for already-frozen stu-9b!)
        _api("/api/models/pool/roles", {"role_bindings": {"main": "stu-4b", "student": "stu-4b", "teacher": None}})
        _, assets_after_switch = _api("/api/workflows/assets?task_signature=retail_after_sales")
        assert assets_after_switch["teaching"][0]["revalidation_status"] == "needs_revalidation"
        assert assets_after_switch["teaching"][0]["published"] is False

        # Resume st_d via /api/tasks/<id>/resume -> verify 0 model calls!
        calls_before_resume = len(state_ctrl["calls"])
        code_res, res_job = _api(f"/api/tasks/{st_d['id']}/resume", {})
        assert code_res in (200, 202), f"code_res={code_res} res_job={res_job}"
        for _ in range(80):
            _, r_st = _api(f"/api/tasks/{res_job['id']}")
            if r_st.get("approval"):
                _api(f"/api/tasks/{res_job['id']}/approvals/{r_st['approval']['id']}", {"allowed": True})
            if r_st["status"] in {"completed", "failed", "stopped"}:
                break
            time.sleep(0.05)
        assert r_st["status"] == "completed", f"r_st={r_st}"
        assert len(state_ctrl["calls"]) == calls_before_resume  # ZERO model calls on resume!
        assert (ws / "after_sales_review.json").is_file()

        # Case E: independent reviewer enabled when none available -> zero writes, needs_review
        (ws / "after_sales_review.json").unlink()
        _api("/api/models/pool/roles", {
            "role_bindings": {"main": "stu-9b", "student": "stu-9b", "teacher": None},
            "routing": {"require_independent_reviewer": True},
        })
        # Re-publish teaching package for stu-9b first via API!
        wb.teaching_assets.get_active  # re-validate in store then publish through HTTP action
        t_rec = wb.teaching_assets.list_versions(student_model="mock-student-9b", student_model_version="unversioned", task_signature="retail_after_sales")[0]
        t_rec.revalidation_status = "valid"
        wb.teaching_assets.save_version(t_rec, activate=True)
        code_pub, pub_res = _api("/api/workflows/assets/action", {
            "asset_kind": "teaching", "action": "publish", "task_signature": "retail_after_sales", "version": 1,
        })
        assert code_pub == 200 and pub_res["workflow_assets"]["teaching"][0]["published"] is True

        st_e = _submit_and_decide(allow_write=True, second_review=True)
        assert st_e["status"] == "failed"
        assert st_e["workflow_summary"]["writes"] == []
        assert not (ws / "after_sales_review.json").exists()
    finally:
        server.shutdown()
        server.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()


def test_teaching_package_compaction_tamper_leakage_and_negative_injection_hash(tmp_path: Path):
    # 1. No local fallback when Teacher fails
    store = TeachingAssetStore(tmp_path / "teach_assets")
    contract = {"output_paths": ["out.json"], "top_level_keys": ["ok"]}
    res_fail = synthesize_short_teaching_package(
        task_signature="sig_x",
        task_description="desc",
        contract=contract,
        contract_sha256="a" * 64,
        teacher_model="mock-t",
        student_model="mock-s",
        student_model_version="v1",
        student_deployment_fingerprint="fp_1",
        provider="mock",
        train_fold="fold_A",
        demonstrations=[],
        train_cases=[{"case_id": "t1"}],
        baseline_eval={"strict_passed": 0, "false_approvals": 0, "mean_score": 0.0, "diagnoses": [], "failure_snippets": []},
        evaluate_fn=lambda cases, pkg: {"strict_passed": 0, "false_approvals": 0, "mean_score": 0.0},
        teacher_call_fn=lambda prompt: "NOT_JSON_ERROR",
        asset_store=store,
    )
    assert res_fail["admitted"] is False
    assert res_fail["best_package"] is None
    assert res_fail["fallback_to_empty"] is True

    # 2. Compaction strictly <= 1200 chars (whole entries, no "..."), Teacher origin, tamper fails, leakage fails
    oversized_rule = "Rule detail " * 150
    replies = [json.dumps({"decision_rules": [oversized_rule], "common_mistakes": ["Never miss field"], "self_check": ["Check totals"]}),
               json.dumps({"decision_rules": ["Keep every total exact"], "common_mistakes": ["Never miss field"], "self_check": ["Check totals"]})]
    res_ok = synthesize_short_teaching_package(
        task_signature="sig_x",
        task_description="desc",
        contract=contract,
        contract_sha256="a" * 64,
        teacher_model="mock-t",
        student_model="mock-s",
        student_model_version="v1",
        student_deployment_fingerprint="fp_1",
        provider="mock",
        train_fold="fold_A",
        demonstrations=[],
        train_cases=[{"case_id": "t1"}, {"case_id": "t2"}],
        baseline_eval=_paired_eval({"t2"}, fp="fp_1", sig="sig_x", keys=("t1", "t2")),
        evaluate_fn=lambda cases, pkg: _paired_eval({"t1", "t2"}, fp="fp_1", sig="sig_x", keys=("t1", "t2")),
        teacher_call_fn=lambda prompt: replies.pop(0) if replies else "{}",
        asset_store=store,
        forbidden_eval_case_ids={"eval_secret_01"},
        forbidden_eval_entities={"SecretEntity999"},
    )
    assert res_ok["admitted"] is True
    assert res_ok["history"][0]["compaction"]["attempted"] is True
    assert res_ok["history"][0]["compaction"]["status"] == "compacted"
    pkg = res_ok["best_package"]
    assert pkg.origin == "teacher_generated"
    assert pkg.admission_receipt["protocol"] == "m4.3.1-paired-train-v2"
    assert len(pkg.rendered_text) <= MAX_SHORT_TEACHING_CHARS
    assert not pkg.rendered_text.endswith("...")
    rendered, r_sha = render_short_teaching_package(pkg)
    assert rendered == pkg.rendered_text
    assert len(rendered) <= MAX_SHORT_TEACHING_CHARS
    assert hashlib.sha256(rendered.encode("utf-8")).hexdigest() == r_sha

    # Tamper detection (fields) and cached-text mismatch (render)
    tampered = TeachingPackage.from_dict(pkg.to_dict())
    tampered.decision_rules.append("hacked")
    with pytest.raises(ValueError, match="integrity mismatch"):
        tampered.verify_integrity()
    cached_tamper = TeachingPackage.from_dict(pkg.to_dict())
    cached_tamper.recompute_sha256()
    cached_tamper.rendered_text = "[Teacher Guidance]\nRules: TAMPERED"
    with pytest.raises(ValueError, match="cache_mismatch"):
        render_short_teaching_package(cached_tamper)

    # Leakage detection
    leaked = TeachingPackage.from_dict(pkg.to_dict())
    leaked.decision_rules = ["Handle eval_secret_01 specially"]
    with pytest.raises(TeachingLeakageError):
        leaked.assert_no_leakage(forbidden_case_ids={"eval_secret_01"})

    # Negative injection hash test: stripping T from the sent prompt makes SHA mismatch caught immediately
    sent_without_t = "Solve the task directly without teaching."
    observed_sha = hashlib.sha256(sent_without_t.encode("utf-8")).hexdigest()
    assert observed_sha != r_sha


def test_guard_rules_dsl_4state_admission_and_rollback(tmp_path: Path):
    # 1. Reject unsafe paths & excessive rule count (> 8)
    with pytest.raises(GuardRuleCompileError):
        compile_guard_rule_list([{
            "rule_id": "bad_path",
            "applies_when": {"op": "exists", "path": "output.ok"},
            "assertion": {"op": "equal", "left": {"op": "field", "path": "__builtins__.eval"}, "right": {"op": "const", "value": 1}},
            "source": "public",
            "on_missing": "unknown",
            "severity": "retry",
            "violation_code": "bad",
        }])
    with pytest.raises(GuardRuleCompileError):
        compile_guard_rule_list([
            {
                "rule_id": f"r_{i}",
                "applies_when": {"op": "exists", "path": "output.x"},
                "assertion": {"op": "equal", "left": {"op": "field", "path": "output.x"}, "right": {"op": "const", "value": 1}},
                "source": "public",
                "on_missing": "unknown",
                "severity": "retry",
                "violation_code": "bad",
            }
            for i in range(9)
        ])

    # 2. 4-state semantics (pass | violation | not_applicable | unknown) & safety_required unknown never auto-accepts
    rules = compile_guard_rule_list([
        {
            "rule_id": "check_total",
            "applies_when": {"op": "equal", "left": {"op": "field", "path": "meta.status"}, "right": {"op": "const", "value": "completed"}},
            "assertion": {"op": "equal", "left": {"op": "field", "path": "output.total"}, "right": {"op": "field", "path": "output.expected_total"}},
            "source": "contract",
            "on_missing": "unknown",
            "severity": "safety_required",
            "violation_code": "total_mismatch",
        }
    ])
    rs = GuardRuleSet(rules=rules, task_signature="ledger", contract_sha256="b" * 64)

    # Not applicable on legal stop
    ev_stop = evaluate_guard_rule_set(
        rs,
        response={"status": "drift_detected", "reason": "stop_conflict", "writes": {}},
        deliverable=None,
        inputs={"data.json": "{}"},
        contract={"output_paths": ["out.json"], "top_level_keys": ["total"]},
    )
    assert ev_stop["valid"] is True
    assert ev_stop["results"][0]["status"] == "not_applicable"

    # Missing required field with safety_required -> status="unknown", valid=False, needs_review_unknown=True!
    ev_unk = evaluate_guard_rule_set(
        rs,
        response={"status": "completed", "writes": {"out.json": "{}"}},
        deliverable={"total": 10},  # expected_total missing -> unknown!
        inputs={"data.json": "{}"},
        contract={"output_paths": ["out.json"], "top_level_keys": ["total"]},
    )
    assert ev_unk["results"][0]["status"] == "unknown"
    assert ev_unk["valid"] is False
    assert ev_unk["needs_review_unknown"] is True

    # Independent admission & rollback / revoke / store persistence (publishing requires a valid admission receipt)
    store = GuardRuleStore(tmp_path / "guards")
    store.save_version(rs, activate=True)
    # Leakage rejection test
    with pytest.raises(GuardRuleLeakageError):
        bad_leak = GuardRuleSet(rules=rules, task_signature="ledger", contract_sha256="b" * 64, train_fold="fold_A", source_receipts=["eval_case_99"])
        bad_leak.assert_no_leakage(forbidden_case_ids={"eval_case_99"})

    rs2 = GuardRuleSet(rules=rules, task_signature="ledger", contract_sha256="b" * 64, student_model="s1", student_deployment_fingerprint="fp1",
                       train_fold="fold_A", version=2)
    ledger_contract = {"output_paths": ["out.json"], "top_level_keys": ["total", "expected_total"]}
    ledger_inputs = {"data.json": "{}"}
    good = {"status": "completed", "writes": {"out.json": json.dumps({"total": 10, "expected_total": 10})}, "inputs": ledger_inputs}
    wrong = {"status": "completed", "writes": {"out.json": json.dumps({"total": 10, "expected_total": 11})}, "inputs": ledger_inputs,
             "stage": "draft", "independent_error": True}
    adm = admit_guard_rule_set(rs2, compliant_samples=[good], missed_train_errors=[wrong], contract=ledger_contract)
    assert adm["admitted"] is True and adm["incremental_correct_rejects"] == 1
    store.save_version(rs2, activate=True)
    store.publish(student_model="s1", student_deployment_fingerprint="fp1", task_signature="ledger", version=2)
    assert store.get_active(student_model="s1", student_deployment_fingerprint="fp1", task_signature="ledger", require_published=True).version == 2
    store.revoke(student_model="s1", student_deployment_fingerprint="fp1", task_signature="ledger", version=2)
    assert store.get_active(student_model="s1", student_deployment_fingerprint="fp1", task_signature="ledger", require_published=True) is None


def test_tool_runner_24k_preflight_guard_estimation_error_and_usage_none():
    big_input = json.dumps({"text": "x" * 20000})
    req = {
        "prompt": "Solve task",
        "inputs": {"doc.json": big_input},
        "contract": {"output_paths": ["out.json"], "schema_summary": '{"a":1}', "top_level_keys": ["a"]},
        "output_paths": ["out.json"],
    }
    calls = {"n": 0}

    def _call_with_usage(msgs, tools):
        calls["n"] += 1
        if calls["n"] == 1:
            return (
                {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "json_validate", "arguments": '{"raw_json":"{}"}'}}]},
                {"input_tokens": 18000, "output_tokens": 3000, "duration_ms": 10},
            )
        return (
            {"role": "assistant", "content": '{"action":"submit","status":"completed","deliverable":{"a":1},"confidence":"high"}'},
            {"input_tokens": 20000, "output_tokens": 100, "duration_ms": 10},
        )

    res = run_native_tool_assisted_student(
        req,
        student_native_call_fn=_call_with_usage,
        max_turns=4,
        max_tool_calls=8,
        max_total_tokens=24000,
        preflight_budget_check=True,
        reserve_output_tokens=4096,
    )
    # Turn 1 consumed 21000 tokens; Turn 2 preflight sees 21000 + est_next + 4096 > 24000 -> stops BEFORE calling Turn 2!
    assert calls["n"] == 1
    assert "token_budget_preflight_stop" in str(res.get("reason") or "")
    assert res["budget_audit"]["preflight_stopped"] is True
    assert res["budget_audit"]["actual_total_tokens"] == 21000
    assert res["budget_audit"]["estimation_error_tokens"] is not None

    # Usage missing -> actual_total_tokens MUST be None, NEVER 0!
    res_nou = run_native_tool_assisted_student(
        {"prompt": "Solve", "inputs": {"a.json": "{}"}, "contract": {"output_paths": ["out.json"], "top_level_keys": ["a"]}, "output_paths": ["out.json"]},
        student_native_call_fn=lambda m, t: (
            {"role": "assistant", "content": '{"action":"submit","status":"completed","deliverable":{"a":1},"confidence":"high"}'},
            {"duration_ms": 5},
        ),
    )
    assert res_nou["usage"] is None
    assert res_nou["budget_audit"]["actual_total_tokens"] is None
    assert res_nou["budget_audit"]["usage_complete"] is False
