"""Three-tier Goal Orchestrator for mid-flight goal evolution under strict hierarchy.

Communication & escalation boundaries enforced by the host:
  1. User <-> Teacher ONLY: users express initial or changed goals in natural language
     and clarify ambiguities exclusively with the Teacher Agent.
  2. Student Worker runs incremental batches autonomously (`student_autonomous`)
     via frozen `compiled_workflow_v1` specs and NEVER directly contacts the user.
  3. Student -> Teacher (`student_to_teacher`): L1 schema recovery, L2 invariant
     alarms, L3 high-risk semantic overrides, and non-ambiguous workflow evolution
     + regression admission repairs are resolved internally between Teacher and Student.
  4. Teacher -> User (`teacher_to_user`): triggered ONLY when a user request has
     underspecified business rules/thresholds that cannot be safely guessed, or when
     all bounded compile/repair attempts fail admission or runtime recovery.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Callable

from .compiled_runner import CompiledWorkflowError, execute_compiled_workflow
from .workflow_compiler import (
    COMPILED_KIND,
    _parse_json_reply,
    admit_compiled_workflow,
    build_compiler_prompt,
    compile_compiled_workflow,
    teacher_compile_workflow,
)

TIER_STUDENT = "student_autonomous"
TIER_STUDENT_TO_TEACHER = "student_to_teacher"
TIER_TEACHER_TO_USER = "teacher_to_user"


class GoalOrchestrator:
    """Host orchestrator managing incremental compiled batches and mid-flight goal evolution."""

    def __init__(
        self,
        *,
        family: str,
        teacher_fn: Callable[[str], str],
        student_fn: Callable[[str], str],
        max_compile_rounds: int = 3,
        timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(family, str) or not family.strip():
            raise ValueError("family must be a non-empty string")
        if max_compile_rounds < 1:
            raise ValueError("max_compile_rounds must be >= 1")
        self.family = family.strip()
        self.teacher_fn = teacher_fn
        self.student_fn = student_fn
        self.max_compile_rounds = int(max_compile_rounds)
        self.timeout_seconds = float(timeout_seconds)

        self.active_spec: dict | None = None
        self.active_version: int = 0
        self.version_history: list[dict] = []
        self.batch_history: list[dict] = []
        self.escalation_log: list[dict] = []
        self.pending_goal: dict | None = None
        self.user_dialog: list[dict] = []

    def _assess_goal(
        self,
        goal_text: str,
        *,
        is_evolution: bool,
        active_spec: dict | None,
        demo_inputs: dict[str, str] | None,
        demo_expected_writes: dict[str, str] | None,
    ) -> dict:
        context = {
            "family": self.family,
            "is_evolution": is_evolution,
            "active_version": self.active_version,
            "goal_text": goal_text,
            "has_demo_inputs": bool(demo_inputs),
            "has_demo_expected_writes": bool(demo_expected_writes),
            "demo_input_keys": sorted((demo_inputs or {}).keys()),
        }
        if active_spec is not None:
            context["active_extract_fields"] = (
                (active_spec.get("extract_contract") or {}).get("item_schema") or {}
            ).get("required_fields", [])
        prompt = (
            "You are the Teacher Agent deciding whether a user goal/requirement can be safely "
            "compiled into an executable workflow WITHOUT guessing missing business rules.\n"
            "Set `needs_user_clarification=true` ONLY when the goal references a policy exception, "
            "threshold, approval criterion, or classification rule whose concrete numbers, conditions, "
            "or identification signals are NOT specified in `goal_text` or `demo_inputs`.\n"
            "If all thresholds, fields, and decision rules are explicitly given, set `needs_user_clarification=false`.\n"
            'Return ONLY valid JSON: {"needs_user_clarification": <bool>, '
            '"missing_decisions": [<str>], "questions": [<str>], "change_summary": "<brief>"}.\n\n'
            f"Context:\n{json.dumps(context, ensure_ascii=False)}"
        )
        raw = self.teacher_fn(prompt)
        parsed = _parse_json_reply(raw)
        needs = bool(parsed.get("needs_user_clarification", False))
        missing = [str(x) for x in (parsed.get("missing_decisions") or []) if str(x).strip()]
        questions = [str(x) for x in (parsed.get("questions") or []) if str(x).strip()]
        if needs and not questions:
            questions = missing or ["Please clarify the missing business rules or thresholds."]
        return {
            "needs_user_clarification": needs,
            "missing_decisions": missing,
            "questions": questions,
            "change_summary": str(parsed.get("change_summary") or ""),
        }

    def _build_evolution_prompt(
        self,
        *,
        version: int,
        goal_text: str,
        active_spec: dict,
        demo_inputs: dict[str, str],
        demo_expected_writes: dict[str, str],
        policy_files: tuple[str, ...],
    ) -> str:
        base_prompt = build_compiler_prompt(
            family=self.family,
            task_description=goal_text,
            demo_inputs=demo_inputs,
            demo_expected_writes=demo_expected_writes,
            policy_files=policy_files,
        )
        return (
            f"You are evolving workflow '{self.family}' from v{active_spec['version']} to v{version} "
            "based on a new user requirement while preserving ALL non-conflicting prior behavior (zero regression).\n"
            f"Previous frozen v{active_spec['version']} spec:\n"
            f"{json.dumps(active_spec, ensure_ascii=False)}\n\n"
            "Update `pipeline_code`, `extract_contract`, and `audit_policy` cleanly so BOTH legacy regression cases "
            "and new requirement cases pass with 0 manual code.\n\n"
            + base_prompt
        )

    def _pinned_from_inputs(self, inputs: dict[str, str], policy_files: tuple[str, ...]) -> dict[str, str]:
        return {
            name: hashlib.sha256(inputs[name].encode("utf-8")).hexdigest()
            for name in policy_files
            if name in inputs
        }

    def _compile_and_admit(
        self,
        *,
        target_version: int,
        goal_text: str,
        demo_inputs: dict[str, str],
        demo_expected_writes: dict[str, str],
        replay_cases: list[dict],
        policy_files: tuple[str, ...],
    ) -> dict:
        if not replay_cases:
            raise CompiledWorkflowError("replay_cases must be non-empty for workflow admission")

        pinned = self._pinned_from_inputs(demo_inputs, policy_files)
        active_snapshot = copy.deepcopy(self.active_spec) if self.active_spec is not None else None
        last_admission: dict | None = None
        last_error: str | None = None
        repair_feedback = ""

        for round_idx in range(1, self.max_compile_rounds + 1):
            candidate_spec: dict | None = None
            try:
                if active_snapshot is None and round_idx == 1 and not repair_feedback:
                    candidate_spec = teacher_compile_workflow(
                        self.teacher_fn,
                        family=self.family,
                        task_description=goal_text,
                        demo_inputs=demo_inputs,
                        demo_expected_writes=demo_expected_writes,
                        policy_files=policy_files,
                        version=target_version,
                        max_attempts=2,
                    )
                else:
                    if active_snapshot is not None:
                        prompt = self._build_evolution_prompt(
                            version=target_version,
                            goal_text=goal_text,
                            active_spec=active_snapshot,
                            demo_inputs=demo_inputs,
                            demo_expected_writes=demo_expected_writes,
                            policy_files=policy_files,
                        )
                    else:
                        prompt = build_compiler_prompt(
                            family=self.family,
                            task_description=goal_text,
                            demo_inputs=demo_inputs,
                            demo_expected_writes=demo_expected_writes,
                            policy_files=policy_files,
                        )
                    if repair_feedback:
                        prompt += f"\n\n{repair_feedback}"
                    raw = self.teacher_fn(prompt)
                    parsed = _parse_json_reply(raw)
                    if "pipeline_code" not in parsed and isinstance(parsed.get("executable"), dict):
                        parsed = parsed["executable"]
                    parsed["kind"] = COMPILED_KIND
                    parsed["version"] = target_version
                    parsed["family"] = self.family
                    parsed["pinned_digests"] = pinned
                    candidate_spec = compile_compiled_workflow(parsed)
            except (CompiledWorkflowError, ValueError, TypeError, json.JSONDecodeError) as exc:
                last_error = str(exc)[:300]
                repair_feedback = (
                    f"Round {round_idx} candidate failed static validation: {last_error}. "
                    "Fix the schema/pipeline and return ONLY valid JSON."
                )
                self.escalation_log.append({
                    "stage": "compile_repair",
                    "target_version": target_version,
                    "round": round_idx,
                    "tier": TIER_STUDENT_TO_TEACHER,
                    "reason": f"static_validation_error:{last_error}",
                })
                continue

            admission = admit_compiled_workflow(
                candidate_spec,
                replay_cases,
                student_fn=self.student_fn,
                teacher_audit_fn=self.teacher_fn,
                timeout_seconds=self.timeout_seconds,
            )
            last_admission = admission
            if admission["admitted"]:
                if round_idx > 1:
                    self.escalation_log.append({
                        "stage": "admission_repair_succeeded",
                        "target_version": target_version,
                        "round": round_idx,
                        "tier": TIER_STUDENT_TO_TEACHER,
                        "spec_sha256": candidate_spec["spec_sha256"],
                    })
                return {
                    "admitted": True,
                    "spec": candidate_spec,
                    "admission": admission,
                    "compile_rounds": round_idx,
                }

            failures = [
                {
                    "case_id": row["case_id"],
                    "kind": row["kind"],
                    "expected_status": row["expected_status"],
                    "actual_status": row["actual_status"],
                    "diffs": row["diffs"],
                    **({"detail": row["detail"]} if row.get("detail") else {}),
                    "inputs": next((c["inputs"] for c in replay_cases if c.get("id") == row["case_id"]), {}),
                    "expected_writes": next((c.get("expected_writes") for c in replay_cases if c.get("id") == row["case_id"]), {}),
                }
                for row in admission["per_case"]
                if not row["passed"]
            ]
            last_error = f"admission failed {admission['passed']}/{admission['total']}"
            repair_feedback = (
                f"Round {round_idx} failed REAL Student replay admission ({admission['passed']}/{admission['total']}).\n"
                f"Failed replay cases & diffs:\n{json.dumps(failures, ensure_ascii=False)[:4000]}\n"
                f"Previous failing candidate:\n{json.dumps(candidate_spec, ensure_ascii=False)[:6000]}\n\n"
                "Repair `pipeline_code`, `extract_contract`, and/or `audit_policy` so ALL regression AND new replay cases pass."
            )
            self.escalation_log.append({
                "stage": "admission_repair",
                "target_version": target_version,
                "round": round_idx,
                "tier": TIER_STUDENT_TO_TEACHER,
                "passed": admission["passed"],
                "total": admission["total"],
                "failed_cases": [f["case_id"] for f in failures],
            })

        return {
            "admitted": False,
            "admission": last_admission,
            "error": last_error or "admission_exhausted",
            "compile_rounds": self.max_compile_rounds,
        }

    def handle_user_goal(
        self,
        goal_text: str,
        *,
        demo_inputs: dict[str, str],
        demo_expected_writes: dict[str, str],
        replay_cases: list[dict],
        policy_files: tuple[str, ...] = (),
        skip_clarification_check: bool = False,
    ) -> dict[str, Any]:
        """Handle an initial or mid-flight goal change from the User (User <-> Teacher only)."""
        is_evolution = self.active_spec is not None
        self.user_dialog.append({"role": "user", "content": goal_text})

        if not skip_clarification_check:
            assessment = self._assess_goal(
                goal_text,
                is_evolution=is_evolution,
                active_spec=self.active_spec,
                demo_inputs=demo_inputs,
                demo_expected_writes=demo_expected_writes,
            )
            if assessment["needs_user_clarification"]:
                self.pending_goal = {
                    "goal_text": goal_text,
                    "demo_inputs": copy.deepcopy(demo_inputs),
                    "demo_expected_writes": copy.deepcopy(demo_expected_writes),
                    "replay_cases": copy.deepcopy(replay_cases),
                    "policy_files": tuple(policy_files),
                }
                self.escalation_log.append({
                    "stage": "goal_clarification",
                    "tier": TIER_TEACHER_TO_USER,
                    "active_version": self.active_version,
                    "missing_decisions": assessment["missing_decisions"],
                    "questions": assessment["questions"],
                })
                self.user_dialog.append({
                    "role": "teacher",
                    "tier": TIER_TEACHER_TO_USER,
                    "questions": assessment["questions"],
                })
                return {
                    "status": "needs_user_clarification",
                    "tier": TIER_TEACHER_TO_USER,
                    "active_version": self.active_version,
                    "missing_decisions": assessment["missing_decisions"],
                    "questions": assessment["questions"],
                }

        target_version = self.active_version + 1
        outcome = self._compile_and_admit(
            target_version=target_version,
            goal_text=goal_text,
            demo_inputs=demo_inputs,
            demo_expected_writes=demo_expected_writes,
            replay_cases=replay_cases,
            policy_files=tuple(policy_files),
        )
        if not outcome["admitted"]:
            self.escalation_log.append({
                "stage": "goal_compile_failed",
                "tier": TIER_TEACHER_TO_USER,
                "target_version": target_version,
                "active_version": self.active_version,
                "reason": outcome["error"],
            })
            self.user_dialog.append({
                "role": "teacher",
                "tier": TIER_TEACHER_TO_USER,
                "error": outcome["error"],
            })
            return {
                "status": "needs_user_escalation",
                "tier": TIER_TEACHER_TO_USER,
                "active_version": self.active_version,
                "error": outcome["error"],
                "last_admission": outcome["admission"],
                "compile_rounds": outcome["compile_rounds"],
            }

        spec = outcome["spec"]
        self.active_spec = spec
        self.active_version = target_version
        self.pending_goal = None
        version_record = {
            "version": target_version,
            "spec_sha256": spec["spec_sha256"],
            "goal_text": goal_text,
            "is_evolution": is_evolution,
            "compile_rounds": outcome["compile_rounds"],
            "admission_passed": outcome["admission"]["passed"],
            "admission_total": outcome["admission"]["total"],
        }
        self.version_history.append(version_record)
        tier = TIER_STUDENT_TO_TEACHER if outcome["compile_rounds"] > 1 else "teacher_compiled"
        self.user_dialog.append({
            "role": "teacher",
            "tier": tier,
            "activated_version": target_version,
            "spec_sha256": spec["spec_sha256"],
        })
        return {
            "status": "workflow_activated",
            "version": target_version,
            "spec_sha256": spec["spec_sha256"],
            "admission": outcome["admission"],
            "compile_rounds": outcome["compile_rounds"],
            "tier": tier,
        }

    def handle_user_clarification(
        self,
        clarification_text: str,
        *,
        demo_inputs: dict[str, str] | None = None,
        demo_expected_writes: dict[str, str] | None = None,
        replay_cases: list[dict] | None = None,
        policy_files: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Resume a clarified pending goal, re-assess/compile, and deploy when admitted."""
        if self.pending_goal is None:
            raise ValueError("no pending goal awaiting user clarification")
        pending = self.pending_goal
        merged_goal = f"{pending['goal_text']}\nUser clarification: {clarification_text}"
        return self.handle_user_goal(
            merged_goal,
            demo_inputs=demo_inputs if demo_inputs is not None else pending["demo_inputs"],
            demo_expected_writes=demo_expected_writes if demo_expected_writes is not None else pending["demo_expected_writes"],
            replay_cases=replay_cases if replay_cases is not None else pending["replay_cases"],
            policy_files=policy_files if policy_files is not None else pending["policy_files"],
            skip_clarification_check=True,
        )

    def run_incremental_batch(
        self,
        batch_id: str,
        inputs: dict[str, str],
        *,
        inject_silent_error: Callable[[list[dict], dict[str, str]], list[dict]] | None = None,
        rng_seed: int = 0,
    ) -> dict[str, Any]:
        """Execute one incremental batch on the currently active frozen compiled workflow."""
        if self.active_spec is None:
            raise RuntimeError("no active compiled workflow; call handle_user_goal first")

        result, trace = execute_compiled_workflow(
            self.active_spec,
            inputs,
            student_fn=self.student_fn,
            teacher_fn=self.teacher_fn,
            rng_seed=rng_seed,
            timeout_seconds=self.timeout_seconds,
            inject_silent_error=inject_silent_error,
        )
        audit_summary = result.get("audit_summary") or {
            "triggers": 0, "audits_run": 0, "overrides": 0, "silent_disagreement_rate": 0.0,
        }
        l1_escalated = any(t.get("stage") == "L1_extract" and t.get("actor") == "L1_teacher_escalation" for t in trace)
        if result.get("status") != "completed":
            tier = TIER_TEACHER_TO_USER
        elif audit_summary.get("audits_run", 0) > 0 or l1_escalated:
            tier = TIER_STUDENT_TO_TEACHER
        else:
            tier = TIER_STUDENT

        if tier != TIER_STUDENT:
            self.escalation_log.append({
                "stage": "batch_execution",
                "batch_id": batch_id,
                "workflow_version": self.active_version,
                "tier": tier,
                "status": result.get("status"),
                "reason": result.get("reason", ""),
                "l1_escalated": l1_escalated,
                "audits_run": audit_summary.get("audits_run", 0),
                "overrides": audit_summary.get("overrides", 0),
            })

        record = {
            "batch_id": batch_id,
            "workflow_version": self.active_version,
            "spec_sha256": self.active_spec["spec_sha256"],
            "tier": tier,
            "status": result.get("status"),
            "writes": result.get("writes") or {},
            "audit_summary": audit_summary,
            "l1_escalated": l1_escalated,
            "trace": trace,
            **({"reason": result["reason"]} if result.get("reason") else {}),
            **({"changed_files": result["changed_files"]} if result.get("changed_files") else {}),
        }
        self.batch_history.append(record)
        return record

    def summary(self) -> dict[str, Any]:
        tier_counts = {
            TIER_STUDENT: sum(1 for b in self.batch_history if b["tier"] == TIER_STUDENT),
            TIER_STUDENT_TO_TEACHER: sum(1 for b in self.batch_history if b["tier"] == TIER_STUDENT_TO_TEACHER),
            TIER_TEACHER_TO_USER: sum(1 for b in self.batch_history if b["tier"] == TIER_TEACHER_TO_USER),
        }
        user_interrupts = sum(1 for e in self.escalation_log if e.get("tier") == TIER_TEACHER_TO_USER)
        internal_repairs = sum(1 for e in self.escalation_log if e.get("tier") == TIER_STUDENT_TO_TEACHER)
        return {
            "family": self.family,
            "active_version": self.active_version,
            "versions_activated": [v["version"] for v in self.version_history],
            "total_batches": len(self.batch_history),
            "tier_counts": tier_counts,
            "internal_teacher_interventions": internal_repairs,
            "user_interrupts": user_interrupts,
            "student_direct_user_contacts": 0,
            "silent_errors_overridden": sum(
                (b.get("audit_summary") or {}).get("overrides", 0) for b in self.batch_history
            ),
        }
