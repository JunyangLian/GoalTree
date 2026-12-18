"""Product HTTP regression for semantic changes, using local scripted extraction only."""
import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "scripts"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from scripts import m5_model_swap_demo as demo
from kernel.retail_samples import DEMO_INPUTS, NEW_INPUTS, NEW_ITEMS


def _write_inputs(folder, inputs):
    folder.mkdir(exist_ok=True)
    for name, value in inputs.items():
        (folder / name).write_text(value, encoding="utf-8")


def _assert_review(output, *, explicit):
    reviews = json.loads(output.read_text(encoding="utf-8"))["reviews"]
    assert set(reviews) == {"M1#A", "M2#B"}
    assert reviews["M1#A"] == {
        "order_id": "700001", "line_no": 1, "sku": "A", "quantity": 2, "decision": "refund",
        "refund_pence": 200, "policy_version": "v1", "reason": "within_policy",
        "evidence": ["messages.json:M1", "orders.json:700001:1", "policy.json:v1"],
    }
    assert reviews["M2#B"] == {
        "order_id": "700001", "line_no": 2 if explicit else 0, "sku": "B",
        "quantity": 1 if explicit else 0, "decision": "refund" if explicit else "hold",
        "refund_pence": 900 if explicit else 0, "policy_version": "v1",
        "reason": "within_policy" if explicit else "ambiguous_order_line",
        "evidence": ["messages.json:M2", "orders.json:700001:2"] +
                    ([] if explicit else ["orders.json:700001:3"]) + ["policy.json:v1"],
    }
    return {k: [v["decision"], v["refund_pence"]] for k, v in reviews.items()}


def test_published_flow_new_order_student_swap_and_one_field_change(tmp_path, monkeypatch):
    ws = tmp_path / "work"
    _write_inputs(ws, DEMO_INPUTS)
    _write_inputs(ws / "cups", NEW_INPUTS)
    msg = json.loads(NEW_INPUTS["messages.json"])
    msg["messages"][1]["order_line_no"] = 2
    _write_inputs(ws / "explicit", {**NEW_INPUTS, "messages.json": json.dumps(msg)})
    assert json.loads(NEW_INPUTS["orders.json"]) != json.loads(DEMO_INPUTS["orders.json"])

    local, url, state = demo.start_mock_server("local", None, "no_auth")
    srv = None
    try:
        srv = demo.ProductServer(demo.Workbench(ws, harness_profile="workbench", shell_backend="host",
                                                model_timeout=15, workflow_offline=False,
                                                models_path=tmp_path / "isolated-pool.json"))
        teacher, one, two = ["m-" + secrets.token_hex(6) for _ in range(3)]
        for name in (teacher, one, two):
            state.models.add(name)
            demo._upsert_model(srv, rid=name, display=name, wire=name, base_url=url,
                               api_key=None, allowed_roles=["main", "teacher", "student"])
            assert demo._probe_model(srv, name)["status"] == "completed"
        demo._set_roles(srv, main=teacher, teacher=teacher, student=one, reviewer=None)
        wf = demo._teach_and_publish(srv)["workflow"]
        # The scripted server returns only the two extracted items. It never sees the
        # expected eligibility, order line, pence or final review. No asset seeding.
        captured = []
        classify = demo._classify_prompt

        def capture(text):
            kind, category = classify(text)
            if kind == "retail_extract_or_replay":
                captured.append(text)
            return kind, category

        monkeypatch.setattr(demo, "_classify_prompt", capture)
        monkeypatch.setattr(demo, "DEMO_ITEMS", NEW_ITEMS)
        for label, model, folder in [("S1", one, "cups"), ("S2", two, "cups"), ("S2", two, "explicit")]:
            if label == "S2" and folder == "cups":
                demo._set_roles(srv, main=teacher, teacher=teacher, student=two, reviewer=None)
            offset = demo._all_positions(state)
            captured.clear()
            job = demo._submit_task(srv, wf, input_dir=folder, adaptive=True)
            task = srv.wait_task(job["id"])
            assert task["status"] == "completed", task.get("error")
            summary = task["workflow_summary"]
            assert summary["sha256"] == wf["sha256"]
            assert summary["role_decision"]["decisions"]["student"]["selected"] == model
            calls = demo._requests_since(state, offset)
            assert [(r["requested_model"],r["response_model"]) for r in calls] == [(model, model)]
            assert len(captured) == 1 and "700001" in captured[0] and "554495" not in captured[0]
            assert "two red cups" in captured[0] and "one blue cup" in captured[0]
            result = _assert_review(ws/"after_sales_review.json", explicit=folder=="explicit")
            print(json.dumps(dict(student=label, input_dir=folder, workflow=wf["sha256"],
                                  real_model_calls=0, mock_business_calls=len(calls), outcomes=result)))
    finally:
        if srv is not None:
            srv.close()
        local.shutdown()
        local.server_close()
