# CodeTrail Review Pack

Current evaluation scope and claim boundaries: [evaluation evidence](../evaluation-scope.md). Historical scripted regression, controlled ablation, and real-model walkthroughs must not be reported as one model-capability score.

## Project pitch

CodeTrail is a lightweight local coding agent harness for repository-grounded engineering tasks. It wraps a model with workspace context, explicit tools, state tracking, memory, run artifacts, and benchmark evidence.

## Architecture map

- `kernel.cli` wires configuration, provider clients, workspace context, and the runtime.
- `kernel.runtime.Kernel` coordinates the agent control surface.
- `kernel.context_manager` builds bounded model context from prefix, memory, history, and the current request.
- `kernel.tools` defines the explicit tool allowlist used by the runtime.
- `kernel.run_store` writes per-run artifacts for review and replay.

## Benchmark evidence

Benchmark runs should preserve reproducibility metadata, task rows, summary counts, and failure categories so reviewers can distinguish runtime regressions from task or provider failures.

## Sample run artifact list

- `.kernel/runs/<run_id>/task_state.json`
- `.kernel/runs/<run_id>/trace.jsonl`
- `.kernel/runs/<run_id>/report.json`
