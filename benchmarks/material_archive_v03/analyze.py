#!/usr/bin/env python
"""Aggregate the material_archive A/B/C/D batches.

Reads ``<arm>/runs.jsonl`` and ``<arm>/summary.json`` and writes a material
level CSV plus a comparison JSON.  Missing usage stays ``null`` and is counted
separately; no cost is invented.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

ARMS = ("A-direct", "B-frozen", "C-qwen", "D-escalation")
OUTCOMES = ("correct_archive", "correct_hold", "correct_duplicate", "reasonable_hold",
            "archive_worthy_held", "wrong_archive", "evidence_invalid", "missing")


def load(path):
    rows = [json.loads(line) for line in (path / "runs.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
    return [row for row in rows if row.get("stage") == "execute"], summary


def material_rows(arm, rows):
    result = []
    for row in rows:
        for item in (row.get("grade") or {}).get("materials", []):
            result.append({
                "arm": arm, "case": row["case"], "repeat": row.get("repeat", 1),
                "source": item.get("source"), "semantic": bool(item.get("semantic")),
                "expected": item.get("expected"), "actual": item.get("actual"),
                "outcome": item.get("outcome"), "passed": item.get("passed"),
                "evidence_ok": item.get("evidence_ok"),
                "actual_category": item.get("actual_category"),
                "actual_archive_path": item.get("actual_archive_path"),
            })
    return result


def stats(rows, materials):
    counts = Counter(item["outcome"] for item in materials)
    semantic = Counter(item["outcome"] for item in materials if item["semantic"])
    calls = [model_call for row in rows for adapter_call in (row.get("calls") or [])
             for model_call in (adapter_call.get("model_calls") or [])]
    known = [call["usage"] for call in calls if call.get("usage") is not None]
    durations = [row.get("duration_ms") for row in rows if isinstance(row.get("duration_ms"), int)]
    evidence = [(check.get("valid", 0), check.get("total", 0))
                for row in rows for check in (row.get("checks") or [])
                if check.get("name") == "evidence_accuracy"]
    valid = sum(item[0] for item in evidence)
    total = sum(item[1] for item in evidence)
    return {
        "trials": len(rows),
        "passed": sum(bool(row.get("passed")) for row in rows),
        "mean_score": round(mean([row["grade"]["score"] for row in rows
                                  if (row.get("grade") or {}).get("score") is not None]), 2)
        if rows else None,
        "materials": len(materials),
        "outcomes": {name: counts.get(name, 0) for name in OUTCOMES},
        "semantic_outcomes": {name: semantic.get(name, 0) for name in OUTCOMES},
        "median_trial_ms": median(durations) if durations else None,
        "mean_trial_ms": round(mean(durations), 2) if durations else None,
        "total_trial_ms": sum(durations),
        "model_calls": len(calls),
        "calls_with_usage": len(known),
        "input_tokens": sum(item["input_tokens"] for item in known) if known else None,
        "output_tokens": sum(item["output_tokens"] for item in known) if known else None,
        "models": sorted({call.get("model") for call in calls if call.get("model")}),
        "evidence_accuracy": round(100 * valid / total, 2) if total else None,
        "evidence_units": [valid, total],
    }


def keyed(materials):
    return {(item["case"], item["repeat"], item["source"]): item for item in materials}


def per_trial(counts, trials):
    return round(counts / trials, 3) if trials else None


def compare(left, right, left_mats, right_mats):
    lrows, rrows = keyed(left_mats), keyed(right_mats)
    corrected = sum(1 for key, item in lrows.items()
                    if item["outcome"] not in {"correct_archive", "correct_duplicate",
                                               "correct_hold"}
                    and rrows.get(key, {}).get("outcome") in {"correct_archive",
                                                              "correct_duplicate"})
    new_false = sum(1 for key, item in lrows.items()
                    if item["outcome"] not in {"wrong_archive", "evidence_invalid"}
                    and rrows.get(key, {}).get("outcome") in {"wrong_archive",
                                                              "evidence_invalid"})
    delta_correct = (right["outcomes"]["correct_archive"]
                     + right["outcomes"]["correct_duplicate"]
                     - left["outcomes"]["correct_archive"]
                     - left["outcomes"]["correct_duplicate"])
    delta_wrong = (right["outcomes"]["wrong_archive"] + right["outcomes"]["evidence_invalid"]
                   - left["outcomes"]["wrong_archive"] - left["outcomes"]["evidence_invalid"])
    delta_ms = (right["mean_trial_ms"] or 0) - (left["mean_trial_ms"] or 0)
    token_delta = None
    if None not in (left["input_tokens"], right["input_tokens"],
                    left["output_tokens"], right["output_tokens"]):
        token_delta = (right["input_tokens"] + right["output_tokens"]
                       - left["input_tokens"] - left["output_tokens"])
    return {
        "delta_correct_archive": delta_correct,
        "delta_wrong_archive": delta_wrong,
        "corrected_errors": corrected,
        "new_false_passes": new_false,
        "delta_mean_trial_ms": round(delta_ms, 2),
        "delta_total_tokens": token_delta,
        "ms_per_extra_solved": round(delta_ms / delta_correct, 2) if delta_correct > 0 else None,
        "tokens_per_extra_solved": (round(token_delta / delta_correct, 2)
                                    if token_delta is not None and delta_correct > 0 else None),
        "per_trial": {
            "delta_correct_archive": per_trial(delta_correct, right["trials"]),
            "delta_wrong_archive": per_trial(delta_wrong, right["trials"]),
        },
    }


def fixed_cost(summary):
    def one(name):
        value = summary.get(name) or {}
        return {
            "calls": value.get("calls"),
            "duration_ms": value.get("adapter_duration_ms"),
            "input_tokens": value.get("input_tokens_known"),
            "output_tokens": value.get("output_tokens_known"),
            "calls_with_usage": value.get("calls_with_usage"),
        }
    return {"demonstrate": one("demonstrate"), "learn": one("learn"),
            "total_duration_ms": (summary.get("demonstrate") or {}).get("adapter_duration_ms", 0)
            + (summary.get("learn") or {}).get("adapter_duration_ms", 0),
            "total_tokens": None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--formal", type=Path,
                        default=Path(__file__).resolve().parent / "formal")
    parser.add_argument("--out", type=Path,
                        default=Path(__file__).resolve().parent / "comparison")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    loaded, all_materials = {}, []
    for arm in ARMS:
        folder = args.formal / arm
        if not (folder / "runs.jsonl").exists() or not (folder / "summary.json").exists():
            continue
        rows, summary = load(folder)
        materials = material_rows(arm, rows)
        all_materials.extend(materials)
        loaded[arm] = {"rows": rows, "summary": summary, "materials": materials,
                       "stats": stats(rows, materials)}
    fieldnames = ["arm", "case", "repeat", "source", "semantic", "expected", "actual",
                  "outcome", "passed", "evidence_ok", "actual_category",
                  "actual_archive_path"]
    with (args.out / "per-material.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_materials)
    comparison = {"arms": {arm: value["stats"] for arm, value in loaded.items()},
                  "fixed_cost": fixed_cost(loaded["B-frozen"]["summary"])
                  if "B-frozen" in loaded else None}
    if "B-frozen" in loaded and "C-qwen" in loaded:
        comparison["C_vs_B"] = compare(loaded["B-frozen"]["stats"], loaded["C-qwen"]["stats"],
                                       loaded["B-frozen"]["materials"],
                                       loaded["C-qwen"]["materials"])
    if "C-qwen" in loaded and "D-escalation" in loaded:
        comparison["D_vs_C"] = compare(loaded["C-qwen"]["stats"], loaded["D-escalation"]["stats"],
                                       loaded["C-qwen"]["materials"],
                                       loaded["D-escalation"]["materials"])
    if "A-direct" in loaded:
        a = loaded["A-direct"]["stats"]
        comparison["vs_A"] = {}
        for arm in ("C-qwen", "D-escalation"):
            if arm not in loaded:
                continue
            value = loaded[arm]["stats"]
            comparable = (value["outcomes"]["wrong_archive"] + value["outcomes"]["evidence_invalid"]
                          <= a["outcomes"]["wrong_archive"] + a["outcomes"]["evidence_invalid"]
                          and value["passed"] >= a["passed"] * 0.8)
            delta_ms = (a["mean_trial_ms"] or 0) - (value["mean_trial_ms"] or 0)
            token_saving = None
            if None not in (a["input_tokens"], value["input_tokens"],
                            a["output_tokens"], value["output_tokens"]):
                token_saving = (a["input_tokens"] + a["output_tokens"]
                                - value["input_tokens"] - value["output_tokens"])
            break_even = None
            if comparable and delta_ms > 0 and comparison.get("fixed_cost"):
                fixed = comparison["fixed_cost"]["total_duration_ms"]
                break_even = math.ceil(fixed / delta_ms)
            comparison["vs_A"][arm] = {
                "quality_comparable": comparable,
                "mean_trial_ms_ceil": math.ceil(a["mean_trial_ms"] or 0) - math.ceil(
                    value["mean_trial_ms"] or 0),
                "saving_per_trial_ms": round(delta_ms, 2),
                "saving_total_tokens": token_saving,
                "break_even_reuses_ms": break_even,
                "batch_average_seconds": {
                    "A": math.ceil((a["mean_trial_ms"] or 0) / 1000),
                    "arm": math.ceil((value["mean_trial_ms"] or 0) / 1000)},
            }
    (args.out / "comparison.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(comparison, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
