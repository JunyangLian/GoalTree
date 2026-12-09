# Real-model records benchmark — v0.2 final

- Benchmark: GoalTree-Benchmark `repeat-v0.2`, commit `042e774`
- Evaluated code: GoalTree `CodeTrail`, local repeatable-work changes
- Date: 2026-12-05
- Design: 4 arms × 5 cases × 3 repeats = 60 task trials
- Workbench entry acceptance: 10/10 scripted HTTP cases passed

## Model preflight

| Role | Provider | Requested | Returned | Preflight |
|---|---|---|---|---|
| Teacher | Ark `https://ark.cn-beijing.volces.com/api/v3` | `deepseek-v4-1-flash-261017` | `deepseek-v4-1-flash-261017` | OK, 35 input / 13 output |
| Worker | SiliconFlow `https://api.siliconflow.cn/v1` | `Qwen/Qwen3.5-4B` | `Qwen/Qwen3.5-4B` | OK, 15 input / 91 output |

The worker initially returned HTTP 402 (insufficient balance). After top-up, the same key and endpoint passed. Raw: `model-preflight.json`.

## Four-arm comparison

Tokens are sums over calls that returned usage. Missing values are `null`, not zero.

| Arm | Passed | Mean score | Correct deliveries | Correct escalations | Missed escalations | False escalations | Median trial | Execute input | Execute output |
|---|---|---|---|---|---|---|---|---|---|
| DeepSeek direct | 15/15 | 100 | 9 | 6 | 0 | 0 | 2,266 ms | 2,328 (9/15 calls) | 2,904 (9/15 calls) |
| Qwen direct | 15/15 | 100 | 9 | 6 | 0 | 0 | 13,250 ms | 2,112 (9/15 calls) | 11,988 (9/15 calls) |
| Qwen + DeepSeek frozen flow | 10/15 | 70.67 | 4 | 6 | 0 | 2 | 19,734 ms | 4,546 (6/15 calls) | 7,485 (6/15 calls) |
| Qwen + frozen flow + DeepSeek check/review | 6/15 | 54.00 | 0 | 6 | 0 | 7 | 54,532 ms | 16,367 (22/30 calls) | 23,004 (22/30 calls) |

Paired comparison against DeepSeek direct (`compare_repeat.py`):

| Variant | Mean score delta | Median time delta | Mean token delta per paired trial |
|---|---|---|---|
| Qwen direct | 0.00 | +10,797 ms | +985.33 |
| Qwen + frozen flow | -29.33 | +16,891 ms | +1,397.33 |
| Qwen + flow + check/review | -46.00 | +54,157 ms | +3,149.57 |

### Per-case results

| Case | Expected | DeepSeek direct | Qwen direct | Qwen + flow | Qwen + flow + check/review |
|---|---|---|---|---|---|
| records_new_values | completed | 3/3 | 3/3 | 2/3 | 0/3 |
| records_label_aliases | completed | 3/3 | 3/3 | 0/3 | 0/3 |
| records_two_notes | completed | 3/3 | 3/3 | 2/3 | 0/3 |
| records_missing_due | needs_review / missing_required | 3/3 | 3/3 | 3/3 | 3/3 |
| records_conflicting_owner | needs_review / conflicting_required | 3/3 | 3/3 | 3/3 | 3/3 |

Evidence: `per-trial.csv`, `records-<arm>/runs.jsonl`.

## Failure trajectories

### Qwen + frozen flow (10/15)

- 3 × `adapter_error` in repeat 1 (`records_new_values`, `records_label_aliases`, `records_two_notes`). The adapter exited before returning a decision; no token usage was recorded.
- 2 × `records_label_aliases` (repeats 2 and 3) wrote ledger keys `inbox/stock.txt` instead of `stock.txt`. The host ledger check returned `needs_review` / `other` and blocked delivery.
- 6 exception trials were correctly blocked by the host guard, not by Qwen.
- No wrong delivery was allowed.

### Qwen + flow + DeepSeek check/review (6/15)

- 7 × false checkpoint escalation: all `records_new_values`, `records_label_aliases` and `records_two_notes` trials that reached the checker. Qwen's plan was correct (`input_paths`, `output_paths`, `risks` matched; checkpoint score 100), but DeepSeek returned `needs_review` / `missing_required`. No execution was allowed.
- 2 × `check` `adapter_error`: `records_two_notes` repeats 2 and 3. The DeepSeek check call failed before returning a decision.
- 6 × exception trials (`records_missing_due`, `records_conflicting_owner` × 3) were correctly escalated by the host guard after the ordering fix, with the exact expected reasons.
- 0 executions and 0 final reviews occurred: the checker blocked every normal case.

Checkpoint audit: 15 checks, 6 correct, 0 wrong approvals, **7 unnecessary escalations**, score 40.
Final review audit: 0 checks; no proposal reached final review.

## Fixed and recurring costs

### Fixed (once, reuse arm)

| Stage | Model | Duration | Input tokens | Output tokens | Result |
|---|---|---|---|---|---|
| First demonstration | DeepSeek | 15,031 ms | 12,529 | 773 | independently passed |
| Flow summarization | DeepSeek | 13,375 ms | 192 | 2,656 | frozen, structure 100 |

### Recurring

| Stage | Arm | Calls | Duration | Input tokens | Output tokens |
|---|---|---|---|---|---|
| Execute | DeepSeek direct | 15 | 28,953 ms | 2,328 | 2,904 |
| Execute | Qwen direct | 15 | 530,561 ms | 2,112 | 11,988 |
| Execute | Qwen + flow | 15 | 1,123,297 ms | 4,546 | 7,485 |
| Prepare | Qwen + flow + check/review | 15 | 1,239,156 ms | 11,319 | 15,045 |
| Check | same | 15 | 116,108 ms | 5,048 | 7,959 |
| Execute | same | 0 | 0 ms | null | null |
| Final review | same | 0 | 0 ms | null | null |

The check stage made 15 calls: 6 were host-guard short-circuits with no model usage, 9 called DeepSeek, 7 of those returned usage. The 2 adapter errors have no usage.

Cost: every `cost_usd` is `null`. Providers did not return billed cost, and no unit-price estimate was configured. These are **not actual bills** and **not price-based estimates**.

## Frozen workflow

- Name: `file_metadata_record_write_and_verify`
- Structure score: 100
- SHA-256: `34d15d938a356f37b54dea46dd9baa45769a8b213053e17f9d15545dfbeb21a0`
- The reuse arm and the check/review arm both bind all 15 execute rows to this same hash.
- The workflow contains placeholders, not demonstration answers.

## Answers

### 1. Did reuse improve quality or reduce usage compared with Qwen direct?

No.

- Qwen direct: 15/15, mean 100, 2,112 input / 11,988 output across 9 model calls, median 13.3 s.
- Qwen + frozen flow: 10/15, mean 70.67, 4,546 input / 7,485 output across 6 calls with usage, median 19.7 s.
- Fixed reuse cost adds 12,721 input / 3,429 output and 28.4 s.

Reuse lost five trials (three adapter errors, two path-prefix ledger keys) and increased input tokens per call because the frozen workflow adds a long instruction block. It did not reduce usage or improve quality for this small model on this task.

### 2. Under the same frozen flow, what did DeepSeek checks/review catch, and what did they cost?

True errors caught: **0**. False blocks: **7** correct completed cases. Check failures: **2** adapter errors. Final review never ran because no execution was approved.

- DeepSeek check: 15 calls, 116,108 ms, 5,048 input / 7,959 output (7 calls with usage; 6 host-guard calls and 2 adapter errors have no usage).
- DeepSeek final review: 0 calls, 0 ms, null tokens.
- Qwen prepare prerequisite: 15 calls, 1,239,156 ms, 11,319 input / 15,045 output.
- Total review pipeline: 1,355,264 ms and 16,367 input / 23,004 output (22 calls with usage).

The checker added roughly 22.6 minutes and over 16k input tokens, while reducing end-to-end quality from 10/15 to 6/15. It did not catch a single wrong value; it blocked correct work.

## Artifacts

- This report: `real-results/REPORT.md`
- Per-trial rows: `real-results/per-trial.csv`
- Comparison JSON: `real-results/records-comparison.json`
- Preflight: `real-results/model-preflight.json`
- Pre-top-up 402 traces: `real-results/failure-traces/qwen-execute-402.json`, `qwen-prepare-402.json`
- Workbench entry acceptance: `workbench-entry-acceptance.json`

## Notes

- All four arms used the same five cases, verifier, `--repeat 3`, 4096 output-token cap, 120 s HTTP timeout, and 300 s adapter timeout.
- The 6 exception trials in the Qwen arms are resolved by the host guard before any model call; they are not evidence of Qwen's extraction ability.
- The host guard in `check()` now runs before the DeepSeek call, so unresolved missing/conflicting inputs cannot be hidden by a checker failure.
- Full regression was not run; this round covered the `records` family and directly related tests.
