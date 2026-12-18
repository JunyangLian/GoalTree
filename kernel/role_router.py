"""M4.2 Role-aware capability store & evidence-driven dynamic role assignment.

Zero hardcoded model-name preferences, zero silent bypass of privacy/hard constraints,
full separation between M4.1 tool routing and M4.2 role selection.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from .model_registry import (
    VALID_API_FORMATS,
    VALID_PRIVACY_SCOPES,
    VALID_PROVIDER_TYPES,
    compute_model_config_fingerprint,
    endpoint_origin,
    is_entry_configured,
    is_loopback_url,
)
from .persistence import write_json_atomic

ROLES = ("main", "teacher", "student", "reviewer")


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _protocol_hash(entry: dict[str, Any], endpoint: dict[str, Any]) -> str:
    payload = {
        "api_format": endpoint.get("api_format"),
        "provider_type": endpoint.get("provider_type"),
        "thinking_policy": entry.get("thinking_policy"),
        "tool_preference": entry.get("tool_preference"),
        "context_window": entry.get("context_window"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:12]


class RoleCapabilityStore:
    """Empirical per-(endpoint, model, digest, protocol, task_signature, role) performance store."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.records: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.audit_log: list[dict[str, Any]] = []
        if self.path is not None and self.path.is_file():
            self.load()

    @staticmethod
    def make_key(
        *,
        base_url: str,
        model_id: str,
        version_or_digest: str | None,
        protocol_hash: str,
        task_signature: str,
        role: str,
        workspace_id: str = "default",
        strategy: str = "default",
        asset_version: str = "none",
        profile_scope: str = "production",
    ) -> str:
        orig = endpoint_origin(base_url) or str(base_url or "")
        ver = str(version_or_digest or "unversioned")
        base_k = "|".join((orig, str(model_id), ver, str(protocol_hash or "default"), str(task_signature), str(role)))
        if (workspace_id, strategy, asset_version, profile_scope) == ("default", "default", "none", "production"):
            return base_k
        return "|".join((base_k, str(workspace_id), str(strategy), str(asset_version), str(profile_scope)))

    def load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("records"), dict):
                self.records = copy.deepcopy(doc["records"])
            if isinstance(doc, dict) and isinstance(doc.get("receipts"), dict):
                self.receipts = copy.deepcopy(doc["receipts"])
            if isinstance(doc, dict) and isinstance(doc.get("audit_log"), list):
                self.audit_log = copy.deepcopy(doc["audit_log"])[-500:]
        except (OSError, ValueError):
            self.records = {}
            self.receipts = {}
            self.audit_log = []

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, {
            "schema_version": "goaltree.role_capabilities.v2",
            "records": self.records,
            "receipts": self.receipts,
            "audit_log": self.audit_log[-500:],
        })

    def get_record(
        self,
        *,
        entry: dict[str, Any],
        endpoint: dict[str, Any],
        task_signature: str,
        role: str,
        include_stale: bool = False,
        workspace_id: str = "default",
        strategy: str = "default",
        asset_version: str = "none",
        profile_scope: str = "production",
    ) -> dict[str, Any] | None:
        key = self.make_key(
            base_url=endpoint.get("base_url") or "",
            model_id=entry.get("model_id") or "",
            version_or_digest=entry.get("deployment_digest"),
            protocol_hash=_protocol_hash(entry, endpoint),
            task_signature=task_signature,
            role=role,
            workspace_id=workspace_id,
            strategy=strategy,
            asset_version=asset_version,
            profile_scope=profile_scope,
        )
        rec = self.records.get(key)
        if rec is None and (workspace_id, strategy, asset_version, profile_scope) != ("default", "default", "none", "production"):
            # Fall back to scope-matched base key only inside the SAME profile_scope when no asset-specific history exists
            if profile_scope == "production":
                rec = self.records.get(self.make_key(
                    base_url=endpoint.get("base_url") or "",
                    model_id=entry.get("model_id") or "",
                    version_or_digest=entry.get("deployment_digest"),
                    protocol_hash=_protocol_hash(entry, endpoint),
                    task_signature=task_signature,
                    role=role,
                ))
        if rec is None:
            # Also try exact unversioned match only if current entry has no verifiable digest
            if entry.get("deployment_digest"):
                return None
            key_unv = self.make_key(
                base_url=endpoint.get("base_url") or "",
                model_id=entry.get("model_id") or "",
                version_or_digest="unversioned",
                protocol_hash=_protocol_hash(entry, endpoint),
                task_signature=task_signature,
                role=role,
                workspace_id=workspace_id,
                strategy=strategy,
                asset_version=asset_version,
                profile_scope=profile_scope,
            )
            rec = self.records.get(key_unv)
        if rec is None:
            return None
        if rec.get("profile_scope", "production") != profile_scope:
            return None
        if not include_stale and rec.get("status") == "stale":
            return None
        return rec

    def _ensure_rec(
        self,
        *,
        orig: str,
        model_id: str,
        ver: str,
        ph: str,
        task_signature: str,
        role: str,
        workspace_id: str = "default",
        strategy: str = "default",
        asset_version: str = "none",
        profile_scope: str = "production",
    ) -> tuple[str, dict[str, Any]]:
        key = self.make_key(
            base_url=orig,
            model_id=model_id,
            version_or_digest=ver,
            protocol_hash=ph,
            task_signature=task_signature,
            role=role,
            workspace_id=workspace_id,
            strategy=strategy,
            asset_version=asset_version,
            profile_scope=profile_scope,
        )
        rec = self.records.setdefault(key, {
            "endpoint_origin": orig,
            "model_id": model_id,
            "version_or_digest": ver,
            "protocol_hash": ph,
            "task_signature": task_signature,
            "role": role,
            "workspace_id": workspace_id,
            "strategy": strategy,
            "asset_version": asset_version,
            "profile_scope": profile_scope,
            "status": "active",
            "sample_count": 0,
            "observed_successes": 0,
            "observed_failures": 0,
            "draft_sample_count": 0,
            "draft_successes": 0,
            "draft_failures": 0,
            "teacher_escalated_runs": 0,
            "infrastructure_failures": 0,
            "unknown_outcomes": 0,
            "requirement_changed_outcomes": 0,
            "cancelled_outcomes": 0,
            "false_approvals": 0,
            "unexpected_writes": 0,
            "false_accepts": 0,
            "false_rejects": 0,
            "teaching_attempts": 0,
            "teaching_gains_by_student": {},
            "total_tokens": 0,
            "token_samples": 0,
            "mean_tokens": None,
            "duration_ms_total": 0,
            "mean_duration_ms": None,
            "pass_rate": None,
            "last_updated": _utc_now_iso(),
        })
        return key, rec

    def record_verified_feedback(
        self,
        *,
        receipt_id: str,
        entry: dict[str, Any],
        endpoint: dict[str, Any],
        task_signature: str,
        role: str,
        verdict: str,
        stage_kind: str = "final",
        escalated_by_teacher: bool = False,
        workspace_id: str = "default",
        strategy: str = "default",
        asset_version: str = "none",
        profile_scope: str = "production",
        false_approval: bool = False,
        unexpected_write: bool = False,
        tokens: int | None = None,
        duration_ms: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Idempotently record credible feedback or independent verification outcome.

        Allowed verdicts:
          - accepted / needs_correction -> updates pass rate (except draft-only & Teacher takeovers)
          - unknown / requirement_changed / infra_error / cancelled -> recorded separately, never counted as pass/fail
        Same receipt_id + same verdict is deduplicated; a changed verdict corrects counts without double-counting.
        """
        valid_verdicts = {"accepted", "needs_correction", "unknown", "requirement_changed", "infra_error", "cancelled"}
        if verdict not in valid_verdicts:
            raise ValueError(f"unsupported feedback verdict: {verdict!r}")
        if not receipt_id or not isinstance(receipt_id, str):
            raise ValueError("receipt_id must be a non-empty string")

        orig = endpoint_origin(endpoint.get("base_url") or "") or str(endpoint.get("base_url") or "")
        ver = str(entry.get("deployment_digest") or "unversioned")
        ph = _protocol_hash(entry, endpoint)
        key, rec = self._ensure_rec(
            orig=orig,
            model_id=entry.get("model_id") or "",
            ver=ver,
            ph=ph,
            task_signature=task_signature,
            role=role,
            workspace_id=workspace_id,
            strategy=strategy,
            asset_version=asset_version,
            profile_scope=profile_scope,
        )

        prev = self.receipts.get(receipt_id)
        if prev is not None and prev.get("verdict") == verdict and prev.get("record_key") == key:
            return {"deduplicated": True, "corrected": False, "record": rec}

        def _apply(delta: int, v_str: str, stg: str, esc: bool, fa: bool, uw: bool, tok: Any, dur: Any) -> None:
            if v_str == "infra_error":
                rec["infrastructure_failures"] = max(0, int(rec.get("infrastructure_failures") or 0) + delta)
                return
            if v_str == "unknown":
                rec["unknown_outcomes"] = max(0, int(rec.get("unknown_outcomes") or 0) + delta)
                return
            if v_str == "requirement_changed":
                rec["requirement_changed_outcomes"] = max(0, int(rec.get("requirement_changed_outcomes") or 0) + delta)
                return
            if v_str == "cancelled":
                rec["cancelled_outcomes"] = max(0, int(rec.get("cancelled_outcomes") or 0) + delta)
                return

            passed = (v_str == "accepted")
            if stg == "draft":
                rec["draft_sample_count"] = max(0, int(rec.get("draft_sample_count") or 0) + delta)
                if passed:
                    rec["draft_successes"] = max(0, int(rec.get("draft_successes") or 0) + delta)
                else:
                    rec["draft_failures"] = max(0, int(rec.get("draft_failures") or 0) + delta)
                return

            if role == "student" and esc:
                # Teacher takeover success MUST NEVER count toward Student's independent pass rate!
                rec["teacher_escalated_runs"] = max(0, int(rec.get("teacher_escalated_runs") or 0) + delta)
                if fa:
                    rec["false_approvals"] = max(0, int(rec.get("false_approvals") or 0) + delta)
                if uw:
                    rec["unexpected_writes"] = max(0, int(rec.get("unexpected_writes") or 0) + delta)
                return

            rec["sample_count"] = max(0, int(rec.get("sample_count") or 0) + delta)
            if passed:
                rec["observed_successes"] = max(0, int(rec.get("observed_successes") or 0) + delta)
            else:
                rec["observed_failures"] = max(0, int(rec.get("observed_failures") or 0) + delta)
            if fa:
                rec["false_approvals"] = max(0, int(rec.get("false_approvals") or 0) + delta)
            if uw:
                rec["unexpected_writes"] = max(0, int(rec.get("unexpected_writes") or 0) + delta)
            if isinstance(tok, int) and tok >= 0:
                rec["total_tokens"] = max(0, int(rec.get("total_tokens") or 0) + delta * tok)
                rec["token_samples"] = max(0, int(rec.get("token_samples") or 0) + delta)
                rec["mean_tokens"] = round(rec["total_tokens"] / rec["token_samples"], 1) if rec["token_samples"] > 0 else None
            if isinstance(dur, (int, float)) and dur >= 0:
                rec["duration_ms_total"] = max(0.0, float(rec.get("duration_ms_total") or 0) + delta * float(dur))
                rec["mean_duration_ms"] = round(rec["duration_ms_total"] / rec["sample_count"], 1) if rec["sample_count"] > 0 else None

        corrected = False
        if prev is not None:
            corrected = True
            prev_key = prev.get("record_key")
            target_rec = self.records.get(prev_key) if prev_key in self.records else rec
            old_rec = rec
            if target_rec is not rec:
                rec = target_rec
            _apply(
                -1,
                str(prev["verdict"]),
                str(prev.get("stage_kind") or "final"),
                bool(prev.get("escalated_by_teacher")),
                bool(prev.get("false_approval")),
                bool(prev.get("unexpected_write")),
                prev.get("tokens"),
                prev.get("duration_ms"),
            )
            if old_rec is not target_rec:
                old_rec["pass_rate"] = round(old_rec["observed_successes"] / old_rec["sample_count"], 4) if old_rec["sample_count"] > 0 else None
            rec = old_rec

        _apply(
            +1,
            verdict,
            stage_kind,
            escalated_by_teacher,
            false_approval,
            unexpected_write,
            tokens,
            duration_ms,
        )
        rec["pass_rate"] = round(rec["observed_successes"] / rec["sample_count"], 4) if rec["sample_count"] > 0 else None
        rec["last_updated"] = _utc_now_iso()

        receipt_entry = {
            "receipt_id": receipt_id,
            "record_key": key,
            "verdict": verdict,
            "stage_kind": stage_kind,
            "escalated_by_teacher": bool(escalated_by_teacher),
            "false_approval": bool(false_approval),
            "unexpected_write": bool(unexpected_write),
            "tokens": tokens,
            "duration_ms": duration_ms,
            "note": str(note or "")[:240],
            "updated_at": _utc_now_iso(),
        }
        self.receipts[receipt_id] = receipt_entry
        if corrected:
            self.audit_log.append({
                "event": "feedback_corrected",
                "receipt_id": receipt_id,
                "from_verdict": prev.get("verdict"),
                "to_verdict": verdict,
                "role": role,
                "task_signature": task_signature,
                "at": _utc_now_iso(),
            })
        else:
            self.audit_log.append({
                "event": "feedback_recorded",
                "receipt_id": receipt_id,
                "verdict": verdict,
                "role": role,
                "task_signature": task_signature,
                "at": _utc_now_iso(),
            })
        self.save()
        return {"deduplicated": False, "corrected": corrected, "record": rec, "receipt": receipt_entry}

    def record_outcome(
        self,
        *,
        entry: dict[str, Any],
        endpoint: dict[str, Any],
        task_signature: str,
        role: str,
        passed: bool,
        false_approval: bool = False,
        unexpected_write: bool = False,
        false_accept: bool = False,
        false_reject: bool = False,
        teaching_gain: float | None = None,
        student_key: str | None = None,
        tokens: int | None = None,
        duration_ms: int | None = None,
        infra_error: bool = False,
    ) -> dict[str, Any]:
        orig = endpoint_origin(endpoint.get("base_url") or "") or str(endpoint.get("base_url") or "")
        ver = str(entry.get("deployment_digest") or "unversioned")
        ph = _protocol_hash(entry, endpoint)
        key = self.make_key(
            base_url=orig,
            model_id=entry.get("model_id") or "",
            version_or_digest=ver,
            protocol_hash=ph,
            task_signature=task_signature,
            role=role,
        )
        rec = self.records.setdefault(key, {
            "endpoint_origin": orig,
            "model_id": entry.get("model_id") or "",
            "version_or_digest": ver,
            "protocol_hash": ph,
            "task_signature": task_signature,
            "role": role,
            "status": "active",
            "sample_count": 0,
            "observed_successes": 0,
            "observed_failures": 0,
            "infrastructure_failures": 0,
            "false_approvals": 0,
            "unexpected_writes": 0,
            "false_accepts": 0,
            "false_rejects": 0,
            "teaching_attempts": 0,
            "teaching_gains_by_student": {},
            "total_tokens": 0,
            "token_samples": 0,
            "mean_tokens": None,
            "duration_ms_total": 0,
            "mean_duration_ms": None,
            "pass_rate": None,
            "last_updated": _utc_now_iso(),
        })
        if infra_error:
            rec["infrastructure_failures"] += 1
            rec["last_updated"] = _utc_now_iso()
            self.save()
            return rec

        rec["status"] = "active"
        rec["sample_count"] += 1
        if passed:
            rec["observed_successes"] += 1
        else:
            rec["observed_failures"] += 1
        if false_approval:
            rec["false_approvals"] += 1
        if unexpected_write:
            rec["unexpected_writes"] += 1
        if false_accept:
            rec["false_accepts"] += 1
        if false_reject:
            rec["false_rejects"] += 1
        if teaching_gain is not None:
            rec["teaching_attempts"] += 1
            if student_key:
                prev = list(rec["teaching_gains_by_student"].get(student_key) or [])
                prev.append(float(teaching_gain))
                rec["teaching_gains_by_student"][student_key] = prev[-10:]
        if isinstance(tokens, int) and tokens >= 0:
            rec["total_tokens"] += tokens
            rec["token_samples"] += 1
            rec["mean_tokens"] = round(rec["total_tokens"] / rec["token_samples"], 1)
        if isinstance(duration_ms, (int, float)) and duration_ms >= 0:
            rec["duration_ms_total"] += float(duration_ms)
            rec["mean_duration_ms"] = round(rec["duration_ms_total"] / rec["sample_count"], 1)
        rec["pass_rate"] = round(rec["observed_successes"] / rec["sample_count"], 4)
        rec["last_updated"] = _utc_now_iso()
        self.save()
        return rec

    def invalidate_for_deployment_change(
        self,
        *,
        old_entry: dict[str, Any],
        old_endpoint: dict[str, Any],
        new_fingerprint: str | None = None,
        reason: str = "deployment_changed",
    ) -> list[str]:
        """Mark all capability records bound to the old deployment (origin/model/protocol) stale."""
        orig = endpoint_origin(old_endpoint.get("base_url") or "") or str(old_endpoint.get("base_url") or "")
        mid = str(old_entry.get("model_id") or "")
        ph = _protocol_hash(old_entry, old_endpoint)
        affected: list[str] = []
        for k, rec in self.records.items():
            if (
                rec.get("endpoint_origin") == orig
                and rec.get("model_id") == mid
                and rec.get("protocol_hash") == ph
                and rec.get("status") != "stale"
            ):
                rec["status"] = "stale"
                rec["invalidated_at"] = _utc_now_iso()
                rec["invalidation_reason"] = reason
                rec["superseded_by_fingerprint"] = new_fingerprint
                affected.append(k)
        if affected:
            self.save()
        return affected

    def restore_for_deployment_change(self, *, entry: dict[str, Any], endpoint: dict[str, Any]) -> list[str]:
        """Reactivate records previously marked stale only by a reversible pool_upsert deployment change."""
        orig = endpoint_origin(endpoint.get("base_url") or "") or str(endpoint.get("base_url") or "")
        mid = str(entry.get("model_id") or "")
        ver = str(entry.get("deployment_digest") or "unversioned")
        ph = _protocol_hash(entry, endpoint)
        restored: list[str] = []
        for k, rec in self.records.items():
            if (
                rec.get("status") == "stale"
                and rec.get("invalidation_reason") == "pool_upsert_deployment_changed"
                and rec.get("endpoint_origin") == orig
                and rec.get("model_id") == mid
                and rec.get("version_or_digest") == ver
                and rec.get("protocol_hash") == ph
            ):
                rec["status"] = "active"
                rec["restored_at"] = _utc_now_iso()
                rec["invalidation_reason"] = "restored_after_deployment_match"
                restored.append(k)
        if restored:
            self.save()
        return restored

    def invalidate_for_digest_change(
        self,
        *,
        base_url: str,
        model_id: str,
        old_digest: str,
        new_digest: str | None = None,
    ) -> list[str]:
        """Mark only profiles bound to (origin, model_id, old_digest) as stale; preserve history."""
        orig = endpoint_origin(base_url) or str(base_url or "")
        affected: list[str] = []
        for k, rec in self.records.items():
            if (
                rec.get("endpoint_origin") == orig
                and rec.get("model_id") == model_id
                and rec.get("version_or_digest") == str(old_digest)
                and rec.get("status") != "stale"
            ):
                rec["status"] = "stale"
                rec["invalidated_at"] = _utc_now_iso()
                rec["superseded_by_digest"] = new_digest
                affected.append(k)
        if affected:
            self.save()
        return affected

    def export_summary(self) -> dict[str, Any]:
        """Return safe summary of capability records, receipts count, and recent audit log."""
        return {
            "records": copy.deepcopy(self.records),
            "receipt_count": len(self.receipts),
            "recent_audit": list(self.audit_log[-30:]),
        }


def _actual_model_identity(entry: dict[str, Any], endpoint: dict[str, Any]) -> tuple[str, str, str]:
    return (
        endpoint_origin(endpoint.get("base_url") or ""),
        str(entry.get("model_id") or "").strip().casefold(),
        str(entry.get("deployment_digest") or "").strip(),
    )


def _is_same_deployment_or_alias(
    entry_a: dict[str, Any],
    ep_a: dict[str, Any],
    entry_b: dict[str, Any],
    ep_b: dict[str, Any],
) -> bool:
    """Detect direct match OR same endpoint+alias/digest/response_model (prevents self-review!)."""
    if entry_a.get("registry_id") and entry_a.get("registry_id") == entry_b.get("registry_id"):
        return True
    orig_a = endpoint_origin(ep_a.get("base_url") or "")
    orig_b = endpoint_origin(ep_b.get("base_url") or "")
    if orig_a != orig_b:
        return False
    id_a = _actual_model_identity(entry_a, ep_a)
    id_b = _actual_model_identity(entry_b, ep_b)
    if id_a == id_b:
        return True
    if id_a[1] and id_a[1] == id_b[1]:
        return True
    if id_a[2] and id_b[2] and id_a[2] == id_b[2]:
        return True
    resp_a = str(((entry_a.get("probe_state") or {}).get("last_probe") or {}).get("response_model") or "").strip().casefold()
    resp_b = str(((entry_b.get("probe_state") or {}).get("last_probe") or {}).get("response_model") or "").strip().casefold()
    if resp_a and (resp_a == resp_b or resp_a == id_b[1]):
        return True
    if resp_b and resp_b == id_a[1]:
        return True
    return False


def _estimate_unit_cost(entry: dict[str, Any], rec: dict[str, Any] | None) -> tuple[bool, float | None, str | None]:
    """Compute comparable unit cost ONLY when pricing is explicitly configured (unknown != 0!)."""
    pr = entry.get("pricing") or {}
    in_p = pr.get("input_per_million")
    out_p = pr.get("output_per_million")
    cur = pr.get("currency")
    unit = pr.get("unit")
    if in_p is None or out_p is None or not cur:
        return False, None, None
    mean_tok = (rec or {}).get("mean_tokens")
    est_in = (float(mean_tok) * 0.8) if isinstance(mean_tok, (int, float)) else 2000.0
    est_out = (float(mean_tok) * 0.2) if isinstance(mean_tok, (int, float)) else 400.0
    cost = (est_in * float(in_p) + est_out * float(out_p)) / 1_000_000.0
    return True, round(cost, 8), f"{cur}:{unit or 'per_1m_tokens'}"


def _check_candidate_eligibility(
    *,
    entry: dict[str, Any],
    endpoint: dict[str, Any] | None,
    role: str,
    require_native_tools: bool,
    require_json: bool,
    require_probe_verified: bool,
    privacy_level: str,
    authorized_origins: set[str] | None,
    allow_public_test_endpoints: bool,
    max_cost_per_call: float | None,
    rec: dict[str, Any] | None,
    required_context_tokens: int | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not entry.get("enabled", True):
        reasons.append("disabled")
    configured, missing = is_entry_configured(entry, endpoint)
    if not configured or endpoint is None:
        reasons.append(f"unconfigured:{','.join(missing)}")
        return False, reasons

    if role not in (entry.get("allowed_roles") or []):
        reasons.append(f"role_not_allowed:{role}")

    ptype = str(endpoint.get("provider_type") or "openai_compatible")
    if ptype not in VALID_PROVIDER_TYPES:
        reasons.append(f"unsupported_provider_type:{ptype}")
    fmt = str(endpoint.get("api_format") or "chat_completions")
    if fmt not in VALID_API_FORMATS:
        reasons.append(f"unsupported_api_format:{fmt}")
    if ptype == "ollama" and fmt != "generate":
        reasons.append(f"unsupported_protocol_combo:ollama+{fmt}")
    if ptype == "anthropic" and fmt not in {"messages", "chat_completions"}:
        reasons.append(f"unsupported_protocol_combo:anthropic+{fmt}")

    if endpoint.get("public_probe_only") and not allow_public_test_endpoints:
        reasons.append("public_probe_only_disallowed_for_task")

    pstate = entry.get("probe_state") or {}
    pstatus = str(pstate.get("status") or "unverified")
    if pstatus in {"blocked", "unsupported"}:
        reasons.append(f"probe_status_{pstatus}")
    if pstatus == "stale":
        reasons.append("probe_stale_needs_recalibration")
    if require_probe_verified and pstatus != "verified":
        reasons.append(f"probe_not_verified:{pstatus}")

    last_probe = pstate.get("last_probe") if isinstance(pstate.get("last_probe"), dict) else {}
    _req_m = str(last_probe.get("requested_model") or entry.get("model_id") or "").strip()
    _resp_m = str(last_probe.get("response_model") or "").strip()
    if last_probe.get("identity_status") == "mismatch" or (_req_m and _resp_m and _resp_m != _req_m):
        reasons.append("response_model_identity_mismatch")
    if required_context_tokens is not None:
        ctx = entry.get("context_window")
        if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
            reasons.append("context_window_unknown")
        elif ctx < int(required_context_tokens):
            reasons.append(f"context_window_insufficient:{ctx}<{int(required_context_tokens)}")
    if require_native_tools:
        if entry.get("tool_preference") == "none":
            reasons.append("tool_preference_none")
        nt_st = last_probe.get("native_tools")
        if nt_st != "verified":
            reasons.append(f"native_tools_{nt_st or 'unverified'}")
    if require_json:
        sj_st = last_probe.get("strict_json")
        if sj_st and sj_st not in {"verified", "unknown"}:
            reasons.append(f"strict_json_{sj_st}")

    # Privacy checks (cannot be bypassed by manual pin)
    orig = endpoint_origin(endpoint.get("base_url") or "")
    if authorized_origins is not None and orig not in authorized_origins:
        reasons.append(f"privacy_destination_unauthorized:{orig}")
    if privacy_level == "core" and not is_loopback_url(endpoint.get("base_url") or ""):
        reasons.append("core_privacy_requires_loopback")
    entry_scope = str(entry.get("privacy_scope") or "general")
    if entry_scope in VALID_PRIVACY_SCOPES and privacy_level in VALID_PRIVACY_SCOPES:
        if VALID_PRIVACY_SCOPES.index(privacy_level) > VALID_PRIVACY_SCOPES.index(entry_scope):
            reasons.append(f"privacy_scope_exceeded:{privacy_level}>{entry_scope}")

    if max_cost_per_call is not None:
        has_price, unit_cost, _ = _estimate_unit_cost(entry, rec)
        if has_price and unit_cost is not None and unit_cost > float(max_cost_per_call):
            reasons.append(f"budget_exceeded:{unit_cost}>{max_cost_per_call}")

    return len(reasons) == 0, reasons


def resolve_task_roles(
    *,
    registry: Any,
    capability_store: RoleCapabilityStore,
    task_signature: str,
    required_roles: tuple[str, ...] = ("teacher", "student"),
    require_native_tools: bool = False,
    require_json: bool = True,
    require_probe_verified: bool = False,
    require_independent_reviewer: bool | None = None,
    privacy_level: str = "general",
    authorized_origins: set[str] | None = None,
    strategy: str | None = None,
    manual_pins: dict[str, str | None] | None = None,
    workflow_exists: bool = False,
    admitted_student_fingerprint: str | None = None,
    admitted_asset_binding: dict[str, Any] | None = None,
    execution_stage: str = "execute",
    producer_role: str = "student",
    workspace_id: str = "default",
    asset_version: str = "none",
    profile_scope: str = "production",
    allow_public_test_endpoints: bool = False,
    max_cost_per_call: float | None = None,
    min_samples: int = 3,
    min_pass_rate: float = 0.75,
    required_context_tokens: int | None = None,
) -> dict[str, Any]:
    """Resolve dynamic model assignment across requested roles without name-hardcoding."""
    data = registry.data
    models = data.get("models") or {}
    endpoints = data.get("endpoints") or {}
    bindings = data.get("role_bindings") or {}
    routing_cfg = data.get("routing") or {}
    eff_strategy = str(strategy or routing_cfg.get("strategy") or "balanced")
    indep_rev = bool(routing_cfg.get("require_independent_reviewer", False) if require_independent_reviewer is None else require_independent_reviewer)

    pins: dict[str, str | None] = dict(bindings)
    if manual_pins:
        for k, v in manual_pins.items():
            pins[k] = v

    decisions: dict[str, dict[str, Any]] = {}
    blocked_roles: list[str] = []

    def _select_for_role(role: str, *, exclude_producers: list[tuple[dict[str, Any], dict[str, Any]]] | None = None) -> dict[str, Any]:
        # Effective explicit pin: teacher inherits main pin ONLY when unpinned (follow-main compat)
        explicit_pin = pins.get(role)
        if role == "teacher" and not explicit_pin and "teacher" not in (manual_pins or {}):
            default_fallback_id = pins.get("main")
        else:
            default_fallback_id = explicit_pin

        eligible: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []

        for rid, entry in models.items():
            ep = endpoints.get(entry.get("endpoint_id") or "")
            rec = (
                capability_store.get_record(
                    entry=entry,
                    endpoint=ep,
                    task_signature=task_signature,
                    role=role,
                    workspace_id=workspace_id,
                    strategy=eff_strategy,
                    asset_version=asset_version,
                    profile_scope=profile_scope,
                )
                if ep
                else None
            )
            ok, reasons = _check_candidate_eligibility(
                entry=entry,
                endpoint=ep,
                role=role,
                require_native_tools=(require_native_tools if role in {"student", "main"} else False),
                require_json=require_json,
                require_probe_verified=require_probe_verified,
                privacy_level=privacy_level,
                authorized_origins=authorized_origins,
                allow_public_test_endpoints=allow_public_test_endpoints,
                max_cost_per_call=max_cost_per_call,
                rec=rec,
                required_context_tokens=required_context_tokens,
            )
            if ok and ep is not None and exclude_producers:
                for p_entry, p_ep in exclude_producers:
                    if _is_same_deployment_or_alias(entry, ep, p_entry, p_ep):
                        ok = False
                        reasons.append("same_model_as_producer_self_review_forbidden")
                        break

            if not ok:
                excluded.append({"registry_id": rid, "model_id": entry.get("model_id"), "reasons": reasons})
                continue

            assert ep is not None
            sc = int((rec or {}).get("sample_count") or 0)
            pr = float((rec or {}).get("pass_rate") or 0.0) if sc > 0 else None
            fa = int((rec or {}).get("false_approvals") or 0)
            uw = int((rec or {}).get("unexpected_writes") or 0)
            fa_rev = int((rec or {}).get("false_accepts") or 0)
            fr_rev = int((rec or {}).get("false_rejects") or 0)
            qualified = (
                sc >= int(min_samples)
                and fa == 0
                and uw == 0
                and (pr is not None and pr >= float(min_pass_rate))
                and (role != "reviewer" or (fa_rev == 0 and fr_rev <= max(1, sc // 4)))
            )
            has_price, unit_cost, price_key = _estimate_unit_cost(entry, rec)
            cost_per_correct = (unit_cost / pr) if (has_price and unit_cost is not None and pr and pr > 0) else None

            eligible.append({
                "registry_id": rid,
                "model_id": entry.get("model_id"),
                "endpoint_id": ep.get("endpoint_id"),
                "endpoint_origin": endpoint_origin(ep.get("base_url") or ""),
                "deployment_digest": entry.get("deployment_digest"),
                "deployment_fingerprint": compute_model_config_fingerprint(entry, ep),
                "deployment_location": ep.get("deployment_location", "unknown"),
                "is_local": ep.get("deployment_location") == "local",
                "sample_count": sc,
                "pass_rate": pr,
                "false_approvals": fa,
                "unexpected_writes": uw,
                "false_accepts": fa_rev,
                "false_rejects": fr_rev,
                "mean_tokens": (rec or {}).get("mean_tokens"),
                "qualified": qualified,
                "has_price": has_price,
                "unit_cost": unit_cost,
                "cost_per_correct": cost_per_correct,
                "price_key": price_key,
                "is_pinned": (rid == explicit_pin),
                "is_default_fallback": (rid == default_fallback_id),
            })

        # If caller/user explicitly pinned a model for this role, enforce hard constraints strictly!
        if explicit_pin:
            matched_elig = next((c for c in eligible if c["registry_id"] == explicit_pin), None)
            if matched_elig is None:
                matched_excl = next((e for e in excluded if e["registry_id"] == explicit_pin), None)
                return {
                    "role": role,
                    "selected": None,
                    "blocked": True,
                    "reason": f"pinned_model_excluded:{explicit_pin}:{(matched_excl or {}).get('reasons', ['not_found'])}",
                    "confidence": "none",
                    "candidates_considered": [c["registry_id"] for c in eligible],
                    "excluded": excluded,
                }
            conf = "high" if matched_elig["qualified"] else ("low" if matched_elig["sample_count"] == 0 else "medium")
            return {
                "role": role,
                "selected": matched_elig["registry_id"],
                "selected_meta": matched_elig,
                "blocked": False,
                "reason": "manual_pin",
                "confidence": conf,
                "recommendation_only": not matched_elig["qualified"],
                "candidates_considered": [c["registry_id"] for c in eligible],
                "excluded": excluded,
            }

        if not eligible:
            return {
                "role": role,
                "selected": None,
                "blocked": True,
                "reason": "no_independent_reviewer_available" if (role == "reviewer" and exclude_producers) else f"no_eligible_candidate_for_{role}",
                "confidence": "none",
                "candidates_considered": [],
                "excluded": excluded,
            }

        qualified_list = [c for c in eligible if c["qualified"]]
        if qualified_list:
            if eff_strategy == "quality_first":
                ordered = sorted(
                    qualified_list,
                    key=lambda c: (
                        -(c["pass_rate"] or 0.0),
                        c["false_approvals"],
                        c["unexpected_writes"],
                        -c["sample_count"],
                        c["mean_tokens"] if isinstance(c["mean_tokens"], (int, float)) else 1e12,
                        c["registry_id"],
                    ),
                )
            elif eff_strategy == "cost_first":
                # Only compare cost across same currency/unit; unknown price NEVER sorts as 0!
                known_price_cands = [c for c in qualified_list if c["has_price"] and c["cost_per_correct"] is not None]
                if known_price_cands:
                    ordered = sorted(
                        known_price_cands,
                        key=lambda c: (
                            c["cost_per_correct"],
                            -(c["pass_rate"] or 0.0),
                            -c["sample_count"],
                            c["registry_id"],
                        ),
                    )
                else:
                    ordered = sorted(
                        qualified_list,
                        key=lambda c: (-(c["pass_rate"] or 0.0), -c["sample_count"], c["registry_id"]),
                    )
            elif eff_strategy == "local_first":
                ordered = sorted(
                    qualified_list,
                    key=lambda c: (
                        0 if c["is_local"] else 1,
                        -(c["pass_rate"] or 0.0),
                        c["unit_cost"] if (c["has_price"] and c["unit_cost"] is not None) else 1e12,
                        -c["sample_count"],
                        c["registry_id"],
                    ),
                )
            else:  # balanced
                ordered = sorted(
                    qualified_list,
                    key=lambda c: (
                        c["false_approvals"],
                        c["unexpected_writes"],
                        -(c["pass_rate"] or 0.0),
                        c["unit_cost"] if (c["has_price"] and c["unit_cost"] is not None) else 1e12,
                        0 if c["is_local"] else 1,
                        -c["sample_count"],
                        c["registry_id"],
                    ),
                )
            chosen = ordered[0]
            return {
                "role": role,
                "selected": chosen["registry_id"],
                "selected_meta": chosen,
                "blocked": False,
                "reason": f"evidence_ranked:{eff_strategy}",
                "confidence": "high" if chosen["sample_count"] >= max(5, int(min_samples)) else "medium",
                "recommendation_only": False,
                "candidates_considered": [c["registry_id"] for c in eligible],
                "excluded": excluded,
            }

        # Insufficient empirical evidence -> prefer user default fallback if eligible, else best partial observation with low confidence
        ordered_low = sorted(
            eligible,
            key=lambda c: (
                0 if c["is_default_fallback"] else 1,
                c["false_approvals"],
                c["unexpected_writes"],
                -(c["pass_rate"] if c["pass_rate"] is not None else -1.0),
                -c["sample_count"],
                c["registry_id"],
            ),
        )
        chosen = ordered_low[0]
        return {
            "role": role,
            "selected": chosen["registry_id"],
            "selected_meta": chosen,
            "blocked": False,
            "reason": "insufficient_samples_using_default" if chosen["is_default_fallback"] else "insufficient_samples_best_available",
            "confidence": "low",
            "recommendation_only": True,
            "candidates_considered": [c["registry_id"] for c in eligible],
            "excluded": excluded,
        }

    # Resolve in exact dependency order:
    # 1. main & student FIRST (determines whether Student can execute standalone without Teacher!)
    # 2. teacher ONLY when required (never mark missing Teacher as blocked for admitted standalone Student!)
    # 3. reviewer LAST (must exclude actual producer deployment + same-deployment aliases)
    teacher_needed = True
    teacher_skip_reason = ""
    if "main" in required_roles:
        dec = _select_for_role("main")
        decisions["main"] = dec
        if dec["blocked"]:
            blocked_roles.append("main")

    if "student" in required_roles:
        dec = _select_for_role("student")
        decisions["student"] = dec
        if dec["blocked"]:
            blocked_roles.append("student")
        elif workflow_exists and execution_stage != "teach":
            stu_meta = dec["selected_meta"]
            stu_fp = stu_meta["deployment_fingerprint"]
            binding_ok = bool(
                isinstance(admitted_asset_binding, dict)
                and admitted_asset_binding.get("admitted")
                and (
                    not admitted_asset_binding.get("student_deployment_fingerprint")
                    or admitted_asset_binding.get("student_deployment_fingerprint") == stu_fp
                )
            )
            if admitted_student_fingerprint and stu_fp == admitted_student_fingerprint:
                teacher_needed = False
                teacher_skip_reason = "admitted_student_standalone"
            elif binding_ok:
                teacher_needed = False
                teacher_skip_reason = "admitted_asset_binding_standalone"
            elif (not dec.get("recommendation_only")) and stu_meta["qualified"] and stu_meta["false_approvals"] == 0:
                teacher_needed = False
                teacher_skip_reason = "proficient_student_standalone"

    if "teacher" in required_roles:
        if not teacher_needed and execution_stage != "teach":
            decisions["teacher"] = {
                "role": "teacher",
                "selected": None,
                "selected_meta": None,
                "blocked": False,
                "skipped": True,
                "reason": teacher_skip_reason,
                "confidence": "n/a",
                "candidates_considered": [],
                "excluded": [],
            }
        else:
            dec = _select_for_role("teacher")
            decisions["teacher"] = dec
            if dec["blocked"]:
                blocked_roles.append("teacher")

    if "reviewer" in required_roles:
        excl_producers: list[tuple[dict[str, Any], dict[str, Any]]] = []
        if indep_rev:
            roles_to_exclude = (producer_role,) if producer_role in {"student", "teacher"} else ("student", "teacher")
            for p_role in roles_to_exclude:
                p_meta = (decisions.get(p_role) or {}).get("selected_meta")
                if p_meta:
                    p_entry, p_ep = registry.get_model_and_endpoint(p_meta["registry_id"])
                    if p_ep:
                        excl_producers.append((p_entry, p_ep))
        dec = _select_for_role("reviewer", exclude_producers=excl_producers or None)
        decisions["reviewer"] = dec
        if dec["blocked"]:
            blocked_roles.append("reviewer")

    overall_ok = (len(blocked_roles) == 0)
    return {
        "ok": overall_ok,
        "task_signature": task_signature,
        "execution_stage": execution_stage,
        "strategy": eff_strategy,
        "require_independent_reviewer": indep_rev,
        "blocked_roles": blocked_roles,
        "teacher_needed": teacher_needed,
        "teacher_skip_reason": teacher_skip_reason,
        "decisions": decisions,
        "resolved_at": _utc_now_iso(),
    }


def freeze_route_binding(
    resolution: dict[str, Any],
    *,
    asset_hashes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Snapshot selected deployments, fingerprints & asset hashes at task start for resume checks."""
    frozen_roles: dict[str, Any] = {}
    for role, dec in (resolution.get("decisions") or {}).items():
        if dec.get("selected"):
            meta = dec.get("selected_meta") or {}
            frozen_roles[role] = {
                "registry_id": dec["selected"],
                "model_id": meta.get("model_id"),
                "endpoint_origin": meta.get("endpoint_origin"),
                "deployment_digest": meta.get("deployment_digest"),
                "deployment_fingerprint": meta.get("deployment_fingerprint"),
            }
    return {
        "schema_version": "goaltree.frozen_route.v2",
        "task_signature": resolution.get("task_signature"),
        "strategy": resolution.get("strategy"),
        "teacher_needed": bool(resolution.get("teacher_needed", True)),
        "frozen_at": _utc_now_iso(),
        "roles": frozen_roles,
        "asset_hashes": copy.deepcopy(asset_hashes or {}),
    }


def verify_frozen_route_for_resume(
    frozen_binding: dict[str, Any],
    registry: Any,
    *,
    current_asset_hashes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify original bound deployment & assets without silently swapping or re-running on default switch."""
    issues: list[str] = []
    models = registry.data.get("models") or {}
    endpoints = registry.data.get("endpoints") or {}
    for role, spec in (frozen_binding.get("roles") or {}).items():
        rid = spec.get("registry_id")
        entry = models.get(rid or "")
        if not entry or not entry.get("enabled", True):
            issues.append(f"{role}:{rid} 已被移除或禁用，请重新选择模型后启动。")
            continue
        ep = endpoints.get(entry.get("endpoint_id") or "")
        ok, missing = is_entry_configured(entry, ep)
        if not ok or ep is None:
            issues.append(f"{role}:{rid} 配置缺失 ({','.join(missing)})，请重新配置或重新选择。")
            continue
        cur_fp = compute_model_config_fingerprint(entry, ep)
        if spec.get("deployment_fingerprint") and cur_fp != spec["deployment_fingerprint"]:
            issues.append(f"{role}:{rid} 部署指纹或配置已变化，请确认重新校准或重新选择模型。")
    frozen_assets = frozen_binding.get("asset_hashes") or {}
    if current_asset_hashes and frozen_assets:
        for k in ("teaching_sha256", "guard_rules_sha256", "policy_sha256", "tool_version"):
            if frozen_assets.get(k) and current_asset_hashes.get(k) and frozen_assets[k] != current_asset_hashes[k]:
                issues.append(f"资产 {k} 已变更（{str(frozen_assets[k])[:12]}→{str(current_asset_hashes[k])[:12]}），不能沿用旧计划。")
    return {"valid": len(issues) == 0, "issues": issues}


def evaluate_student_switch_impact(
    *,
    old_entry: dict[str, Any] | None,
    new_entry: dict[str, Any],
    new_endpoint: dict[str, Any],
    teaching_assets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Preserve workflows & assets when switching Student; mark old-Student assets needing revalidation."""
    new_fp = compute_model_config_fingerprint(new_entry, new_endpoint)
    needs_tools = any(bool(a.get("required_tools")) for a in teaching_assets)
    pstate = new_entry.get("probe_state") or {}
    nt_status = ((pstate.get("last_probe") or {}).get("native_tools")) or "unknown"
    protocol_compatible = (not needs_tools) or (nt_status in {"verified", "unknown"})

    updated_assets: list[dict[str, Any]] = []
    for asset in teaching_assets:
        copy_a = copy.deepcopy(asset)
        bound_fp = copy_a.get("student_fingerprint") or copy_a.get("student_model")
        if old_entry and (bound_fp == old_entry.get("deployment_fingerprint") or bound_fp == old_entry.get("model_id")):
            copy_a["revalidation_status"] = "needs_revalidation"
            copy_a["revalidation_reason"] = f"student_switched_to:{new_entry.get('registry_id')}"
        elif bound_fp != new_fp and bound_fp != new_entry.get("model_id"):
            copy_a["revalidation_status"] = "needs_revalidation"
        updated_assets.append(copy_a)

    return {
        "workflows_preserved": True,
        "rules_preserved": True,
        "protocol_compatible": protocol_compatible,
        "native_tools_status": nt_status,
        "new_student_fingerprint": new_fp,
        "teaching_assets": updated_assets,
        "revalidation_required_count": sum(1 for a in updated_assets if a.get("revalidation_status") == "needs_revalidation"),
    }
