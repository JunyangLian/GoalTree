"""One isolated Workbench teach/publish and two new-order replays. Local mocks unless --live."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import m5_model_swap_demo as demo
from kernel.retail_samples import DEMO_INPUTS, NEW_INPUTS

ARK = "https://ark.cn-beijing.volces.com/api/v3"
LIVE = ("glm-5-4-261123", "deepseek-v4-1-flash-261017")
MOCK = ("local-demo-1", "local-demo-2")


class Rejected(Exception):
    """Only constant reason codes may be propagated into the report."""


def require(ok, reason):
    if not ok:
        raise Rejected(reason)


def write_inputs(folder, inputs):
    folder.mkdir()
    for name, content in inputs.items():
        (folder / name).write_text(content, encoding="utf-8")


def expected(explicit):
    return {
        "M1#A": dict(order_id="700001", sku="A", line_no=1, quantity=2,
                     decision="refund", refund_pence=200, reason="within_policy", policy_version="v1",
                     evidence=["messages.json:M1", "orders.json:700001:1", "policy.json:v1"]),
        "M2#B": dict(order_id="700001", sku="B", line_no=2 if explicit else 0,
                     quantity=1 if explicit else 0, decision="refund" if explicit else "hold",
                     refund_pence=900 if explicit else 0, policy_version="v1",
                     reason="within_policy" if explicit else "ambiguous_order_line",
                     evidence=["messages.json:M2", "orders.json:700001:2"] +
                     ([] if explicit else ["orders.json:700001:3"]) + ["policy.json:v1"]),
    }


def differences(actual, target):
    if not isinstance(actual, dict):
        return ["reviews"]
    errors = [] if actual.keys() == target.keys() else ["record_ids"]
    for key, fields in target.items():
        row = actual.get(key)
        if not isinstance(row, dict):
            errors.append(key)
            continue
        if row.keys() != fields.keys():
            errors.append(key + ".fields")
        errors.extend(key + "." + k for k, v in fields.items()
                      if type(row.get(k)) is not type(v) or row[k] != v)
    return errors


def audit_calls(calls, model, stages):
    allowed = {"stage", "requested_model", "response_model", "duration_ms", "input_tokens", "output_tokens"}
    records = [{key: call.get(key) for key in allowed} for call in calls]
    ok = [r["stage"] for r in records] == stages and all(
        r["requested_model"] == r["response_model"] == model for r in records)
    for record in records:
        for name in ("response_model", "requested_model"):
            if record[name] not in LIVE + MOCK:
                record[name] = "missing_or_unexpected"
    return records, ok


def run(out, live, result):
    result["stage"] = "configuration"
    teacher, student = LIVE if live else MOCK
    result.update(teacher=teacher, student=student, cases=[])
    if live:
        require(os.environ.get("GOALTREE_TEACHER_KEY", "").strip(), "missing_GOALTREE_TEACHER_KEY")
        endpoint = os.environ.get("GOALTREE_TEACHER_BASE_URL") or ARK
        require(endpoint.strip().rstrip("/") == ARK, "unexpected_teacher_endpoint")
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="gt-public-")))
        ws = root / "work"
        write_inputs(ws, DEMO_INPUTS)
        require(json.loads(NEW_INPUTS["orders.json"]) != json.loads(DEMO_INPUTS["orders.json"]),
                "order_unchanged")
        write_inputs(ws / "cups", NEW_INPUTS)
        msg = json.loads(NEW_INPUTS["messages.json"])
        require("order_line_no" not in msg["messages"][1], "fixture_already_explicit")
        msg["messages"][1]["order_line_no"] = 2
        write_inputs(ws / "explicit", {**NEW_INPUTS, "messages.json": json.dumps(msg, ensure_ascii=False)})
        if not live:
            local, endpoint, state = demo.start_mock_server("offline", None, "no_auth")
            stack.callback(local.server_close)
            stack.callback(local.shutdown)
            state.models.update((teacher, student))
        app = demo.Workbench(ws, harness_profile="workbench", shell_backend="host", model_timeout=90,
                             workflow_offline=False, models_path=root / "pool.json")
        srv = demo.ProductServer(app)
        stack.callback(srv.close)
        srv.request_timeout = 360
        for role, wire in [("teacher", teacher), ("student", student)]:
            body = dict(registry_id=role, display_name=role, model_id=wire, allowed_roles=[role, "main"],
                        base_url=ARK if live else endpoint, auth_mode="bearer" if live else "none",
                        deployment_location="cloud" if live else "local", privacy_scope="general" if live else "core")
            if live:
                body.update(key_ref="GOALTREE_TEACHER_KEY", thinking_policy=dict(mode="off", wire_style="ark_thinking"))
            code, _ = srv.req("/api/models/pool/upsert", body)
            require(code == 200, "registration_failed")
        demo._set_roles(srv, main="teacher", teacher="teacher", student="student", reviewer=None)
        result["stage"] = "teach"
        code, taught = srv.req("/api/workflows/teach", dict(family="retail_after_sales", case_id="retail_teach_refund"))
        calls, valid = audit_calls(taught.get("calls") or [], teacher, ["retail_demo", "learn", "retail_replay"])
        candidate = taught.get("candidate") or {}
        result.update(teach_http=code, teach_calls=calls, teacher_verified=valid,
                      admission=(taught.get("acceptance") or {}).get("passed") is True)
        require(code == 200, "teaching_http_failed")
        require(result["admission"] and candidate.get("status") == "candidate", "candidate_rejected")
        require(valid, "teacher_trace_mismatch")
        result["stage"] = "publish"
        binding = {k: candidate[k] for k in ("candidate_sha256", "acceptance_sha256")}
        result.update(binding)
        code, pub = srv.req(f"/api/workflows/candidates/{candidate['id']}/publish", binding)
        require(code == 200, "publish_failed")
        wf = pub["workflow"]
        require(wf.get("sha256") and wf.get("version"), "missing_workflow_binding")
        result.update(workflow_sha256=wf["sha256"], version=wf["version"])
        for folder in ("cups", "explicit"):
            result["stage"] = folder
            case = dict(input=folder, passed=False)
            result["cases"].append(case)
            job = demo._submit_task(srv, wf, input_dir=folder, adaptive=True)
            task = srv.wait_task(job["id"], timeout=240)
            ev = demo._task_evidence(task, label=folder)
            calls, valid = audit_calls(ev["calls"], student, ["student_draft"])
            case.update(calls=calls, status=ev["status"], write=ev["write_status"],
                        student_verified=valid and ev["role_decision"].get("student", {}).get("selected") == "student",
                        same_workflow=ev["workflow"]["sha256"] == wf["sha256"])
            require(case["student_verified"], "student_trace_mismatch")
            require(case["same_workflow"], "workflow_changed")
            path = ws / "after_sales_review.json"
            require(ev["status"] == "completed" and ev["write_status"] == "committed" and path.is_file(),
                    "delivery_failed")
            raw = path.read_bytes()
            actual = json.loads(raw).get("reviews")
            target = expected(folder == "explicit")
            case.update(artifact_sha256=hashlib.sha256(raw).hexdigest(), differences=differences(actual, target))
            case["passed"] = not case["differences"]
            if case["passed"]:
                # Only save artifacts equal to the public, known-safe records.
                (out / (folder + ".json")).write_text(json.dumps(actual, indent=2), encoding="utf-8")
        require(all(c["passed"] for c in result["cases"]), "business_mismatch")
        result["stage"] = "finished"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", help="Use Ark GLM and Flash on public sample orders")
    p.add_argument("--out", type=Path, help="New directory only")
    args = p.parse_args(argv)
    mode = "live" if args.live else "offline"
    out = args.out or ROOT / "validation" / datetime.now().strftime(f"m5-transfer-{mode}-%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True, exist_ok=False)
    result = dict(mode=mode, passed=False)
    try:
        run(out, args.live, result)
        result["passed"] = True
    except Rejected as exc:
        result["reason"] = str(exc)
    except Exception as exc:
        result["reason"] = type(exc).__name__
    summary = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    (out / "summary.json").write_text(summary + "\n", encoding="utf-8")
    status = "PASS" if result["passed"] else "FAIL"
    report = (f"# M5 新订单验收 · {mode} · {status}\n\n"
              "公开样例，示范订单 554495，复跑订单 700001。仅在临时目录写入审核草案，无真实退款。\n\n"
              "合格要求为同一流程、每轮一次 Student 首稿、红杯退款 200 便士。蓝杯缺行号时暂缓，"
              "补充第 2 行后退款 900 便士。完整逐字段差异见 differences。\n\n"
              "offline 使用本地模拟服务。live 的模型身份以产品调用记录为准。两次复跑是同一订单的两个条件。\n\n"
              f"~~~json\n{summary}\n~~~\n")
    (out / "REPORT.md").write_text(report, encoding="utf-8")
    print(mode, status, result.get("reason", ""), out.resolve() / "REPORT.md")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
