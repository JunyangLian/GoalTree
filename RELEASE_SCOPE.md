# Release scope

Status: local release candidate, not committed or pushed. Branch `master`, HEAD
`37b09b3c96035e0142cc59e946849b88d947356e`.

## Include in the public package

Code and docs:

- `README.md` — portfolio entry points, offline demos, architecture, retail results.
- `docs/case-study-retail-after-sales.md` — interview case study.
- `pico/*_flow.py`, `pico/repeatable.py`, `pico/workflow_schema.py`, `pico/workflow_routing.py` — executable flows and freeze/reuse runtime.
- `scripts/goaltree_repeat_adapter.py` — benchmark adapter.
- `tests/test_*_flow.py`, `tests/test_repeatable.py`, `tests/test_workflow_routing.py` — targeted regressions.
- `benchmarks/material_archive_v03/` — material archive family, frozen workflow, report and workbench verification scripts.
  - Keep: `REPORT.md`, `frozen-workflow.json`, `cases.json`, `verifier.json`, `material_scoring.py`, `run_pair.py`, `analyze.py`, `workbench_verify/{DELIVERY_REPORT.md,replay_delivery.py,browser_acceptance.py,browser_*.png,browser_acceptance.json,replay_post.json}`.
  - Exclude local state: `formal/*/_state`, `smoke/*/_state`, `workbench_verify/*_workspace`, `workbench_verify/drift_*`, `workbench_verify/replay_*` except the final `replay_post.json`.
- `benchmarks/agent_scenarios/` and other benchmark docs referenced by README (publish only the scripts and manifests needed to reproduce).

Modified tracked files (all part of the release unless noted):

```
README.md
pico/evolution.py
pico/providers/clients.py
pico/web.py
pico/web_assets/app.js
pico/web_assets/index.html
pico/web_assets/style.css
scripts/check_workbench_http.py
```

New untracked files/directories currently in the worktree:

```
benchmarks/dispatch_v03/
benchmarks/executable_v03/
benchmarks/material_archive_v03/
benchmarks/repeat_records/
docs/case-study-retail-after-sales.md
pico/asset_loan_flow.py
pico/evidence_packet_flow.py
pico/inventory_flow.py
pico/ledger_flow.py
pico/material_flow.py
pico/procurement_flow.py
pico/quality_flow.py
pico/repeatable.py
pico/retail_flow.py
pico/schedule_flow.py
pico/ticket_flow.py
pico/workflow_routing.py
pico/workflow_schema.py
scripts/goaltree_repeat_adapter.py
tests/test_asset_loan_flow.py
tests/test_evidence_packet_flow.py
tests/test_inventory_flow.py
tests/test_ledger_flow.py
tests/test_material_flow.py
tests/test_procurement_flow.py
tests/test_quality_flow.py
tests/test_repeatable.py
tests/test_retail_flow.py
tests/test_schedule_flow.py
tests/test_ticket_flow.py
tests/test_workflow_routing.py
```

## Exclude

- `.env`, `.env.*`, keys and any local provider configuration (already ignored).
- `artifacts/`, `.pico/`, `__pycache__/`, `.pytest_cache/`, `release/`, `validation/`.
- Local run state under `benchmarks/**/{formal,smoke,workbench_verify}/*/_state`, `*_workspace`, `drift_*`, and historical `repeat_*` run directories.
- Personal interview/resume notes matched by `.gitignore`.

## Retail teacher→student closure (2026-12-09)

Modified: `pico/retail_flow.py`, `pico/repeatable.py`, `pico/web.py`, `pico/runtime.py`,
`pico/web_assets/app.js`, `README.md`, `tests/test_retail_flow.py`.

New: `pico/retail_samples.py`; `tests/test_retail_workflow_teacher.py`,
`tests/test_workbench_retail_workflow.py`, `tests/test_workbench_retail_resume.py`,
`tests/test_retail_workflow_privacy.py`, `tests/test_workflow_roles.py`,
`tests/test_context_overflow.py`; `scripts/retail_workflow_demo_support.py`,
`scripts/run_retail_workflow_demo.py`, `scripts/verify_retail_workflow.py`,
`scripts/verify_workbench_retail_fixes.py`; `docs/retail-workflow-evidence.json`,
`docs/workbench-fix-evidence.json`, `docs/retail-workflow-fixes.md`.

Candidate admission (2026-12-10): `pico/retail_admission.py` (host-owned
challenge replay), `WorkflowCandidateStore` in `pico/repeatable.py`, teaching
and publish endpoints in `pico/web.py`, candidate UI in `pico/web_assets/app.js`,
`tests/test_retail_admission.py`, and updated README/demo docs.

Verification: 88 targeted tests passed; `scripts/verify_workbench_retail_fixes.py`
reported all six HTTP checks true, including the blocked negative candidate and rejected publication hashes.

## Verification for this scope

```
python -m pytest tests/test_retail_flow.py tests/test_repeatable.py -q
python benchmarks/material_archive_v03/workbench_verify/replay_delivery.py --label post
python benchmarks/material_archive_v03/workbench_verify/browser_acceptance.py
```

Current results: 23 passed; replay 5/5; browser 16/16. The browser run starts a real Workbench HTTP server and drives local Edge with scripted model replies; no API key is used.
