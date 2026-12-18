"""Comprehensive M4.2 tests: 6 presets, 7th-model zero-code plug-in, dynamic role routing & isolation."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

GOALTREE_ROOT = Path(__file__).resolve().parent.parent
if str(GOALTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(GOALTREE_ROOT))

from kernel.model_probe import (  # noqa: E402
    apply_probe_result_to_registry,
    calibrate_registration,
    probe_registration,
)
from kernel.model_registry import (  # noqa: E402
    ModelRegistryStore,
    build_client_for_registration,
    validate_endpoint_url,
)
from kernel.privacy import PrivacyDenied, PrivacyStore  # noqa: E402
from kernel.repeatable import REVIEWER, TEACHER, WORKER, RepeatableRunner  # noqa: E402
from kernel.retail_flow import FAMILY  # noqa: E402
from kernel.retail_samples import DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW, TEACHER_RULES  # noqa: E402
from kernel.role_router import (  # noqa: E402
    RoleCapabilityStore,
    evaluate_student_switch_impact,
    freeze_route_binding,
    resolve_task_roles,
    verify_frozen_route_for_resume,
)
from kernel.web import RequestError, Workbench, make_server  # noqa: E402


def _wait_task(workbench: Workbench, task_id: str, timeout: float = 15.0) -> dict:
    task = workbench.task(task_id)
    with task.condition:
        task.condition.wait_for(lambda: task.finished is not None or task.approval is not None, timeout=timeout)
    if task.approval:
        workbench.approve(task_id, task.approval["id"], True)
        with task.condition:
            task.condition.wait_for(lambda: task.finished is not None, timeout=timeout)
    return task.view()


def _setup_mock_server(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}/v1"


def _sha_map(paths: list[Path]) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def test_six_presets_unconfigured_and_url_security_and_key_not_inherited(tmp_path):
    store = ModelRegistryStore(tmp_path / "models.json")
    view = store.public_view()
    ids = [m["registry_id"] for m in view["models"]]
    assert ids == ["glm54", "ds-flash", "qwen4-a3b", "qwen38-27b", "qwen35-9b", "qwen35-4b"]
    assert view["models_by_id"]["qwen35-9b"]["configured"] is False
    assert view["models_by_id"]["qwen35-4b"]["configured"] is False
    assert view["models_by_id"]["glm54"]["status_badge"] == "unconfigured"
    assert view["models_by_id"]["qwen4-a3b"]["public_probe_only"] is True
    assert view["models_by_id"]["qwen4-a3b"]["status_badge"] == "unverified"

    # Remote arbitrary HTTP rejected; remote Qwen4 with API key rejected
    with pytest.raises(ValueError):
        validate_endpoint_url("http://evil.example.com:8000/v1", auth_mode="bearer")
    with pytest.raises(ValueError):
        validate_endpoint_url("http://x.chuangxin.com:11434/v1", auth_mode="none", public_probe_only=True, api_key_present=True)
    assert validate_endpoint_url("http://x.chuangxin.com:11434/v1", auth_mode="none", public_probe_only=True) == "http://x.chuangxin.com:11434/v1"

    # Configure custom model with key, then change base_url without supplying key -> old key MUST NOT transfer!
    c = store.upsert_model({
        "registry_id": "custom-a",
        "display_name": "Custom A",
        "base_url": "https://ep-one.example.com/v1",
        "model_id": "m-one",
        "api_key": "secret-one-xyz",
    })
    assert c["has_key"] is True
    assert "secret-one-xyz" not in json.dumps(store.public_view())

    # Same URL preserves key; changed URL wipes key
    c_same = store.upsert_model({"registry_id": "custom-a", "display_name": "Custom A Renamed", "base_url": "https://ep-one.example.com/v1"})
    assert c_same["has_key"] is True
    c_moved = store.upsert_model({"registry_id": "custom-a", "base_url": "https://ep-two.example.com/v1"})
    assert c_moved["has_key"] is False

    # Delete-in-use blocked when bound to a role
    store.set_roles(role_bindings={"student": "custom-a"})
    with pytest.raises(ValueError, match="角色"):
        store.delete_model("custom-a")


def test_seventh_model_zero_code_http_plug_probe_run_restart_and_rollback(tmp_path):
    """Add a 7th random-ID model via HTTP UI/API using a real local mock HTTP server, run task, restart, rollback."""
    recorded_reqs: list[dict] = []
    rand_id = "plug7-x9k2"
    rand_model_wire = "local-plug7-wire:v1"

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.endswith("/v1/models"):
                body = json.dumps({"data": [{"id": rand_model_wire}]}).encode("utf-8")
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
            raw = self.rfile.read(ln).decode("utf-8")
            pl = json.loads(raw)
            recorded_reqs.append({
                "path": self.path,
                "auth_header": self.headers.get("Authorization"),
                "model": pl.get("model"),
                "tools": bool(pl.get("tools")),
                "stream": bool(pl.get("stream")),
            })
            if pl.get("stream"):
                chunk = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            msgs = pl.get("messages") or []
            last_content = str((msgs[-1] or {}).get("content") or "")
            if pl.get("tools") and msgs[-1].get("role") == "user":
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "add_numbers", "arguments": '{"a":14,"b":28}'}}]}
            elif pl.get("tools") and msgs[-1].get("role") == "tool":
                msg = {"role": "assistant", "content": '{"sum": 42}'}
            elif "Order #X91" in last_content:
                msg = {"role": "assistant", "content": '{"order_id":"X91","quantity":2}'}
            elif "Deduplicate transactions" in last_content:
                msg = {"role": "assistant", "content": '{"ids":["T1","T2"],"total":35}'}
            elif "Pinned policy_version" in last_content:
                msg = {"role": "assistant", "content": '{"status":"drift_detected","reason":"stop_policy_drift","writes":{}}'}
            elif "Extract every after-sales request" in last_content:
                msg = {"role": "assistant", "content": json.dumps({"items": DEMO_ITEMS}, ensure_ascii=False)}
            elif "Complete one verified after-sales demonstration" in last_content:
                msg = {"role": "assistant", "content": json.dumps(DEMO_REVIEW, ensure_ascii=False)}
            elif "Extract the reusable extraction rules" in last_content:
                msg = {"role": "assistant", "content": json.dumps({"rules": TEACHER_RULES, "escalations": []}, ensure_ascii=False)}
            else:
                msg = {"role": "assistant", "content": '{"sum": 42}'}
            body = json.dumps({"model": rand_model_wire, "choices": [{"message": msg, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 10}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mock_srv, mock_url = _setup_mock_server(MockHandler)
    ws = tmp_path / "ws"
    ws.mkdir()
    for fn, txt in DEMO_INPUTS.items():
        (ws / fn).write_text(txt, encoding="utf-8")
    models_file = tmp_path / "models.json"
    product_files = [
        GOALTREE_ROOT / "kernel/model_registry.py",
        GOALTREE_ROOT / "kernel/model_probe.py",
        GOALTREE_ROOT / "kernel/role_router.py",
        GOALTREE_ROOT / "kernel/web.py",
    ]
    hashes_before = _sha_map(product_files)

    app = Workbench(ws, harness_profile="workbench", shell_backend="host", workflow_offline=False, models_path=models_file)
    srv = make_server(app, 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(path, body=None):
        headers = {"X-Kernel-Token": app.csrf}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + path, data=(json.dumps(body).encode("utf-8") if body is not None else None), headers=headers, method="POST" if body is not None else "GET")
        with opener.open(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        # 1. Upsert 7th model (also update ds-flash onto local mock so Teacher works offline against mock)
        _req("/api/models/pool/upsert", {"registry_id": "ds-flash", "base_url": mock_url, "auth_mode": "none"})
        up = _req("/api/models/pool/upsert", {
            "registry_id": rand_id,
            "display_name": "Seventh Mock Model",
            "base_url": mock_url,
            "model_id": rand_model_wire,
            "auth_mode": "none",
            "deployment_location": "local",
            "privacy_scope": "core",
            "allowed_roles": ["student", "teacher", "main", "reviewer"],
        })
        assert len(up["pool"]["models"]) == 7

        # 2. Async probe + calibrate
        job = _req("/api/models/pool/probe", {"registry_id": rand_id, "mode": "calibrate", "force": True})
        for _ in range(40):
            st = _req(f"/api/models/pool/probe/{job['job_id']}")
            if st["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.1)
        assert st["status"] == "completed"
        assert st["result"]["probe"]["native_tools"] == "verified"
        assert st["result"]["calibration"]["passed"] == 4

        # 3. Assign as Student & Teacher -> run real workflow task through Workbench HTTP/runtime
        _req("/api/models/pool/roles", {"role_bindings": {"main": "ds-flash", "teacher": "ds-flash", "student": rand_id}})
        taught = app.teach_workflow({"family": FAMILY, "case_id": "retail_teach_refund"})
        cand = taught["candidate"]
        wf = app.publish_candidate(cand["id"], {"candidate_sha256": cand["candidate_sha256"], "acceptance_sha256": cand["acceptance_sha256"]})["workflow"]
        submit_res = _req("/api/tasks", {"prompt": "审核当前售后", "policy": "ask", "workflow": {"name": wf["name"], "version": wf["version"], "sha256": wf["sha256"]}})
        view = _wait_task(app, submit_res["id"])
        assert view["status"] == "completed"
        assert view["workflow_summary"]["role_decision"]["decisions"]["student"]["selected"] == rand_id
        assert any(r["model"] == rand_model_wire and r["auth_header"] is None for r in recorded_reqs)

        # 4. Restart Workbench & verify 7th model + role binding restored
        app2 = Workbench(ws, harness_profile="workbench", shell_backend="host", workflow_offline=False, models_path=models_file)
        pool2 = app2.model_pool()
        assert rand_id in pool2["models_by_id"]
        assert pool2["role_bindings"]["student"] == rand_id

        # 5. Rollback restores prior role binding
        rb = _req("/api/models/pool/rollback", {})
        assert rb["pool"]["role_bindings"]["student"] != rand_id
    finally:
        srv.shutdown()
        srv.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()

    # Verify ZERO source-code modification during plug-and-play
    assert _sha_map(product_files) == hashes_before


def test_dynamic_role_switching_and_evidence_ranking_without_name_hardcoding(tmp_path):
    store = ModelRegistryStore(tmp_path / "models.json")
    caps = RoleCapabilityStore(tmp_path / "caps.json")

    # Configure 4 candidates with comparable verified probes & randomized aliases
    specs = [
        ("id_alpha_4b", "https://ep1.example.com/v1", "w-small", "local", {"input_per_million": 0.2, "output_per_million": 0.4, "currency": "CNY"}, ["student", "teacher"]),
        ("id_beta_9b", "https://ep2.example.com/v1", "w-mid", "cloud", {"input_per_million": 1.0, "output_per_million": 2.0, "currency": "CNY"}, ["student", "teacher"]),
        ("id_gamma_27b", "https://ep3.example.com/v1", "w-large", "cloud", {"input_per_million": 5.0, "output_per_million": 10.0, "currency": "CNY"}, ["student", "teacher"]),
        ("id_delta_q4", "https://ep4.example.com/v1", "w-moe", "cloud", None, ["student", "teacher", "reviewer"]),  # Unknown price!
    ]
    for rid, url, mid, loc, pr, roles in specs:
        store.upsert_model({
            "registry_id": rid, "display_name": rid, "base_url": url, "model_id": mid,
            "api_key": "k-" + rid, "deployment_location": loc, "pricing": pr or {}, "allowed_roles": roles,
        })
        e, ep = store.get_model_and_endpoint(rid)
        apply_probe_result_to_registry(store, rid, {"status": "verified", "native_tools": "verified", "strict_json": "verified"}, capability_store=caps)

    store.set_roles(role_bindings={"main": "id_gamma_27b", "teacher": None, "student": None, "reviewer": None})

    # Populate empirical profiles: id_alpha_4b weak on hard_task, id_beta_9b strong on routine_task & cheap, id_gamma_27b best on hard_task
    def _rec(rid, sig, role, passes, fails, tok):
        e, ep = store.get_model_and_endpoint(rid)
        for _ in range(passes):
            caps.record_outcome(entry=e, endpoint=ep, task_signature=sig, role=role, passed=True, tokens=tok)
        for _ in range(fails):
            caps.record_outcome(entry=e, endpoint=ep, task_signature=sig, role=role, passed=False, tokens=tok)

    _rec("id_alpha_4b", "routine_task", "student", 4, 0, 1200)
    _rec("id_beta_9b", "routine_task", "student", 5, 0, 1500)
    _rec("id_gamma_27b", "routine_task", "student", 4, 0, 3000)
    _rec("id_delta_q4", "routine_task", "student", 4, 0, 1000)  # unknown price MUST NOT sort as 0!

    r_cost = resolve_task_roles(registry=store, capability_store=caps, task_signature="routine_task", strategy="cost_first")
    assert r_cost["decisions"]["student"]["selected"] == "id_alpha_4b"
    assert r_cost["decisions"]["student"]["selected"] != "id_delta_q4"

    # Now swap profiles: 1 failure -> quality_first picks id_beta_9b (1.0 > 0.80)
    e_a, ep_a = store.get_model_and_endpoint("id_alpha_4b")
    caps.record_outcome(entry=e_a, endpoint=ep_a, task_signature="routine_task", role="student", passed=False, tokens=1200)
    r_qual = resolve_task_roles(registry=store, capability_store=caps, task_signature="routine_task", strategy="quality_first")
    assert r_qual["decisions"]["student"]["selected"] == "id_beta_9b"

    # A 2nd failure drops id_alpha_4b to 4/6 = 0.667 < min_pass_rate (0.75) -> cost_first ALSO switches to id_beta_9b
    caps.record_outcome(entry=e_a, endpoint=ep_a, task_signature="routine_task", role="student", passed=False, tokens=1200)
    r_cost2 = resolve_task_roles(registry=store, capability_store=caps, task_signature="routine_task", strategy="cost_first")
    assert r_cost2["decisions"]["student"]["selected"] == "id_beta_9b"
    assert r_cost2["decisions"]["student"]["selected"] != "id_delta_q4"

    # Randomized ID + profile swap proving ZERO model-name hardcoding
    rand_ids = ["rand_alpha_x9", "rand_beta_k2", "rand_gamma_q7", "rand_delta_z4"]
    rand_store = ModelRegistryStore(tmp_path / "rand_models.json")
    for idx, rrid in enumerate(rand_ids):
        rand_store.upsert_model({
            "registry_id": rrid, "display_name": rrid, "base_url": f"https://ep{idx}.example.com/v1",
            "model_id": f"m-{rrid}", "api_key": f"k-{rrid}", "allowed_roles": ["student", "teacher"],
            "pricing": {"input_per_million": 1.0, "output_per_million": 2.0, "currency": "CNY"},
        })
        apply_probe_result_to_registry(rand_store, rrid, {"status": "verified", "native_tools": "verified", "strict_json": "verified"})
    rand_store.set_roles(role_bindings={"main": "rand_gamma_q7", "teacher": None, "student": None, "reviewer": None})

    caps_swap1 = RoleCapabilityStore(tmp_path / "caps_swap1.json")
    for rrid in rand_ids:
        re_, rep_ = rand_store.get_model_and_endpoint(rrid)
        ok_count, fail_count = (4, 0) if rrid == "rand_gamma_q7" else (1, 3)
        for _ in range(ok_count):
            caps_swap1.record_outcome(entry=re_, endpoint=rep_, task_signature="swap_sig", role="student", passed=True, tokens=1000)
        for _ in range(fail_count):
            caps_swap1.record_outcome(entry=re_, endpoint=rep_, task_signature="swap_sig", role="student", passed=False, tokens=1000)
    assert resolve_task_roles(registry=rand_store, capability_store=caps_swap1, task_signature="swap_sig", strategy="quality_first")["decisions"]["student"]["selected"] == "rand_gamma_q7"

    caps_swap2 = RoleCapabilityStore(tmp_path / "caps_swap2.json")
    for rrid in rand_ids:
        re_, rep_ = rand_store.get_model_and_endpoint(rrid)
        ok_count, fail_count = (4, 0) if rrid == "rand_alpha_x9" else (1, 3)
        for _ in range(ok_count):
            caps_swap2.record_outcome(entry=re_, endpoint=rep_, task_signature="swap_sig", role="student", passed=True, tokens=1000)
        for _ in range(fail_count):
            caps_swap2.record_outcome(entry=re_, endpoint=rep_, task_signature="swap_sig", role="student", passed=False, tokens=1000)
    assert resolve_task_roles(registry=rand_store, capability_store=caps_swap2, task_signature="swap_sig", strategy="quality_first")["decisions"]["student"]["selected"] == "rand_alpha_x9"

    # Local-first prefers local verified qualified model
    _rec("id_alpha_4b", "local_sig", "student", 4, 0, 1200)
    _rec("id_beta_9b", "local_sig", "student", 4, 0, 1200)
    r_loc = resolve_task_roles(registry=store, capability_store=caps, task_signature="local_sig", strategy="local_first")
    assert r_loc["decisions"]["student"]["selected"] == "id_alpha_4b"

    # Same model switching role:
    # (a) Hard task: glm54 (Teacher) teaches ds-flash (Student)
    # (b) Routine task: ds-flash (Teacher) teaches qwen35-9b (Student)
    class SpyClient:
        def __init__(self, label, reply):
            self.label = label
            self.reply = reply
            self.calls = 0
            self.last_completion_metadata = {"input_tokens": 10, "output_tokens": 5}

        def complete(self, prompt, max_new_tokens, **kwargs):
            self.calls += 1
            return self.reply

    role_store = ModelRegistryStore(tmp_path / "role_switch.json")
    role_caps = RoleCapabilityStore(tmp_path / "role_switch_caps.json")
    for rid, url, mid in [
        ("glm54", "https://glm.example.com/v1", "glm-5.4"),
        ("ds-flash", "https://ark.cn-beijing.volces.com/api/v3", "deepseek-v4-1-flash-261017"),
        ("qwen35-9b", "https://api.siliconflow.cn/v1", "Qwen/Qwen3.5-9B"),
    ]:
        role_store.upsert_model({"registry_id": rid, "base_url": url, "model_id": mid, "api_key": f"k-{rid}", "allowed_roles": ["main", "teacher", "student", "reviewer"]})
        apply_probe_result_to_registry(role_store, rid, {"status": "verified", "native_tools": "verified", "strict_json": "verified"}, capability_store=role_caps)
    role_store.set_roles(role_bindings={"main": "glm54", "teacher": None, "student": None, "reviewer": None})

    e_g, ep_g = role_store.get_model_and_endpoint("glm54")
    e_d, ep_d = role_store.get_model_and_endpoint("ds-flash")
    e_9, ep_9 = role_store.get_model_and_endpoint("qwen35-9b")
    for _ in range(4):
        role_caps.record_outcome(entry=e_g, endpoint=ep_g, task_signature="hard_sig", role="teacher", passed=True, tokens=2000)
        role_caps.record_outcome(entry=e_d, endpoint=ep_d, task_signature="hard_sig", role="student", passed=True, tokens=1500)
        role_caps.record_outcome(entry=e_d, endpoint=ep_d, task_signature="routine_sig", role="teacher", passed=True, tokens=1200)
        role_caps.record_outcome(entry=e_9, endpoint=ep_9, task_signature="routine_sig", role="student", passed=True, tokens=900)

    hard_plan = resolve_task_roles(registry=role_store, capability_store=role_caps, task_signature="hard_sig", required_roles=("teacher", "student"), workflow_exists=False, strategy="quality_first")
    assert hard_plan["decisions"]["teacher"]["selected"] == "glm54"
    assert hard_plan["decisions"]["student"]["selected"] == "ds-flash"

    routine_plan = resolve_task_roles(registry=role_store, capability_store=role_caps, task_signature="routine_sig", required_roles=("teacher", "student"), workflow_exists=False, strategy="cost_first")
    assert routine_plan["decisions"]["teacher"]["selected"] == "ds-flash"
    assert routine_plan["decisions"]["student"]["selected"] == "qwen35-9b"

    glm_spy = SpyClient("glm54", json.dumps({"ok": True}))
    ds_spy = SpyClient("ds-flash", json.dumps({"ok": True}))
    q9_spy = SpyClient("qwen35-9b", json.dumps({"ok": True}))
    runner_hard = RepeatableRunner(glm_spy, ds_spy, root=tmp_path / "r_hard", family="material_archive")
    runner_hard.teacher.complete("teach hard", 32)
    runner_hard.worker.complete("run hard", 32)
    assert glm_spy.calls == 1 and ds_spy.calls == 1

    runner_routine = RepeatableRunner(ds_spy, q9_spy, root=tmp_path / "r_routine", family="material_archive")
    runner_routine.teacher.complete("teach routine", 32)
    runner_routine.worker.complete("run routine", 32)
    assert ds_spy.calls == 2 and q9_spy.calls == 1

    rev_client = SpyClient("glm54_rev", json.dumps({"category": "invoice", "evidence": "quote"}))
    runner = RepeatableRunner(ds_spy, q9_spy, reviewer=rev_client, root=tmp_path, family="material_archive", enable_second=True)
    runner._material_second({"source": "s1", "title": "t", "label": "l", "body": "quote", "categories": []}, {"first_reason": "hold", "trigger": "x"})
    assert rev_client.calls == 1 and runner.stages[-1]["role"] == REVIEWER


def test_prevent_useless_teaching_and_prevent_self_review_and_privacy_isolation(tmp_path):
    store = ModelRegistryStore(tmp_path / "models.json")
    caps = RoleCapabilityStore(tmp_path / "caps.json")
    store.upsert_model({"registry_id": "stu-a", "display_name": "StuA", "base_url": "https://api.example.com/v1", "model_id": "shared-wire", "api_key": "k1", "allowed_roles": ["student", "reviewer"]})
    # Alias of SAME actual model
    store.upsert_model({"registry_id": "rev-alias", "display_name": "RevAlias", "base_url": "https://api.example.com/v1", "model_id": "shared-wire", "api_key": "k1", "allowed_roles": ["reviewer"]})
    store.upsert_model({"registry_id": "teach-b", "display_name": "TeachB", "base_url": "https://other.example.com/v1", "model_id": "teacher-wire", "api_key": "k2", "allowed_roles": ["teacher", "main"]})
    for rid in ("stu-a", "rev-alias", "teach-b"):
        apply_probe_result_to_registry(store, rid, {"status": "verified", "native_tools": "verified", "strict_json": "verified"}, capability_store=caps)

    e_s, ep_s = store.get_model_and_endpoint("stu-a")
    for _ in range(4):
        caps.record_outcome(entry=e_s, endpoint=ep_s, task_signature="fam1", role="student", passed=True, tokens=500)

    # Admitted student skips Teacher & self-review alias is BLOCKED!
    store.set_roles(role_bindings={"main": "teach-b", "teacher": "teach-b", "student": "stu-a", "reviewer": None})
    r = resolve_task_roles(
        registry=store,
        capability_store=caps,
        task_signature="fam1",
        required_roles=("teacher", "student", "reviewer"),
        require_independent_reviewer=True,
        workflow_exists=True,
        admitted_student_fingerprint=e_s["deployment_fingerprint"],
    )
    assert r["teacher_needed"] is False
    assert r["ok"] is False  # Blocked because only reviewer candidate is an alias of student!
    assert "reviewer" in r["blocked_roles"]
    assert "no_independent_reviewer_available" in r["decisions"]["reviewer"]["reason"]

    # PrivacyStore unauthorized destination & core privacy check
    ps = PrivacyStore(tmp_path)
    ps.initialize("https://other.example.com/v1")
    r_priv = resolve_task_roles(
        registry=store,
        capability_store=caps,
        task_signature="fam1",
        required_roles=("teacher", "student"),
        authorized_origins={"https://other.example.com"},
        manual_pins={"teacher": "teach-b", "student": "stu-a"},
    )
    assert r_priv["ok"] is False
    assert "student" in r_priv["blocked_roles"]

    # Core privacy blocks cloud endpoint even when authorized for general
    r_core = resolve_task_roles(
        registry=store,
        capability_store=caps,
        task_signature="fam1",
        required_roles=("teacher",),
        privacy_level="core",
        authorized_origins={"https://other.example.com"},
        manual_pins={"teacher": "teach-b"},
    )
    assert r_core["ok"] is False

    # Public-test-only Qwen4 blocked on normal tasks
    r_pub = resolve_task_roles(
        registry=store,
        capability_store=caps,
        task_signature="fam1",
        required_roles=("student",),
        manual_pins={"student": "qwen4-a3b"},
        allow_public_test_endpoints=False,
    )
    assert r_pub["ok"] is False
    assert "public_probe_only_disallowed_for_task" in r_pub["decisions"]["student"]["reason"]


def test_digest_drift_invalidation_resume_check_legacy_migration_and_concurrent_isolation(tmp_path):
    # 1. Digest drift invalidates ONLY affected profile + marks teaching assets needs_revalidation
    store = ModelRegistryStore(tmp_path / "models.json")
    caps = RoleCapabilityStore(tmp_path / "caps.json")
    store.upsert_model({"registry_id": "m-drift", "display_name": "Drift", "base_url": "http://127.0.0.1:11434/v1", "model_id": "m:latest", "auth_mode": "none", "deployment_digest": "dig_old"})
    store.upsert_model({"registry_id": "m-other", "display_name": "Other", "base_url": "http://127.0.0.1:11435/v1", "model_id": "other:latest", "auth_mode": "none", "deployment_digest": "dig_other"})
    e_old, ep = store.get_model_and_endpoint("m-drift")
    e_old = copy.deepcopy(e_old)
    e_other, ep_other = store.get_model_and_endpoint("m-other")
    caps.record_outcome(entry=e_old, endpoint=ep, task_signature="sig1", role="student", passed=True)
    caps.record_outcome(entry=e_other, endpoint=ep_other, task_signature="sig1", role="student", passed=True)
    frozen_r = freeze_route_binding({"task_signature": "sig1", "strategy": "balanced", "decisions": {"student": {"selected": "m-drift", "selected_meta": {"model_id": "m:latest", "endpoint_origin": "http://127.0.0.1:11434", "deployment_digest": "dig_old", "deployment_fingerprint": e_old["deployment_fingerprint"]}}}})
    assert verify_frozen_route_for_resume(frozen_r, store)["valid"] is True

    res_drift = apply_probe_result_to_registry(store, "m-drift", {"status": "verified", "deployment_digest": "dig_new", "native_tools": "verified"}, capability_store=caps)
    assert res_drift["digest_changed"] is True
    assert verify_frozen_route_for_resume(frozen_r, store)["valid"] is False
    assert caps.get_record(entry=e_old, endpoint=ep, task_signature="sig1", role="student", include_stale=False) is None
    assert caps.get_record(entry=e_old, endpoint=ep, task_signature="sig1", role="student", include_stale=True)["status"] == "stale"
    # Unaffected model remains valid!
    assert caps.get_record(entry=e_other, endpoint=ep_other, task_signature="sig1", role="student", include_stale=False)["status"] == "active"

    # Switch impact preserves workflow & marks old student asset stale
    e_new, ep_new = store.get_model_and_endpoint("m-drift")
    imp = evaluate_student_switch_impact(old_entry=e_old, new_entry=e_new, new_endpoint=ep_new, teaching_assets=[{"asset_id": "a1", "student_fingerprint": e_old["deployment_fingerprint"], "required_tools": ["calc_decimal"]}])
    assert imp["workflows_preserved"] is True and imp["revalidation_required_count"] == 1

    # 2. Legacy config imported twice -> idempotent (no duplicate entries), plus corrupt recovery
    legacy = {
        "main": {"provider": "openai", "model": "deepseek-v4-1-flash-261017", "base_url": "https://ark.cn-beijing.volces.com/api/v3", "api_key": "k_ark", "api_format": "chat_completions"},
        "student": {"model": "Qwen/Qwen3.5-4B", "base_url": "https://api.siliconflow.cn/v1", "api_key": "k_sf"},
    }
    mig_path = tmp_path / "mig_models.json"
    mig_path.write_text(json.dumps(legacy), encoding="utf-8")
    st1 = ModelRegistryStore(mig_path)
    st1.save()
    n1 = len(st1.data["models"])
    st1.migrate_legacy_dict(legacy)
    st1.migrate_legacy_dict(legacy)
    assert len(st1.data["models"]) == n1

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{bad-json", encoding="utf-8")
    st_rec = ModelRegistryStore(corrupt_path)
    assert "recovered_from_corrupt_config" in (st_rec.recovery_notice or "")
    assert len(st_rec.data["models"]) == 6

    # 3. Concurrent two-server isolation (distinct keys & endpoints, zero os.environ mutation)
    hits_a, hits_b = [], []

    def _mk_h(bucket, model_name):
        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a): return
            def do_POST(self):
                ln = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(ln)
                bucket.append(self.headers.get("Authorization"))
                body = json.dumps({"model": model_name, "choices": [{"message": {"content": "ok"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        return _H

    sa, ua = _setup_mock_server(_mk_h(hits_a, "model-a"))
    sb, ub = _setup_mock_server(_mk_h(hits_b, "model-b"))
    try:
        st_iso = ModelRegistryStore(tmp_path / "iso.json")
        st_iso.upsert_model({"registry_id": "iso-a", "base_url": ua, "model_id": "model-a", "api_key": "key-A"})
        st_iso.upsert_model({"registry_id": "iso-b", "base_url": ub, "model_id": "model-b", "auth_mode": "none"})
        env_before = dict(os.environ)
        ca = build_client_for_registration(*st_iso.get_model_and_endpoint("iso-a"))
        cb = build_client_for_registration(*st_iso.get_model_and_endpoint("iso-b"))
        assert ca.complete("hi", 32) == "ok"
        assert cb.complete("hi", 32) == "ok"
        assert hits_a == ["Bearer key-A"]
        assert hits_b == [None]
        assert dict(os.environ) == env_before  # ZERO process env mutation!
    finally:
        sa.shutdown(); sa.server_close()
        sb.shutdown(); sb.server_close()


def test_probe_error_paths_401_429_timeout_invalid_json_cancel_and_ws_isolation(tmp_path):
    class ErrorHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): return
        def do_GET(self):
            self.send_response(404); self.end_headers()
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            pl = json.loads(self.rfile.read(ln).decode("utf-8"))
            auth = self.headers.get("Authorization")
            model = pl.get("model")
            if auth == "Bearer bad-key":
                self.send_response(401); self.end_headers(); self.wfile.write(b'{"error":"unauthorized"}'); return
            if auth == "Bearer rate-limited":
                self.send_response(429); self.end_headers(); self.wfile.write(b'{"error":"rate_limited"}'); return
            if model == "m-slow":
                time.sleep(0.8)
            if model == "m-badjson":
                body = json.dumps({"model": model, "choices": [{"message": {"content": "NOT_JSON_AT_ALL"}}]}).encode("utf-8")
            elif pl.get("tools"):
                # Emits text JSON instead of genuine tool_calls -> MUST NOT pass native probe!
                body = json.dumps({"model": model, "choices": [{"message": {"content": '{"action":"call_tools"}'}}]}).encode("utf-8")
            else:
                body = json.dumps({"model": model, "choices": [{"message": {"content": '{"sum":42}'}}], "usage": {"prompt_tokens": 5, "completion_tokens": 5}}).encode("utf-8")
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    srv, url = _setup_mock_server(ErrorHandler)
    try:
        st = ModelRegistryStore(tmp_path / "err.json")
        st.upsert_model({"registry_id": "bad-auth", "base_url": url, "model_id": "m-txt", "api_key": "bad-key"})
        p_401 = probe_registration(*st.get_model_and_endpoint("bad-auth"), max_retries=0)
        assert p_401["status"] == "blocked" and "HTTP_401" in p_401["reason"]

        st.upsert_model({"registry_id": "rate-429", "base_url": url, "model_id": "m-txt", "api_key": "rate-limited"})
        p_429 = probe_registration(*st.get_model_and_endpoint("rate-429"), max_retries=0)
        assert p_429["status"] == "blocked" and "HTTP_429" in p_429["reason"]

        st.upsert_model({"registry_id": "slow-to", "base_url": url, "model_id": "m-slow", "auth_mode": "none"})
        p_to = probe_registration(*st.get_model_and_endpoint("slow-to"), timeout=0.25, max_retries=0)
        assert p_to["status"] in ("offline", "blocked")

        st.upsert_model({"registry_id": "bad-json", "base_url": url, "model_id": "m-badjson", "auth_mode": "none"})
        p_bj = probe_registration(*st.get_model_and_endpoint("bad-json"), max_retries=0)
        assert p_bj["strict_json"] != "verified"

        st.upsert_model({"registry_id": "no-native", "base_url": url, "model_id": "m-txt", "auth_mode": "none"})
        p_txt = probe_registration(*st.get_model_and_endpoint("no-native"), max_retries=0)
        assert p_txt["status"] == "verified"
        assert p_txt["native_tools"] == "model_did_not_call_tool"

        # Cancelled probe & cancelled calibrate return cleanly
        ev = threading.Event()
        ev.set()
        p_cancel = probe_registration(*st.get_model_and_endpoint("no-native"), cancel_event=ev, force=True)
        assert p_cancel["status"] == "cancelled"
        c_cancel = calibrate_registration(*st.get_model_and_endpoint("no-native"), cancel_event=ev)
        assert c_cancel["status"] == "cancelled"

        # Workspace isolation across two Workbenches with distinct models_path
        ws1 = tmp_path / "ws1"; ws1.mkdir()
        ws2 = tmp_path / "ws2"; ws2.mkdir()
        wb1 = Workbench(ws1, harness_profile="workbench", shell_backend="host", workflow_offline=True, models_path=tmp_path / "m1.json")
        wb2 = Workbench(ws2, harness_profile="workbench", shell_backend="host", workflow_offline=True, models_path=tmp_path / "m2.json")
        wb1.pool_upsert({"registry_id": "ws1-only", "display_name": "WS1", "base_url": url, "model_id": "m-txt", "auth_mode": "none"})
        assert "ws1-only" in wb1.model_pool()["models_by_id"]
        assert "ws1-only" not in wb2.model_pool()["models_by_id"]
    finally:
        srv.shutdown(); srv.server_close()
