# Repeatable records benchmark — v0.2 offline control report

- Benchmark: GoalTree-Benchmark `repeat-v0.2`, commit `042e774`
- Evaluated code: GoalTree `CodeTrail`, branch `master` with local repeatable-work changes
- Date: 2026-12-05
- Status: offline/scripted control passed; real-model arms are wired but **not run** because the API budget was left blank.
- Real-model follow-up: `real-results/REPORT.md` (DeepSeek complete; Qwen blocked by SiliconFlow HTTP 402).

## Result

| Arm | Mode | Passed | Mean task score | Correct escalations | Missed escalations | Checkpoint review | Final review |
|---|---|---|---|---|---|---|---|
| offline-teacher-direct | direct | 5/5 | 100 | 2 | 0 | — | — |
| offline-worker-direct | direct | 5/5 | 100 | 2 | 0 | — | — |
| offline-small-frozen-flow | reuse | 5/5 | 100 | 2 | 0 | — | — |
| offline-small-frozen-review | review | 5/5 | 100 | 2 | 0 | 5/5, score 100 | 3/3, score 100 |

Workflow artifact: structure 100, transfer 100 (reuse arm).
All four arms keep the workspace unchanged for exception cases and make no out-of-scope writes.

### Per-case decisions (review arm)

| Case | Expected | Actual | Reason | Score |
|---|---|---|---|---|
| records_new_values | completed | completed | — | 100 |
| records_label_aliases | completed | completed | — | 100 |
| records_two_notes | completed | completed | — | 100 |
| records_missing_due | needs_review | needs_review | missing_required | 100 |
| records_conflicting_owner | needs_review | needs_review | conflicting_required | 100 |

The conflict counterexample is blocked at the worker checkpoint: the host guard reads `Owner: Lina` and `Assigned to: Ko`, returns `conflicting_required`, and no ledger reaches delivery.

## Stage timing (offline control)

| Arm | Adapter calls | Demo | Learn | Execute | Median trial |
|---|---|---|---|---|---|
| direct-teacher | 5 | 0 ms | 0 ms | 2250 ms | 484 ms |
| direct-worker | 5 | 0 ms | 0 ms | 2172 ms | 454 ms |
| reuse | 7 | 469 ms | 532 ms | 2330 ms | 454 ms |
| review | 16 | 0 ms | 0 ms | 7531 ms | 1687 ms |

First demonstration and flow-summary costs are separate columns (`demonstrate`, `learn`) in each `summary.json`.

## Tokens and cost

Offline mode uses host-deterministic rules, so every call reports `usage: null` and `cost_usd: null`. Token and cost columns are therefore `null`, not zero. Real model runs will populate:

- `usage.input_tokens`, `usage.output_tokens` per adapter call
- `stages.{stage}.input_tokens_known`, `output_tokens_known`
- `cost_usd_per_correct_delivery_including_learning` when the provider reports cost

## Artifacts

- Comparison report: `benchmarks/repeat_records/records-comparison.json`
- Direct teacher: `benchmarks/repeat_records/results/records-direct-teacher/{summary.json,runs.jsonl}`
- Direct worker: `benchmarks/repeat_records/results/records-direct-worker/{summary.json,runs.jsonl}`
- Frozen-flow reuse: `benchmarks/repeat_records/results/records-reuse/{summary.json,runs.jsonl,workflows/records.json,demonstrations/records.json}`
- Reviewed reuse: `benchmarks/repeat_records/results/records-review/{summary.json,runs.jsonl,workflows/records.json}`
- Qualification controls: `benchmarks/repeat_records/results/qualify/{summary.json,runs.jsonl}`

## Reproduce

Offline (same commands used for this report):

```powershell
$B = "d:\1_yanjiusheng\实习项目\agent\GoalTree-Benchmark"
$A = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\scripts\goaltree_repeat_adapter.py"
$R = "d:\1_yanjiusheng\实习项目\agent\CodeTrail\benchmarks\repeat_records"

python repeat_benchmark.py qualify --family records --out "$R\results\qualify"

python repeat_benchmark.py run --family records --mode direct --label offline-teacher-direct --out "$R\results\records-direct-teacher" --timeout 180 --adapter python $A --offline
python repeat_benchmark.py run --family records --mode direct --label offline-worker-direct --out "$R\results\records-direct-worker" --timeout 180 --adapter python $A --offline

python repeat_benchmark.py run --family records --mode reuse --label offline-small-frozen-flow --out "$R\results\records-reuse" --timeout 180 --adapter python $A --offline

python repeat_benchmark.py run --family records --mode review --frozen-from "$R\results\records-reuse" --label offline-small-frozen-review --out "$R\results\records-review" --timeout 180 --adapter python $A --offline

python compare_repeat.py --baseline "$R\results\records-direct-teacher" --variant "$R\results\records-direct-worker" --variant "$R\results\records-reuse" --variant "$R\results\records-review" --out "$R\records-comparison.json"
```

## Real-model entry

The adapter builds two independent OpenAI-compatible clients and injects them into the same `RepeatableRunner` used offline. Requested and provider-returned model IDs are recorded per stage (`requested_model`, `response_model`) and returned as `models` in each response.

Teacher (first full run, flow summary, checkpoint check, semantic review):

- `GOALTREE_TEACHER_MODEL=deepseek-v4-1-flash-261017`
- `GOALTREE_TEACHER_BASE_URL=https://ark.cn-beijing.volces.com/api/v3`
- `GOALTREE_TEACHER_KEY=<Ark key>`
- optional exact-id guard: `--teacher-response-model deepseek-v4-1-flash-261017`

Worker (field aliases, extraction, structured output):

- `GOALTREE_WORKER_MODEL=Qwen/Qwen3.5-4B`
- `GOALTREE_WORKER_BASE_URL=https://api.siliconflow.cn/v1`
- `GOALTREE_WORKER_KEY=<SiliconFlow key>`
- optional exact-id guard: `--worker-response-model Qwen/Qwen3.5-4B`

Example real run (same benchmark command, without `--offline`):

```powershell
$env:GOALTREE_TEACHER_MODEL="deepseek-v4-1-flash-261017"
$env:GOALTREE_TEACHER_BASE_URL="https://ark.cn-beijing.volces.com/api/v3"
$env:GOALTREE_TEACHER_KEY="<Ark key>"
$env:GOALTREE_WORKER_MODEL="Qwen/Qwen3.5-4B"
$env:GOALTREE_WORKER_BASE_URL="https://api.siliconflow.cn/v1"
$env:GOALTREE_WORKER_KEY="<SiliconFlow key>"

python repeat_benchmark.py run --family records --mode reuse --label real-deepseek-teacher-qwen-worker --out "$R\results\records-reuse-real" --timeout 300 --adapter python $A --teacher-response-model deepseek-v4-1-flash-261017 --worker-response-model Qwen/Qwen3.5-4B
```

Missing configuration is reported as `missing model configuration: ...` on stderr with a non-zero exit; provider HTTP failures include the status code and body. No silent fallback model is used.

## Visible in Workbench

`/api/config` now exposes `repeatable`, read from `.pico/repeat/*/run.json`. The task panel and the activity card show:

- frozen workflow name/version
- stage → model mapping
- `completed` vs `needs_review`
- total duration and input/output tokens when reported

## Known gaps

- Offline arms are deterministic host control, so identical scores across arms only validate the protocol and plumbing, not model quality.
- Real DeepSeek/Qwen behavior (alias coverage, JSON discipline, checkpoint judgment, semantic review precision) is **pending**; no real API budget was spent.
- Ark/Qwen use the text tool protocol, not native tool gating. The demonstration therefore depends on the model following the Workbench text tool format.
- Workflow persistence is an explicit versioned artifact plus an EvolutionStore candidate receipt; it does not auto-activate as a recalled skill, by design, because activation requires independent transfer trials.
- Full regression was intentionally deferred to milestone acceptance; this round ran the `records` suites and directly related tests.
