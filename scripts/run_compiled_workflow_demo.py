"""Offline compiled_workflow_v1 Workbench demo: Teacher compile -> Student admit -> L3 silent-error override.

Uses zero task-specific business code in GoalTree itself (`corporate_expense_audit` is synthesized
on startup from one policy + verified demo, admitted on a scripted Student replay, frozen into
`.kernel/workflows/`, and executed via the real Workbench approval & L1-L4 audit loop).

Usage:
  python -X utf8 scripts/run_compiled_workflow_demo.py --check
  python -X utf8 scripts/run_compiled_workflow_demo.py --port 8776 --open
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kernel.web import Workbench, make_server

EXPENSE_POLICY = json.dumps(
    {"version": "v1", "category_caps_cny": {"meal": 300, "hotel": 800, "rail": 1200}},
    ensure_ascii=False,
    indent=2,
)

DEMO_RECEIPTS = json.dumps(
    {
        "receipts": [
            {"id": "R-DEMO-1", "note": "Team lunch meal 220 CNY"},
            {"id": "R-DEMO-2", "note": "Client hotel stay 920 CNY"},
        ]
    },
    ensure_ascii=False,
    indent=2,
)

DEMO_EXPECTED = json.dumps(
    {
        "reviews": {
            "R-DEMO-1": {"amount_cny": 220, "category": "meal", "decision": "approve", "reason": "within_policy"},
            "R-DEMO-2": {"amount_cny": 920, "category": "hotel", "decision": "reject", "reason": "exceeds_cap"},
        }
    },
    sort_keys=True,
)

REPLAY_CASES = [
    {
        "id": "expense_admit_within_cap",
        "kind": "positive",
        "inputs": {
            "policy.json": EXPENSE_POLICY,
            "receipts.json": json.dumps({"receipts": [{"id": "R-ADMIT-1", "note": "High-speed rail 650 CNY"}]}),
        },
        "expected_writes": {
            "expense_audit.json": json.dumps(
                {"reviews": {"R-ADMIT-1": {"amount_cny": 650, "category": "rail", "decision": "approve", "reason": "within_policy"}}},
                sort_keys=True,
            )
        },
    },
    {
        "id": "expense_admit_over_cap",
        "kind": "edge",
        "inputs": {
            "policy.json": EXPENSE_POLICY,
            "receipts.json": json.dumps({"receipts": [{"id": "R-ADMIT-2", "note": "Hotel room 880 CNY"}]}),
        },
        "expected_writes": {
            "expense_audit.json": json.dumps(
                {"reviews": {"R-ADMIT-2": {"amount_cny": 880, "category": "hotel", "decision": "reject", "reason": "exceeds_cap"}}},
                sort_keys=True,
            )
        },
    },
]

LIVE_BATCH_RECEIPTS = json.dumps(
    {
        "receipts": [
            {"id": "R-LIVE-1", "note": "Working meal 180 CNY"},
            {"id": "R-LIVE-2", "note": "Hotel stay 950 CNY (conference trip)"},
        ]
    },
    ensure_ascii=False,
    indent=2,
)

COMPILED_PIPELINE_CODE = """
import json

def run(inputs, extracted):
    policy = json.loads(inputs["policy.json"])
    receipts = {r["id"]: r for r in json.loads(inputs["receipts.json"])["receipts"]}
    caps = policy["category_caps_cny"]
    reviews = {}
    items = []
    for idx, entry in enumerate(extracted.get("items") or []):
        rid = entry["receipt_id"]
        cat = entry["category"]
        amt = entry["amount_cny"]
        raw = receipts.get(rid) or {}
        src = raw.get("note", "")
        cap = caps.get(cat)
        if cap is None:
            decision, reason = "hold", "unknown_category"
        elif amt > cap:
            decision, reason = "reject", "exceeds_cap"
        else:
            decision, reason = "approve", "within_policy"
        reviews[rid] = {"amount_cny": amt, "category": cat, "decision": decision, "reason": reason}
        items.append({
            "item_id": rid,
            "extracted_index": idx,
            "source_text": src,
            "audit_context": {"category_cap_cny": cap, "policy_version": policy.get("version")},
            "category": cat,
            "amount_cny": amt,
            "decision": decision,
            "reason": reason,
        })
    return {
        "status": "completed",
        "writes": {"expense_audit.json": json.dumps({"reviews": reviews}, sort_keys=True)},
        "items": items,
        "invariants": [],
        "audit_targets": [],
    }
""".strip()


class CompiledExpenseDemoClient:
    """Offline dual-role scripted client for zero-API-key Workbench verification."""

    model = "offline-scripted-compiled-demo / no LLM"
    supports_prompt_cache = False
    last_completion_metadata = {}

    def __init__(self):
        self.prompts = []

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        self.last_completion_metadata = {
            "input_tokens": len(prompt) // 4,
            "output_tokens": 64,
            "source": "scripted_fixture_no_model",
            "api_requests": 0,
        }
        if "Teacher Workflow Compiler" in prompt:
            return json.dumps(
                {
                    "kind": "compiled_workflow_v1",
                    "pipeline_code": COMPILED_PIPELINE_CODE,
                    "extract_contract": {
                        "required": True,
                        "student_prompt": "Extract each receipt item as {receipt_id, category, amount_cny}.",
                        "input_files": ["receipts.json"],
                        "item_schema": {
                            "required_fields": ["receipt_id", "category", "amount_cny"],
                            "field_types": {"receipt_id": "str", "category": "str", "amount_cny": "pos_int"},
                            "field_enums": {"category": ["meal", "hotel", "rail"]},
                            "allow_empty": True,
                        },
                        "normalization": ["fenced_json", "wrapper_object_array", "item_array"],
                    },
                    "audit_policy": {
                        "check_invariants": True,
                        "high_risk_conditions": [
                            {
                                "name": "high_value_approve",
                                "all": [
                                    {"field": "decision", "eq": "approve"},
                                    {"field": "amount_cny", "gte": 500},
                                ],
                            }
                        ],
                        "sample_rate": 0.0,
                        "context_files": ["policy.json"],
                        "audit_prompt": "Verify extracted category and amount_cny against receipt note and policy caps.",
                    },
                },
                ensure_ascii=False,
            )
        if '"student_extracted"' in prompt:
            if "950 CNY" in prompt and '"amount_cny": 600' in prompt:
                return json.dumps(
                    {
                        "verdict": "OVERRIDE",
                        "corrected_item": {"receipt_id": "R-LIVE-2", "category": "hotel", "amount_cny": 950},
                        "drop_item": False,
                        "reason": "raw note states 950 CNY; student silently under-reported 600 under cap",
                    },
                    ensure_ascii=False,
                )
            return json.dumps({"verdict": "PASS", "corrected_item": None, "drop_item": False, "reason": "matched"}, ensure_ascii=False)
        if "R-ADMIT-1" in prompt:
            return json.dumps({"items": [{"receipt_id": "R-ADMIT-1", "category": "rail", "amount_cny": 650}]})
        if "R-ADMIT-2" in prompt:
            return json.dumps({"items": [{"receipt_id": "R-ADMIT-2", "category": "hotel", "amount_cny": 880}]})
        if "R-LIVE-1" in prompt:
            # Simulates a schema-valid Student silent error on R-LIVE-2 (950 -> 600, sneaking under the 800 cap)
            return json.dumps(
                {
                    "items": [
                        {"receipt_id": "R-LIVE-1", "category": "meal", "amount_cny": 180},
                        {"receipt_id": "R-LIVE-2", "category": "hotel", "amount_cny": 600},
                    ]
                }
            )
        return json.dumps({"items": []})


def prepare_workspace(directory: Path) -> None:
    (directory / "policy.json").write_text(EXPENSE_POLICY, encoding="utf-8")
    (directory / "receipts.json").write_text(LIVE_BATCH_RECEIPTS, encoding="utf-8")
    (directory / "README.md").write_text(
        "# GoalTree 零硬编码编译 + L3 静默错拦截演示（corporate_expense_audit）\n\n"
        "1. 仓库源码无任何报销规则，启动时由 Teacher 自动编译并经脚本化 Student 2/2 准入后冻结为 `compiled_workflow_v1`。\n"
        "2. 右下角运行区选择 `corporate-expense-audit v1（编译流）`，点击「运行当前批次」。\n"
        "3. 脚本化小模型故意在 `R-LIVE-2` 上注入格式合法的静默错（950→600），L3 审计将实时拦截并纠偏为 `reject / 950 / exceeds_cap`。\n",
        encoding="utf-8",
    )


def bootstrap_compiled_workflow(app: Workbench) -> dict:
    return app.compile_and_freeze_workflow(
        {
            "name": "corporate-expense-audit",
            "family": "corporate_expense_audit",
            "task_description": "Audit corporate receipts against category caps in policy.json and write expense_audit.json.",
            "demo_inputs": {"policy.json": EXPENSE_POLICY, "receipts.json": DEMO_RECEIPTS},
            "demo_expected_writes": {"expense_audit.json": DEMO_EXPECTED},
            "policy_files": ["policy.json"],
            "replay_cases": REPLAY_CASES,
            "outputs": ["expense_audit.json"],
        }
    )


def run_self_check() -> dict:
    with tempfile.TemporaryDirectory(prefix="goaltree-compiled-demo-") as tmp:
        workspace = Path(tmp).resolve()
        prepare_workspace(workspace)
        app = Workbench(
            workspace,
            model_factory=CompiledExpenseDemoClient,
            harness_profile="workbench",
            shell_backend="host",
            load_env=False,
        )
        compiled = bootstrap_compiled_workflow(app)
        assert compiled["status"] == "admitted"
        assert compiled["admission"]["passed"] == 2 and compiled["admission"]["total"] == 2
        wf = compiled["workflow"]

        submitted = app.submit(
            {
                "policy": "auto",
                "workflow": {"name": wf["name"], "version": wf["version"], "sha256": wf["sha256"]},
            }
        )
        task_id = submitted["id"]
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            snap = app.task(task_id).view()
            if snap["status"] in {"completed", "failed", "stopped"}:
                break
            time.sleep(0.05)
        snap = app.task(task_id).view()
        assert snap["status"] == "completed", snap
        audit_summary = snap["workflow_summary"]["audit_summary"]
        assert audit_summary["overrides"] == 1, audit_summary
        output = json.loads((workspace / "expense_audit.json").read_text(encoding="utf-8"))
        r2 = output["reviews"]["R-LIVE-2"]
        assert r2 == {"amount_cny": 950, "category": "hotel", "decision": "reject", "reason": "exceeds_cap"}, r2
        return {
            "ok": True,
            "workspace": str(workspace),
            "compiled_workflow": wf,
            "admission": {"passed": compiled["admission"]["passed"], "total": compiled["admission"]["total"]},
            "audit_summary": audit_summary,
            "r_live_2_corrected": r2,
            "model_calls": 0,
            "mode": "scripted-offline",
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8776)
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true", help="Run headless compile+admit+execute self-check and exit")
    args = parser.parse_args(argv)

    if args.check:
        report = run_self_check()
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
        return 0

    directory = args.output or Path(tempfile.mkdtemp(prefix="goaltree-compiled-demo-"))
    directory = directory.resolve()
    if directory.exists() and any(directory.iterdir()):
        parser.error("--output must be an empty or new directory")
    directory.mkdir(parents=True, exist_ok=True)
    prepare_workspace(directory)
    app = Workbench(
        directory,
        model_factory=CompiledExpenseDemoClient,
        harness_profile="workbench",
        shell_backend="host",
        load_env=False,
    )
    compiled = bootstrap_compiled_workflow(app)
    server = make_server(app, args.port)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(
        json.dumps(
            {
                "url": url,
                "workspace": str(directory),
                "compiled_workflow": compiled["workflow"],
                "model_calls": 0,
                "mode": "scripted-offline",
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
