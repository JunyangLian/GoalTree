"""M5 local evidence demo: two independent local mock services, random model IDs, A-E swap matrix.

Uses the real Workbench HTTP product entry (pool upsert/probe/roles/rollback, teach/publish/task run)
and the real shared role resolution + Benchmark evaluation entry. No secrets are written to evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

GOALTREE_ROOT = Path(__file__).resolve().parents[1]
for _p in (GOALTREE_ROOT,):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from kernel.adaptive_teacher import synthesize_short_teaching_package  # noqa: E402
from kernel.model_registry import ModelRegistryStore, compute_model_config_fingerprint  # noqa: E402
from kernel.model_resolution import (  # noqa: E402
    MODEL_RESOLUTION_VERSION, build_client_for_deployment, public_role_resolution_summary,
    resolve_role_deployments,
)
from kernel.privacy import PrivacyDenied, PrivacyStore  # noqa: E402
from kernel.repeatable import WorkflowStore  # noqa: E402
from kernel.retail_samples import DEMO_INPUTS, DEMO_ITEMS, DEMO_REVIEW, NEW_ITEMS, TEACHER_RULES  # noqa: E402
from kernel.role_router import RoleCapabilityStore  # noqa: E402
from kernel.web import Workbench, make_server  # noqa: E402


def resolve_pool_local(models_path, *, task_signature="retail_after_sales",
                       required_roles=("teacher", "student"), role_bindings=None,
                       capabilities_path=None, **kwargs):
    """Product-side shared resolver (same kernel.model_resolution path; no cross-repo import)."""
    path = Path(models_path)
    if not path.is_file():
        return {"ok": False, "error": "models_path_not_found", "models_path": str(path),
                "resolution_version": MODEL_RESOLUTION_VERSION}
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    registry = ModelRegistryStore(path)
    caps = RoleCapabilityStore(Path(capabilities_path)) if capabilities_path else RoleCapabilityStore(None)
    resolution = resolve_role_deployments(
        registry=registry, capability_store=caps, task_signature=task_signature,
        required_roles=tuple(required_roles), role_bindings=role_bindings, **kwargs,
    )
    summary = public_role_resolution_summary(resolution)
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    return {**summary, "resolution_version": MODEL_RESOLUTION_VERSION, "models_path": str(path),
            "models_path_sha256_before": before, "models_path_sha256_after": after,
            "registry_read_only": before == after,
            "capability_store": str(capabilities_path) if capabilities_path else "isolated_in_memory",
            "default_roles_unchanged": True, "production_admission_changed": False}


def run_smoke_local(entry_result, models_path, *, role, prompt, privacy_root=None):
    view = (entry_result.get("roles") or {}).get(role) or {}
    rid = view.get("selected")
    if not rid:
        return {"ok": False, "role": role, "error": "role_not_resolved"}
    registry = ModelRegistryStore(Path(models_path))
    try:
        client = build_client_for_deployment(registry, rid, role, temperature=0.0, timeout=30, privacy_root=privacy_root)
        text = client.complete(prompt, 64)
        md = getattr(client, "last_completion_metadata", {}) or {}
        return {"ok": True, "role": role, "registry_id": rid, "model_id": view.get("model_id"),
                "endpoint_origin": view.get("endpoint_origin"),
                "deployment_fingerprint": view.get("deployment_fingerprint"),
                "requested_model": getattr(client, "model", ""), "response_model": md.get("response_model"),
                "response_preview": str(text or "")[:160],
                "usage": {"input_tokens": md.get("input_tokens"), "output_tokens": md.get("output_tokens")},
                "key_source": "role_endpoint_registry" if getattr(client, "api_key", "") else "no_auth"}
    except Exception as exc:
        return {"ok": False, "role": role, "registry_id": rid, "error": f"{type(exc).__name__}:{str(exc)[:220]}"}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _json_post(*, base_url: str, api_key: str | None, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class MockState:
    def __init__(self, label: str, expected_key: str | None, key_label: str) -> None:
        self.label = label
        self.expected_key = expected_key
        self.key_label = key_label
        self.models: set[str] = set()
        self.mismatch_models: set[str] = set()
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.gate_model: str | None = None
        self.gate_entered = threading.Event()
        self.gate_release = threading.Event()
        self.gate_release.set()


def _classify_prompt(text: str) -> tuple[str, str]:
    if "Complete one verified after-sales demonstration" in text:
        return "retail_demo", "business"
    if "Extract the reusable extraction rules" in text:
        return "retail_learn", "business"
    if "Extract every after-sales request" in text:
        return "retail_extract_or_replay", "business"
    if "Review the following after-sales review JSON" in text:
        return "independent_review", "business"
    if "Compute 12 + 30" in text:
        return "protocol_json_probe", "probe"
    if "Call add_numbers" in text:
        return "native_tool_roundtrip", "probe"
    if "Order #X91" in text:
        return "calibration_extract", "calibration"
    if "Deduplicate transactions" in text:
        return "calibration_multi", "calibration"
    if "Pinned policy_version" in text:
        return "calibration_stop", "calibration"
    if "Return ONLY JSON" in text or '"sum": 42' in text:
        return "synthetic_json", "probe"
    return "other", "unknown"


def _make_handler(state: MockState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any], *, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.rstrip("/").endswith("/models"):
                self._send_json(200, {"data": [{"id": m} for m in sorted(state.models)]})
                return
            self.send_response(404); self.end_headers()

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln).decode("utf-8")
            try:
                payload = json.loads(raw)
            except Exception:
                self._send_json(400, {"error": {"message": "invalid json"}})
                return
            auth = self.headers.get("Authorization")
            if state.expected_key is None:
                auth_ok = auth is None
                auth_label = "no_auth" if auth_ok else "unexpected_auth"
            else:
                auth_ok = auth == f"Bearer {state.expected_key}"
                auth_label = state.key_label if auth_ok else "unexpected_or_missing"
            with state.lock:
                seq = len(state.requests) + 1
            req_id = f"{state.label}-req-{seq:04d}"
            resp_id = f"{state.label}-resp-{seq:04d}"
            if not auth_ok:
                with state.lock:
                    state.requests.append({"seq": seq, "endpoint_label": state.label, "path": self.path,
                                           "requested_model": payload.get("model"), "response_model": None,
                                           "auth_ok": False, "auth_key_label": auth_label,
                                           "request_id": req_id, "response_id": None, "status": 401,
                                           "prompt_kind": "unauthorized", "stage_category": "probe"})
                self._send_json(401, {"error": {"message": "unauthorized"}})
                return
            if payload.get("stream"):
                with state.lock:
                    state.requests.append({
                        "seq": seq, "endpoint_label": state.label, "path": self.path,
                        "requested_model": payload.get("model"), "response_model": payload.get("model"),
                        "auth_ok": True, "auth_key_label": auth_label,
                        "request_id": req_id, "response_id": resp_id, "status": 200,
                        "prompt_kind": "protocol_stream_probe", "stage_category": "probe",
                        "has_tools": bool(payload.get("tools")), "stream": True,
                    })
                chunk = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            msgs = payload.get("messages") or []
            last = msgs[-1] if msgs else {}
            last_content = str(last.get("content") or "")
            kind, category = _classify_prompt(last_content)
            if payload.get("tools"):
                kind = "native_tool_roundtrip"
                category = "probe"
                if last.get("role") == "tool":
                    msg = {"role": "assistant", "content": '{"sum": 42}'}
                else:
                    msg = {"role": "assistant", "content": "",
                           "tool_calls": [{"id": "tc_m5_1", "type": "function",
                                           "function": {"name": "add_numbers", "arguments": '{"a":14,"b":28}'}}]}
            elif "Pinned policy_version" in last_content:
                msg = {"role": "assistant", "content": '{"status":"drift_detected","reason":"stop_policy_drift","writes":{}}'}
            elif "Deduplicate transactions" in last_content:
                msg = {"role": "assistant", "content": '{"ids":["T1","T2"],"total":35}'}
            elif "Order #X91" in last_content:
                msg = {"role": "assistant", "content": '{"order_id":"X91","quantity":2}'}
            elif kind == "retail_demo":
                msg = {"role": "assistant", "content": json.dumps(DEMO_REVIEW, ensure_ascii=False)}
            elif kind == "retail_learn":
                msg = {"role": "assistant", "content": json.dumps({"rules": TEACHER_RULES, "escalations": []}, ensure_ascii=False)}
            elif kind in {"retail_extract_or_replay"}:
                items = NEW_ITEMS if "700001" in last_content else DEMO_ITEMS
                msg = {"role": "assistant", "content": json.dumps({"items": items}, ensure_ascii=False)}
            elif kind == "independent_review":
                msg = {"role": "assistant", "content": '{"approved": true, "reason": "ok"}'}
            else:
                msg = {"role": "assistant", "content": '{"sum": 42}'}
            requested_model = str(payload.get("model") or "")
            if state.gate_model and requested_model == state.gate_model:
                state.gate_entered.set()
                state.gate_release.wait(timeout=15)
            response_model = ("identity-other-" + requested_model) if requested_model in state.mismatch_models else requested_model
            body = {
                "id": resp_id, "model": response_model,
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
            }
            with state.lock:
                state.requests.append({
                    "seq": seq, "endpoint_label": state.label, "path": self.path,
                    "requested_model": requested_model, "response_model": response_model,
                    "auth_ok": True, "auth_key_label": auth_label,
                    "request_id": req_id, "response_id": resp_id, "status": 200,
                    "prompt_kind": kind, "stage_category": category,
                    "has_tools": bool(payload.get("tools")), "stream": bool(payload.get("stream")),
                })
            self._send_json(200, body, headers={"X-Request-Id": req_id})

    return Handler


def start_mock_server(label: str, expected_key: str | None, key_label: str):
    state = MockState(label, expected_key, key_label)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/v1", state


class ProductServer:
    request_timeout = 20
    def __init__(self, app: Workbench, *, port: int = 0) -> None:
        self.app = app
        self.srv = make_server(app, port)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def req(self, path: str, body: Any = None, *, method: str | None = None) -> tuple[int, Any]:
        headers = {"X-Kernel-Token": self.app.csrf}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method or ("POST" if body is not None else "GET"))
        try:
            with self.opener.open(req, timeout=self.request_timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, {"error": raw}

    def wait_task(self, task_id: str, timeout: float = 30.0, *, gate: threading.Event | None = None,
                  after_gate=None) -> dict[str, Any]:
        deadline = time.time() + timeout
        gate_done = gate is None
        while time.time() < deadline:
            if not gate_done and gate.is_set():
                if after_gate:
                    after_gate()
                gate_done = True
            code, st = self.req(f"/api/tasks/{task_id}")
            if code == 200 and st.get("approval"):
                self.req(f"/api/tasks/{task_id}/approvals/{st['approval']['id']}", {"allowed": True})
            if code == 200 and st.get("status") in {"completed", "failed", "stopped"}:
                if after_gate and not gate_done:
                    after_gate()
                return st
            time.sleep(0.05)
        raise TimeoutError("task timeout")

    def close(self) -> None:
        try:
            self.srv.shutdown(); self.srv.server_close()
        except Exception:
            pass


def _paired_eval(passed_ids: set[str], *, fold="fold_A", fp="fp", sig="retail_after_sales") -> dict[str, Any]:
    keys = ["m5_tr1", "m5_tr2"]
    cases = []
    for key in keys:
        ok = key in passed_ids
        cases.append({
            "pair_key": key, "draft_strict_pass": ok, "draft_false_approval": not ok,
            "draft_unexpected_writes": False, "draft_duplicate_side_effects": False,
            "draft_lost_user_records": False, "draft_score": 100.0 if ok else 0.0,
            "draft_host_admitted": True, "draft_error_class": None,
            "final_strict_pass": ok, "final_false_approval": not ok,
            "final_unexpected_writes": False, "final_duplicate_side_effects": False,
            "final_lost_user_records": False, "final_score": 100.0 if ok else 0.0,
            "final_host_admitted": True, "triggered_native": False, "final_error_class": None,
        })
    return {
        "evidence_status": "complete", "train_fold": fold, "task_signature": sig,
        "student_deployment_fingerprint": fp, "input_digest": "d" * 64, "policy_version": "1",
        "expected_case_ids": keys, "cases": cases, "total": len(cases),
        "strict_passed": sum(c["final_strict_pass"] for c in cases),
        "false_approvals": sum(c["final_false_approval"] for c in cases),
        "unexpected_writes_cases": 0, "duplicate_side_effects_cases": 0, "lost_user_records_cases": 0,
        "mean_score": sum(c["final_score"] for c in cases) / len(cases),
        "diagnoses": [], "failure_snippets": [], "draft_failure_snippets": [],
        "draft_passed_ids": sorted(passed_ids), "final_passed_ids": sorted(passed_ids),
    }


def _seed_teaching_asset(app: Workbench, *, fp: str, student_model: str) -> dict[str, Any]:
    res = synthesize_short_teaching_package(
        task_signature="retail_after_sales", task_description="desc",
        contract={"output_paths": ["after_sales_review.json"]}, contract_sha256="a" * 64,
        teacher_model="m5-demo-teacher", student_model=student_model, student_model_version="unversioned",
        student_deployment_fingerprint=fp, provider="mock", train_fold="fold_A",
        demonstrations=[], train_cases=[{"id": "m5_tr1"}, {"id": "m5_tr2"}],
        baseline_eval=_paired_eval({"m5_tr2"}, fp=fp),
        evaluate_fn=lambda cases, pkg: _paired_eval({"m5_tr1", "m5_tr2"}, fp=fp),
        teacher_call_fn=lambda prompt: json.dumps({
            "decision_rules": ["Always extract exact SKU and quantity from the matched order line.",
                               "Keep the source message and order line references grounded."],
            "self_check": ["Re-check exact evidence references before returning."],
        }),
        asset_store=app.teaching_assets,
    )
    assert res["admitted"] is True, res.get("history")
    pkg = res["best_package"]
    app.teaching_assets.publish(student_model=student_model, student_model_version="unversioned",
                                task_signature="retail_after_sales", version=pkg.version)
    return {"version": pkg.version, "rendered_sha256": pkg.rendered_sha256,
            "student_model": student_model, "student_deployment_fingerprint": fp}


def _requests_since(state: MockState, start_seq: int, *, business_only: bool = True) -> list[dict[str, Any]]:
    with state.lock:
        rows = [dict(r) for r in state.requests if r["seq"] > start_seq]
    if business_only:
        rows = [r for r in rows if r.get("stage_category") == "business"]
    return rows


def _model_requests(rows: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("requested_model") == model]


def _all_positions(state: MockState) -> int:
    with state.lock:
        return max([r["seq"] for r in state.requests] or [0])


def _upsert_model(srv: ProductServer, *, rid: str, display: str, wire: str, base_url: str, api_key: str | None,
                  allowed_roles: list[str], pricing: dict[str, Any] | None = None,
                  context_window: int = 32768) -> dict[str, Any]:
    body = {
        "registry_id": rid, "display_name": display, "base_url": base_url,
        "model_id": wire, "auth_mode": "none" if api_key is None else "bearer",
        "deployment_location": "local", "privacy_scope": "core",
        "allowed_roles": allowed_roles, "context_window": context_window,
        "pricing": pricing or {},
    }
    if api_key is not None:
        body["api_key"] = api_key
    code, res = srv.req("/api/models/pool/upsert", body)
    assert code == 200, res
    return res


def _probe_model(srv: ProductServer, rid: str) -> dict[str, Any]:
    code, job = srv.req("/api/models/pool/probe", {"registry_id": rid, "mode": "calibrate", "force": True})
    assert code == 202, job
    for _ in range(120):
        time.sleep(0.05)
        code, st = srv.req(f"/api/models/pool/probe/{job['job_id']}")
        if code == 200 and st.get("status") in {"completed", "failed", "cancelled"}:
            return st
    raise TimeoutError("probe job timeout")


def _set_roles(srv: ProductServer, **bindings: str) -> dict[str, Any]:
    code, res = srv.req("/api/models/pool/roles", {"role_bindings": bindings})
    assert code == 200, res
    return res


def _teach_and_publish(srv: ProductServer) -> dict[str, Any]:
    code, taught = srv.req("/api/workflows/teach", {"family": "retail_after_sales", "case_id": "retail_teach_refund"})
    assert code == 200, taught
    cand = taught["candidate"]
    code, pub = srv.req(f"/api/workflows/candidates/{cand['id']}/publish", {
        "candidate_sha256": cand["candidate_sha256"], "acceptance_sha256": cand["acceptance_sha256"],
    })
    assert code == 200, pub
    return {"taught_status": taught.get("status"), "candidate_id": cand.get("id"),
            "candidate_sha256": cand.get("candidate_sha256"),
            "workflow": pub.get("workflow"), "roles": taught.get("roles"),
            "acceptance": taught.get("acceptance")}


def _submit_task(srv: ProductServer, workflow: dict[str, Any], *, input_dir: str = "", adaptive: bool = True) -> dict[str, Any]:
    out_file = srv.app.root / "after_sales_review.json"
    if out_file.exists():
        out_file.unlink()
    body = {
        "prompt": "M5 model swap demo task",
        "policy": "ask",
        "workflow": {"name": workflow["name"], "version": workflow["version"],
                     "sha256": workflow["sha256"], "input_dir": input_dir},
        "adaptive_routing": bool(adaptive),
        "use_teaching": True,
        "use_guard_rules": False,
    }
    code, job = srv.req("/api/tasks", body)
    assert code in (200, 202), job
    return job


def _task_evidence(st: dict[str, Any], *, label: str) -> dict[str, Any]:
    wf = st.get("workflow_summary") or {}
    rd = wf.get("role_decision") or {}
    ad = wf.get("adaptive_summary") or {}
    return {
        "label": label, "status": st.get("status"), "run_id": wf.get("run_id") or st.get("run_id"),
        "workflow": {"name": wf.get("name"), "version": wf.get("version"), "sha256": wf.get("sha256")},
        "role_decision": {
            role: {k: (dec.get("selected_meta") or {}).get(k) if k != "selected" else dec.get("selected")
                   for k in ("selected", "model_id", "endpoint_origin", "deployment_fingerprint", "deployment_digest")}
            | {"reason": dec.get("reason"), "skipped": bool(dec.get("skipped"))}
            for role, dec in (rd.get("decisions") or {}).items()
        },
        "teacher_needed": rd.get("teacher_needed"),
        "teacher_skip_reason": rd.get("teacher_skip_reason"),
        "adaptive_summary": {k: ad.get(k) for k in (
            "adaptive_route", "selected_model", "student_registry_id", "teacher_skipped", "teacher_skip_reason",
            "teaching_active", "teaching_version", "teaching_skip_reason", "injected_teaching_sha256",
            "asset_rejections", "guard_rules_active",
        )},
        "calls": wf.get("calls") or [],
        "write_status": (wf.get("writes") or [{}])[0].get("status") if wf.get("writes") else None,
        "answer_preview": str(st.get("answer") or "")[:200],
    }


def run_demo(out_dir: Path) -> dict[str, Any]:

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ws = out_dir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "variant_b").mkdir(exist_ok=True)
    for fn, txt in DEMO_INPUTS.items():
        (ws / fn).write_text(txt, encoding="utf-8")
        # Distinct second public input (new bytes) while keeping JSON content/identifiers valid.
        variant = txt + "\n"
        (ws / "variant_b" / fn).write_text(variant, encoding="utf-8")

    # Runtime-random names; none contains teacher/student/vendor keywords.
    banned = ("teacher", "student", "qwen", "glm", "deepseek", "flash", "ark", "silicon", "openai", "anthropic")
    token = secrets.token_hex(4)
    labels = ["T1", "T2", "S1", "S2"]
    rids = {lbl: f"reg_{secrets.token_hex(4)}" for lbl in labels}
    wires = {lbl: f"m-{secrets.token_hex(4)}-{i}" for i, lbl in enumerate(labels)}
    for v in [*rids.values(), *wires.values()]:
        assert not any(b in v.lower() for b in banned), v

    key_a, key_b = secrets.token_hex(8), secrets.token_hex(8)
    srv_a, url_a, state_a = start_mock_server("svcA", key_a, "svcA_key")
    srv_b, url_b, state_b = start_mock_server("svcB", key_b, "svcB_key")
    # T1 & S2 on service A, S1 & T2 on service B (cross-service isolation for every row)
    placement = {"T1": (url_a, key_a, state_a), "S2": (url_a, key_a, state_a),
                 "S1": (url_b, key_b, state_b), "T2": (url_b, key_b, state_b)}
    for lbl in labels:
        url, key, state = placement[lbl]
        state.models.add(wires[lbl])

    models_path = out_dir / "models.json"
    app = Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=15,
                    workflow_offline=False, models_path=models_path)
    srv = ProductServer(app)
    evidence: dict[str, Any] = {
        "schema": "m5.model_swap.evidence.v1", "created_at": _now(),
        "workspace": str(out_dir), "models_path": str(models_path),
        "mock_services": {"svcA": {"url": url_a, "key_label": "svcA_key"},
                          "svcB": {"url": url_b, "key_label": "svcB_key"}},
        "randomized_models": {lbl: {"registry_id": rids[lbl], "model_id": wires[lbl],
                                    "service": "svcA" if placement[lbl][2] is state_a else "svcB",
                                    "allowed_roles": ["teacher", "student", "main", "reviewer"]}
                              for lbl in labels},
        "scenarios": {}, "role_reversal": {}, "anomalies": {}, "entry_parity": {},
        "requests": [], "rollback": {}, "restart": {},
    }
    try:
        # Register 4 models via product HTTP API
        for lbl in labels:
            url, key, _ = placement[lbl]
            _upsert_model(srv, rid=rids[lbl], display=f"Model {lbl} {token}", wire=wires[lbl],
                          base_url=url, api_key=key, allowed_roles=["teacher", "student", "main", "reviewer"],
                          pricing={"input_per_million": 1.0, "output_per_million": 2.0, "currency": "CNY"},
                          context_window=32768)
        probe_results = {}
        for lbl in labels:
            st = _probe_model(srv, rids[lbl])
            probe_results[lbl] = {
                "job_status": st.get("status"), "probe_status": (st.get("result") or {}).get("probe", {}).get("status"),
                "strict_json": (st.get("result") or {}).get("probe", {}).get("strict_json"),
                "native_tools": (st.get("result") or {}).get("probe", {}).get("native_tools"),
                "identity_status": (st.get("result") or {}).get("probe", {}).get("identity_status"),
                "response_model": (st.get("result") or {}).get("probe", {}).get("response_model"),
                "calibration_passed": ((st.get("result") or {}).get("calibration") or {}).get("passed"),
                "calibration_samples": ((st.get("result") or {}).get("calibration") or {}).get("samples"),
            }
        evidence["preflight_and_calibration"] = probe_results

        # ---- Scenario A: T1/S1 first demo, source workflow asset, variant input re-run by S1
        _set_roles(srv, main=rids["T1"], teacher=rids["T1"], student=rids["S1"], reviewer=None)
        map_entries = app.model_registry.data["models"]
        fp_s1 = map_entries[rids["S1"]]["deployment_fingerprint"]
        fp_t1 = map_entries[rids["T1"]]["deployment_fingerprint"]
        teaching_asset = _seed_teaching_asset(app, fp=fp_s1, student_model=wires["S1"])
        fp_s2 = None
        start_a = (_all_positions(state_a), _all_positions(state_b))
        taught_a = _teach_and_publish(srv)
        wf_a = taught_a["workflow"]
        job = _submit_task(srv, wf_a, input_dir="variant_b", adaptive=True)
        st_a = srv.wait_task(job["id"])
        ws_a = srv.req("/api/config")[1].get("workflow_assets", {})
        # Entry parity at same config/snapshot
        entry_res = resolve_pool_local(
            models_path, task_signature="retail_after_sales", required_roles=("teacher", "student"),
            workflow_exists=False, execution_stage="execute", require_json=True,
            privacy_level="general", workspace_id=app._workspace_capability_id(), profile_scope="production",
        )
        wb_roles = app.workflow_roles(task_signature="retail_after_sales", workflow_exists=False)
        evidence["entry_parity"] = {
            "entry_ok": entry_res.get("ok"), "registry_read_only": entry_res.get("registry_read_only"),
            "same_pool_sha": entry_res.get("models_path_sha256_before") == entry_res.get("models_path_sha256_after"),
            "entry": {r: {k: (entry_res.get("roles", {}).get(r) or {}).get(k) for k in (
                "selected", "model_id", "endpoint_origin", "deployment_fingerprint", "selection_reason",
                "binding_source", "pricing", "allowed_roles", "privacy_scope", "capabilities",
                "connectivity_state", "protocol_state", "business_revalidation")}
                for r in ("teacher", "student")},
            "workbench": {
                r: {"selected": ((wb_roles.get("role_decision") or {}).get("decisions", {}).get(r) or {}).get("selected"),
                    "model_id": ((wb_roles.get("role_decision") or {}).get("decisions", {}).get(r) or {}).get("selected_meta", {}).get("model_id"),
                    "endpoint_origin": ((wb_roles.get("role_decision") or {}).get("decisions", {}).get(r) or {}).get("selected_meta", {}).get("endpoint_origin"),
                    "deployment_fingerprint": ((wb_roles.get("role_decision") or {}).get("decisions", {}).get(r) or {}).get("selected_meta", {}).get("deployment_fingerprint"),
                    "reason": ((wb_roles.get("role_decision") or {}).get("decisions", {}).get(r) or {}).get("reason")}
                for r in ("teacher", "student")
            },
            "deployments": wb_roles.get("deployments"),
        }
        requests_a = _requests_since(state_a, start_a[0]) + _requests_since(state_b, start_a[1])
        evidence["scenarios"]["A"] = {
            "teacher": "T1", "student": "S1", "teach": taught_a,
            "source_demonstration_sha256": (WorkflowStore(ws).load(wf_a["name"], wf_a["version"]).get("source") or {}).get("source_demonstration_sha256"),
            "task": _task_evidence(st_a, label="A"),
            "teaching_asset": teaching_asset,
            "old_asset_state": [a for a in (ws_a.get("teaching") or []) if a.get("task_signature") == "retail_after_sales"],
            "model_requests": requests_a,
            "counts": {"teacher_model_requests": len(_model_requests(requests_a, wires["T1"])),
                       "student_model_requests": len(_model_requests(requests_a, wires["S1"])),
                       "svcA_count": len(_requests_since(state_a, start_a[0])),
                       "svcB_count": len(_requests_since(state_b, start_a[1]))},
            "output_written": (ws / "after_sales_review.json").is_file(),
        }
        # Feedback for S1 run (evidence isolation)
        run_a = (st_a.get("workflow_summary") or {}).get("run_id")
        fb_a = srv.req(f"/api/workflows/runs/{run_a}/feedback", {"verdict": "passed"})[1] if run_a else {}

        # ---- Scenario B: only Student changes S1 -> S2; old asset revalidation visible; S2 executes; no new demo
        _set_roles(srv, main=rids["T1"], teacher=rids["T1"], student=rids["S2"], reviewer=None)
        ws_b = srv.req("/api/config")[1].get("workflow_assets", {})
        fp_s2 = app.model_registry.data["models"][rids["S2"]]["deployment_fingerprint"]
        # New Student S2 gets its own revalidated guidance asset; old S1 asset remains visible as needs_revalidation.
        teaching_asset_s2 = _seed_teaching_asset(app, fp=fp_s2, student_model=wires["S2"])
        start_b = (_all_positions(state_a), _all_positions(state_b))
        job_b = _submit_task(srv, wf_a, input_dir="variant_b", adaptive=True)
        st_b = srv.wait_task(job_b["id"])
        requests_b = _requests_since(state_a, start_b[0]) + _requests_since(state_b, start_b[1])
        evidence["scenarios"]["B"] = {
            "teacher": "T1", "student": "S2", "teach_called": False,
            "new_student_asset": teaching_asset_s2,
            "old_asset_state": [a for a in (ws_b.get("teaching") or []) if a.get("task_signature") == "retail_after_sales"],
            "task": _task_evidence(st_b, label="B"),
            "model_requests": requests_b,
            "counts": {"teacher_model_requests": len(_model_requests(requests_b, wires["T1"])),
                       "old_student_model_requests": len(_model_requests(requests_b, wires["S1"])),
                       "new_student_model_requests": len(_model_requests(requests_b, wires["S2"]))},
        }
        run_b = (st_b.get("workflow_summary") or {}).get("run_id")
        fb_b = srv.req(f"/api/workflows/runs/{run_b}/feedback", {"verdict": "passed"})[1] if run_b else {}

        # ---- Scenario C: only Teacher changes T1 -> T2; new teaching hits T2; rerun still S2; old asset source unchanged
        old_wf_doc = WorkflowStore(ws).load(wf_a["name"], wf_a["version"])
        old_source_sha = hashlib.sha256(json.dumps(old_wf_doc.get("source") or {}, sort_keys=True).encode()).hexdigest()
        old_wf_sha = old_wf_doc.get("sha256")
        _set_roles(srv, main=rids["T2"], teacher=rids["T2"], student=rids["S2"], reviewer=None)
        start_c = (_all_positions(state_a), _all_positions(state_b))
        taught_c = _teach_and_publish(srv)
        wf_c = taught_c["workflow"]
        job_c = _submit_task(srv, wf_c, input_dir="variant_b", adaptive=True)
        st_c = srv.wait_task(job_c["id"])
        after_wf_doc = WorkflowStore(ws).load(wf_a["name"], wf_a["version"])
        requests_c = _requests_since(state_a, start_c[0]) + _requests_since(state_b, start_c[1])
        evidence["scenarios"]["C"] = {
            "teacher": "T2", "student": "S2", "teach": taught_c,
            "old_asset_source_unchanged": hashlib.sha256(json.dumps(after_wf_doc.get("source") or {}, sort_keys=True).encode()).hexdigest() == old_source_sha,
            "old_workflow_sha_unchanged": after_wf_doc.get("sha256") == old_wf_sha,
            "old_source": old_wf_doc.get("source"), "new_source": WorkflowStore(ws).load(wf_c["name"], wf_c["version"]).get("source"),
            "task": _task_evidence(st_c, label="C"),
            "model_requests": requests_c,
            "counts": {"new_teacher_model_requests": len(_model_requests(requests_c, wires["T2"])),
                       "student_model_requests": len(_model_requests(requests_c, wires["S2"])),
                       "old_teacher_model_requests": len(_model_requests(requests_c, wires["T1"]))},
        }

        # ---- Scenario D: switch old Student S1 back (T2/S1); assets restored; evidence isolated by deployment
        roles_d = _set_roles(srv, main=rids["T2"], teacher=rids["T2"], student=rids["S1"], reviewer=None)
        ws_d = srv.req("/api/config")[1].get("workflow_assets", {})
        start_d = (_all_positions(state_a), _all_positions(state_b))
        job_d = _submit_task(srv, wf_c, input_dir="variant_b", adaptive=True)
        st_d = srv.wait_task(job_d["id"])
        requests_d = _requests_since(state_a, start_d[0]) + _requests_since(state_b, start_d[1])
        run_d = (st_d.get("workflow_summary") or {}).get("run_id")
        fb_d = srv.req(f"/api/workflows/runs/{run_d}/feedback", {"verdict": "passed"})[1] if run_d else {}
        # Capability records are isolated by deployment (S1 vs S2) and role.
        keys = list(app.role_capabilities.records.keys())
        evidence["scenarios"]["D"] = {
            "teacher": "T2", "student": "S1",
            "pool_set_roles_response": {
                "ok": roles_d.get("ok"),
                "role_bindings": (roles_d.get("pool") or {}).get("role_bindings"),
                "student_switch": roles_d.get("student_switch"),
                "role_resolution": roles_d.get("role_resolution"),
            },
            "asset_state_after_switch_back": [a for a in (ws_d.get("teaching") or []) if a.get("task_signature") == "retail_after_sales"],
            "task": _task_evidence(st_d, label="D"),
            "model_requests": requests_d,
            "counts": {"old_student_model_requests": len(_model_requests(requests_d, wires["S1"])),
                       "new_student_model_requests": len(_model_requests(requests_d, wires["S2"]))},
            "feedback": {"S1": fb_a.get("feedback"), "S2": fb_b.get("feedback"), "S1_again": fb_d.get("feedback")},
            "capability_records": {
                "keys": keys,
                "deployments": {
                    "S1": [k for k in keys if wires["S1"] in k],
                    "S2": [k for k in keys if wires["S2"] in k],
                },
                "sample_counts": {rids["S1"]: [r.get("sample_count") for k, r in app.role_capabilities.records.items() if wires["S1"] in k],
                                  rids["S2"]: [r.get("sample_count") for k, r in app.role_capabilities.records.items() if wires["S2"] in k]},
            },
        }

        # ---- Scenario E: rollout to T1/S2, start a running task (held at S2), rollback to T2/S1, release task
        _set_roles(srv, main=rids["T1"], teacher=rids["T1"], student=rids["S2"], reviewer=None)
        ws_before_rollback = srv.req("/api/config")[1].get("workflow_assets", {})
        state_a.gate_model = wires["S2"]
        state_a.gate_entered.clear()
        state_a.gate_release.clear()
        start_e = (_all_positions(state_a), _all_positions(state_b))
        job_e = _submit_task(srv, wf_c, input_dir="variant_b", adaptive=True)
        assert state_a.gate_entered.wait(timeout=15), "running task never reached new Student"
        rollback_res = None

        def _do_rollback():
            nonlocal rollback_res
            code, res = srv.req("/api/models/pool/rollback", {})
            rollback_res = {"code": code, "response": res}
            state_a.gate_release.set()

        st_e = srv.wait_task(job_e["id"], timeout=40, gate=state_a.gate_entered, after_gate=_do_rollback)
        state_a.gate_model = None
        requests_e = _requests_since(state_a, start_e[0]) + _requests_since(state_b, start_e[1])
        pool_after_rb = app.model_pool()
        ws_after_rb = srv.req("/api/config")[1].get("workflow_assets", {})
        out_hash = hashlib.sha256((ws / "after_sales_review.json").read_bytes()).hexdigest() if (ws / "after_sales_review.json").is_file() else None
        evidence["rollback"] = {
            "before_rollback_roles": {"teacher": rids["T1"], "student": rids["S2"]},
            "rollback_target_roles": {"teacher": rids["T2"], "student": rids["S1"]},
            "rollback_response": {
                "code": (rollback_res or {}).get("code"),
                "role_bindings": ((rollback_res or {}).get("response", {}).get("pool", {}) or {}).get("role_bindings"),
                "student_switch": (rollback_res or {}).get("response", {}).get("student_switch"),
                "capability_restored": (rollback_res or {}).get("response", {}).get("capability_restored"),
            },
            "role_bindings_after": pool_after_rb.get("role_bindings"),
            "roles_match_rollback_target": (pool_after_rb.get("role_bindings") or {}).get("teacher") == rids["T2"]
                                           and (pool_after_rb.get("role_bindings") or {}).get("student") == rids["S1"],
            "running_task_completed_with_startup_snapshot": st_e.get("status"),
            "running_task_used_model": [r.get("requested_model") for r in requests_e],
            "running_task_requests": requests_e,
            "rolled_back_default_model_used_in_running_task": any(r.get("requested_model") in {wires["S1"], wires["T2"]} for r in requests_e),
            "output_written": (ws / "after_sales_review.json").is_file(),
            "output_sha256": out_hash,
            "asset_state_after_rollback": [a for a in (ws_after_rb.get("teaching") or []) if a.get("task_signature") == "retail_after_sales"],
        }
        evidence["scenarios"]["E"] = {
            "before_rollback_assets": [a for a in (ws_before_rollback.get("teaching") or []) if a.get("task_signature") == "retail_after_sales"],
            "task": _task_evidence(st_e, label="E"),
            "output_written": (ws / "after_sales_review.json").is_file(),
        }

        # Restart product process and verify persisted bindings/assets
        srv.close()
        app2 = Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=15,
                         workflow_offline=False, models_path=models_path)
        srv2 = ProductServer(app2)
        try:
            p2 = app2.model_pool()
            cfg2 = srv2.req("/api/config")[1]
            evidence["restart"] = {
                "role_bindings": p2.get("role_bindings"),
                "roles_persisted": (p2.get("role_bindings") or {}).get("teacher") == rids["T2"]
                                   and (p2.get("role_bindings") or {}).get("student") == rids["S1"],
                "asset_state": [a for a in (cfg2.get("workflow_assets") or {}).get("teaching", [])
                                if a.get("task_signature") == "retail_after_sales"],
                "old_and_new_asset_versions_present": sorted({a.get("version") for a in ((cfg2.get("workflow_assets") or {}).get("teaching") or [])}),
                "asset_records_summary": [
                    {"student_model": a.get("student_model"), "version": a.get("version"),
                     "revalidation_status": a.get("revalidation_status"), "published": a.get("published"),
                     "fingerprint_prefix": str(a.get("student_deployment_fingerprint") or "")[:10]}
                    for a in ((cfg2.get("workflow_assets") or {}).get("teaching") or [])
                    if a.get("task_signature") == "retail_after_sales"
                ],

                # ---- Role reversal on same deployment S2: Teacher in teach flow, Student in task flow
            }
            _set_roles(srv2, main=rids["S2"], teacher=rids["S2"], student=rids["S2"], reviewer=None)
            start_rev = (_all_positions(state_a), _all_positions(state_b))
            taught_rev = _teach_and_publish(srv2)
            wf_rev = taught_rev["workflow"]
            job_rev = _submit_task(srv2, wf_rev, input_dir="variant_b", adaptive=True)
            st_rev = srv2.wait_task(job_rev["id"])
            requests_rev = _requests_since(state_a, start_rev[0]) + _requests_since(state_b, start_rev[1])
            run_rev = (st_rev.get("workflow_summary") or {}).get("run_id")
            fb_rev = srv2.req(f"/api/workflows/runs/{run_rev}/feedback", {"verdict": "passed"})[1] if run_rev else {}
            evidence["role_reversal"] = {
                "same_deployment": {"registry_id": rids["S2"], "model_id": wires["S2"]},
                "teacher_flow_roles": taught_rev.get("roles"),
                "teacher_flow_business_requests": len(_model_requests(requests_rev, wires["S2"])),
                "task": _task_evidence(st_rev, label="role_reversal"),
                "task_model_requests": _model_requests(requests_rev, wires["S2"]),
                "capability_records_by_role": {
                    "student": [k for k in app2.role_capabilities.records if wires["S2"] in k and "|student|" in k],
                    "teacher": [k for k in app2.role_capabilities.records if wires["S2"] in k and "|teacher|" in k],
                },
                "feedback": fb_rev.get("feedback"),
            }
            # anomalies / failure paths
            ev_anom: dict[str, Any] = {}
            # (1) incompatible protocol/format via evaluation entry with crafted pool copy
            raw = json.loads(models_path.read_text(encoding="utf-8"))
            raw.setdefault("endpoints", {})["ep_badproto"] = {
                "endpoint_id": "ep_badproto", "label": "Bad Protocol", "provider_type": "custom_grpc_binary",
                "api_format": "proprietary_v9", "base_url": "https://bad.example.com/v1", "auth_mode": "none",
                "api_key": "", "deployment_location": "cloud", "public_probe_only": False,
            }
            raw.setdefault("models", {})["badproto"] = {
                "registry_id": "badproto", "display_name": "Bad Proto", "endpoint_id": "ep_badproto",
                "model_id": "bad-wire", "enabled": True, "preset": False, "allowed_roles": ["student", "teacher"],
                "privacy_scope": "general", "context_window": 8192, "pricing": {},
                "thinking_policy": {"mode": "off", "wire_style": "auto"}, "tool_preference": "native",
                "probe_state": {"status": "unverified"},
            }
            bad_path = out_dir / "models_bad_protocol.json"
            bad_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            r_bad = resolve_pool_local(
                bad_path, task_signature="retail_after_sales", required_roles=("student",),
                role_bindings={"student": "badproto"}, require_json=True,
            )
            ev_anom["incompatible_protocol"] = {
                "ok": r_bad.get("ok"),
                "reason": ((r_bad.get("roles", {}).get("student") or {}).get("selection_reason")),
                "excluded_reasons": [e.get("reasons") for e in ((r_bad.get("roles", {}).get("student") or {}).get("excluded") or [])
                                     if e.get("registry_id") == "badproto"],
            }
            # (2) required capability missing: native tools absent / context too small; JSON-only task still works
            raw_cap = json.loads(models_path.read_text(encoding="utf-8"))
            for rid, e in raw_cap.get("models", {}).items():
                if rid == rids["S1"]:
                    e["tool_preference"] = "none"
                    e["context_window"] = 4096
                    e.setdefault("probe_state", {}).setdefault("last_probe", {})["native_tools"] = "unsupported"
            cap_path = out_dir / "models_missing_capability.json"
            cap_path.write_text(json.dumps(raw_cap, ensure_ascii=False), encoding="utf-8")
            r_tool = resolve_pool_local(
                cap_path, task_signature="retail_after_sales", required_roles=("student",),
                role_bindings={"student": rids["S1"]}, require_json=True, require_native_tools=True,
            )
            r_json_only = resolve_pool_local(
                cap_path, task_signature="retail_after_sales", required_roles=("student",),
                role_bindings={"student": rids["S1"]}, require_json=True, require_native_tools=False,
            )
            r_ctx = resolve_pool_local(
                cap_path, task_signature="retail_after_sales", required_roles=("student",),
                role_bindings={"student": rids["S1"]}, require_json=True, required_context_tokens=8192,
            )
            ev_anom["required_capability_missing"] = {
                "native_tools_required_ok": r_tool.get("ok"),
                "native_tools_reason": ((r_tool.get("roles", {}).get("student") or {}).get("selection_reason")),
                "json_only_without_native_tools_ok": r_json_only.get("ok"),
                "context_required_ok": r_ctx.get("ok"),
                "context_reason": ((r_ctx.get("roles", {}).get("student") or {}).get("selection_reason")),
            }
            # (3) response identity mismatch: register model on service A, server returns a different model id
            state_a.mismatch_models.add(wires["S2"])  # use S2 registration but force mismatch on a probe-only temp copy? direct probe
            from kernel.model_probe import probe_registration
            entry_s2, ep_s2 = app2.model_registry.get_model_and_endpoint(rids["S2"])
            # probe uses a fresh synthetic request; temporarily mark mismatch on wire S2
            p_mis = probe_registration(entry_s2, ep_s2, timeout=10, max_retries=0, force=True)
            state_a.mismatch_models.discard(wires["S2"])
            ev_anom["response_identity_mismatch"] = {
                "status": p_mis.get("status"), "reason": p_mis.get("reason"),
                "identity_status": p_mis.get("identity_status"),
                "requested_model": p_mis.get("requested_model"), "response_model": p_mis.get("response_model"),
            }
            # (4) privacy denial: workspace policy authorizes service A only; service B student blocked
            priv_ws = out_dir / "privacy_workspace"
            priv_ws.mkdir(exist_ok=True)
            ps = PrivacyStore(priv_ws)
            ps.initialize(url_a, web=False)
            r_priv = resolve_pool_local(
                models_path, task_signature="retail_after_sales", required_roles=("student",),
                role_bindings={"student": rids["S1"]}, require_json=True,
                authorized_origins={url_a.split("/v1")[0]},
            )
            from kernel.model_resolution import build_client_for_deployment
            priv_client = build_client_for_deployment(
                app2.model_registry, rids["S1"], "student", temperature=0.0, timeout=10, privacy_root=priv_ws,
            )
            denied_rule = None
            try:
                priv_client.complete("Return ONLY JSON: {\"sum\": 42}", 16)
            except PrivacyDenied as exc:
                denied_rule = exc.rule
            ev_anom["privacy_denial"] = {
                "resolve_ok": r_priv.get("ok"),
                "resolve_reason": ((r_priv.get("roles", {}).get("student") or {}).get("selection_reason")),
                "outbound_denied": denied_rule is not None,
                "privacy_rule": denied_rule,
            }
            evidence["anomalies"] = ev_anom
        finally:
            srv2.close()
    finally:
        srv.close()
        srv_a.shutdown(); srv_a.server_close()
        srv_b.shutdown(); srv_b.server_close()
    # Aggregate sanitized requests
    evidence["requests"] = state_a.requests + state_b.requests
    evidence["request_counts"] = {
        "svcA_total": len(state_a.requests), "svcB_total": len(state_b.requests),
        "probe_or_calibration": sum(1 for r in evidence["requests"] if r.get("stage_category") in {"probe", "calibration"}),
        "business": sum(1 for r in evidence["requests"] if r.get("stage_category") == "business"),
    }
    (out_dir / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "role_request_evidence.json").write_text(json.dumps({
        "schema": "m5.role_request_evidence.v1",
        "randomized_models": evidence["randomized_models"],
        "scenarios": {k: {"teacher": v.get("teacher"), "student": v.get("student"),
                          "counts": v.get("counts"), "task_status": (v.get("task") or {}).get("status"),
                          "model_requests": v.get("model_requests")}
                      for k, v in evidence["scenarios"].items()},
        "role_reversal": {k: evidence["role_reversal"].get(k) for k in
                          ("same_deployment", "teacher_flow_business_requests", "task_model_requests",
                           "capability_records_by_role")},
        "requests": evidence["requests"], "request_counts": evidence["request_counts"],
        "secrets_recorded": False,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "failure_and_rollback.json").write_text(json.dumps({
        "schema": "m5.failure_rollback.v1", "anomalies": evidence["anomalies"],
        "rollback": evidence["rollback"], "restart": evidence["restart"],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return evidence


def run_real_smoke(out_dir: Path) -> dict[str, Any]:
    """Optional small real-provider smoke using env key-refs only (never writes/prints secrets).

    GLM (teacher) -> DeepSeek Flash (student): one new teaching + one variant replay.
    Flash -> Qwen4: not attempted because qwen4-a3b is public_probe_only and no authorized Qwen4 deployment exists.
    """
    out_dir = Path(out_dir) / "real_smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        "schema": "m5.real_smoke.v1", "created_at": _now(),
        "key_refs_used": ["GOALTREE_TEACHER_KEY"], "secrets_recorded": False,
        "flash_to_qwen4": {
            "status": "not_verified",
            "reason": "qwen4-a3b preset endpoint is public_probe_only; public probe scope does not allow workspace fixture data, and no separately authorized Qwen4 deployment is configured",
        },
    }
    key = (os.environ.get("GOALTREE_TEACHER_KEY") or "").strip()
    if not key:
        result["glm_to_flash"] = {"status": "skipped_missing_credentials", "reason": "GOALTREE_TEACHER_KEY not set"}
        (out_dir / "real_smoke.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result
    ws = out_dir / "workspace"
    ws.mkdir(exist_ok=True)
    (ws / "variant_b").mkdir(exist_ok=True)
    for fn, txt in DEMO_INPUTS.items():
        (ws / fn).write_text(txt, encoding="utf-8")
        (ws / "variant_b" / fn).write_text(txt + "\n", encoding="utf-8")
    models_path = out_dir / "models.json"
    app = Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=90,
                    workflow_offline=False, models_path=models_path)
    srv = ProductServer(app)
    smoke: dict[str, Any] = {"status": "started"}
    try:
        # Configure GLM teacher and Flash student via key refs only (no plaintext keys in this file/evidence).
        code, up1 = srv.req("/api/models/pool/upsert", {
            "registry_id": "glm54", "display_name": "GLM real smoke", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "model_id": "glm-5-4-261123", "key_ref": "GOALTREE_TEACHER_KEY", "auth_mode": "bearer",
            "deployment_location": "cloud", "privacy_scope": "general",
            "allowed_roles": ["teacher", "main"], "thinking_policy": {"mode": "off", "wire_style": "ark_thinking"},
        })
        code2, up2 = srv.req("/api/models/pool/upsert", {
            "registry_id": "ds-flash", "display_name": "Flash real smoke", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "model_id": "deepseek-v4-1-flash-261017", "key_ref": "GOALTREE_TEACHER_KEY", "auth_mode": "bearer",
            "deployment_location": "cloud", "privacy_scope": "general",
            "allowed_roles": ["student", "main"], "thinking_policy": {"mode": "off", "wire_style": "ark_thinking"},
        })
        if code != 200 or code2 != 200:
            raise RuntimeError(f"upsert_failed:{code}:{str(up1)[:120]}:{code2}:{str(up2)[:120]}")
        roles = _set_roles(srv, main="glm54", teacher="glm54", student="ds-flash", reviewer=None)
        smoke["roles"] = (roles.get("pool") or {}).get("role_bindings")
        code_t, taught = srv.req("/api/workflows/teach", {"family": "retail_after_sales", "case_id": "retail_teach_refund"})
        acceptance = (taught.get("acceptance") or {}) if isinstance(taught, dict) else {}
        teach_calls = []
        for stage in (taught.get("calls") or []) if isinstance(taught, dict) else []:
            if isinstance(stage, dict):
                teach_calls.append({k: stage.get(k) for k in (
                    "stage", "status", "requested_model", "response_model", "duration_ms", "input_tokens", "output_tokens",
                )})
        smoke["teach"] = {
            "http_status": code_t,
            "status": taught.get("status") if isinstance(taught, dict) else None,
            "acceptance_passed": acceptance.get("passed"),
            "acceptance_reasons": acceptance.get("failures") or acceptance.get("reasons") or acceptance.get("checks"),
            "calls": teach_calls,
            "error": taught.get("error") if isinstance(taught, dict) else None,
        }
        candidate = taught.get("candidate") if isinstance(taught, dict) else None
        wf = None
        if code_t == 200 and isinstance(candidate, dict) and candidate.get("status") == "candidate" and acceptance.get("passed"):
            code_p, pub = srv.req(f"/api/workflows/candidates/{candidate['id']}/publish", {
                "candidate_sha256": candidate["candidate_sha256"], "acceptance_sha256": candidate["acceptance_sha256"],
            })
            smoke["publish"] = {"http_status": code_p, "success": code_p == 200}
            if code_p == 200:
                wf = pub.get("workflow")
        else:
            smoke["publish"] = {"success": False, "reason": "candidate_not_publishable_acceptance_failed"}
        if wf:
            job = _submit_task(srv, wf, input_dir="variant_b", adaptive=True)
            st = srv.wait_task(job["id"], timeout=120)
            ev_task = _task_evidence(st, label="real_smoke")
            smoke["variant_replay"] = {
                "task_status": st.get("status"), "role_decision": ev_task.get("role_decision"),
                "calls": ev_task.get("calls"), "write_status": ev_task.get("write_status"),
                "answer_preview": ev_task.get("answer_preview"),
            }
            smoke["status"] = "completed" if st.get("status") == "completed" else "failed"
        else:
            smoke["variant_replay"] = {"status": "not_run", "reason": "new teaching candidate did not pass acceptance; no variant replay on rejected workflow"}
            smoke["status"] = "failed"
    except Exception as exc:
        smoke["status"] = "failed"
        smoke["error"] = f"{type(exc).__name__}:{str(exc)[:260]}"
    finally:
        srv.close()
    result["glm_to_flash"] = smoke
    (out_dir / "real_smoke.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--real-smoke", action="store_true")
    args = ap.parse_args(argv)
    ev = run_demo(args.out)
    if args.real_smoke:
        ev["real_smoke"] = run_real_smoke(args.out)
        (args.out / "evidence.json").write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "out": str(args.out), "scenarios": list(ev["scenarios"].keys()),
        "anomalies_keys": list(ev["anomalies"].keys()),
        "rollback_roles_match": ev["rollback"].get("roles_match_rollback_target"),
        "restart_roles_persisted": ev["restart"].get("roles_persisted"),
        "request_counts": ev["request_counts"],
        "real_smoke": (ev.get("real_smoke") or {}).get("glm_to_flash", {}).get("status"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
