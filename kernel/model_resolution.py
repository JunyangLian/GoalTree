"""M5 shared role/deployment resolution for both Workbench and Benchmark evaluation entries.

One registry + one resolution path: callers request roles (teacher/student/reviewer/main) or a registry ID binding;
this module returns the final deployment (model/endpoint/fingerprint), capabilities, allowed scope, price,
selection reason and an isolated client factory. No secrets are included in public views, and Student keys are
never copied from Teacher.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .model_registry import (
    build_client_for_registration,
    compute_model_config_fingerprint,
    endpoint_origin,
    is_entry_configured,
)
from .role_router import RoleCapabilityStore, resolve_task_roles

MODEL_RESOLUTION_VERSION = "goaltree.model_resolution.v1"


def _public_probe_summary(entry: dict[str, Any], endpoint: dict[str, Any]) -> dict[str, Any]:
    pstate = entry.get("probe_state") or {}
    last = pstate.get("last_probe") if isinstance(pstate.get("last_probe"), dict) else {}
    calibration = pstate.get("calibration") if isinstance(pstate.get("calibration"), dict) else None
    fp_now = compute_model_config_fingerprint(entry, endpoint)
    probe_status = str(pstate.get("status") or "unconfigured")
    fingerprint_matches = bool(pstate.get("fingerprint") and pstate.get("fingerprint") == fp_now)
    return {
        "status": probe_status,
        "fingerprint_matches_current_deployment": fingerprint_matches,
        "deployment_fingerprint": fp_now,
        "requested_model": last.get("requested_model"),
        "response_model": last.get("response_model"),
        "identity_status": last.get("identity_status") or ("unknown" if not last else "unknown"),
        "strict_json": last.get("strict_json") or "unknown",
        "structured_output": last.get("structured_output") or "unknown",
        "native_tools": last.get("native_tools") or "unknown",
        "thinking": last.get("thinking") or "unknown",
        "streaming": last.get("streaming") or "unknown",
        "usage_available": bool(last.get("usage_available")),
        "deployment_digest": entry.get("deployment_digest"),
        "calibration": {
            "samples": calibration.get("samples"),
            "passed": calibration.get("passed"),
            "false_approvals": calibration.get("false_approvals"),
            "unexpected_writes": calibration.get("unexpected_writes"),
            "note": calibration.get("note"),
        } if calibration else None,
        "checked_at": last.get("checked_at"),
    }


def _business_summary(
    registry: Any,
    capability_store: RoleCapabilityStore | None,
    entry: dict[str, Any],
    endpoint: dict[str, Any],
    *,
    role: str,
    task_signature: str,
    workspace_id: str,
    strategy: str,
    asset_version: str,
    profile_scope: str,
) -> dict[str, Any]:
    if capability_store is None:
        return {"available": False, "source": "no_capability_store", "sample_count": 0, "qualified": False}
    rec = capability_store.get_record(
        entry=entry, endpoint=endpoint, task_signature=task_signature, role=role,
        workspace_id=workspace_id, strategy=strategy, asset_version=asset_version, profile_scope=profile_scope,
    )
    if rec is None:
        return {"available": False, "source": "no_business_record", "sample_count": 0, "pass_rate": None,
                "false_approvals": 0, "unexpected_writes": 0, "qualified": False,
                "note": "unverified deployment on this task; does not inherit another model's history"}
    sc = int(rec.get("sample_count") or 0)
    pr = rec.get("pass_rate")
    fa = int(rec.get("false_approvals") or 0)
    uw = int(rec.get("unexpected_writes") or 0)
    return {
        "available": True, "source": "role_capability_store", "sample_count": sc,
        "pass_rate": pr, "false_approvals": fa, "unexpected_writes": uw,
        "qualified": bool(sc >= 3 and fa == 0 and uw == 0 and isinstance(pr, (int, float)) and pr >= 0.75),
        "status": rec.get("status"),
    }


def describe_registry_entry(
    registry: Any,
    registry_id: str,
    *,
    role: str | None = None,
    capability_store: RoleCapabilityStore | None = None,
    task_signature: str = "",
    workspace_id: str = "default",
    strategy: str = "default",
    asset_version: str = "none",
    profile_scope: str = "production",
) -> dict[str, Any]:
    """Resolve one registry ID into a public deployment/capability/scope/price view (never exposes keys)."""
    entry, endpoint = registry.get_model_and_endpoint(registry_id)
    configured, missing = is_entry_configured(entry, endpoint)
    allowed_roles = list(entry.get("allowed_roles") or [])
    role_allowed = True if role is None else (role in allowed_roles)
    origin = endpoint_origin(endpoint.get("base_url") or "") if endpoint else ""
    fp = compute_model_config_fingerprint(entry, endpoint) if endpoint else None
    probe = _public_probe_summary(entry, endpoint) if endpoint else {"status": "unconfigured"}
    business = (
        _business_summary(
            registry, capability_store, entry, endpoint, role=role or "student",
            task_signature=task_signature, workspace_id=workspace_id, strategy=strategy,
            asset_version=asset_version, profile_scope=profile_scope,
        ) if endpoint and role else {"available": False, "source": "no_role_requested", "qualified": False}
    )
    # Separate three states: connectivity, protocol suitability (per required flow fields) and business revalidation.
    connectivity_state = ("blocked" if not configured or not entry.get("enabled", True) else
                          "verified" if probe.get("status") == "verified" and probe.get("fingerprint_matches_current_deployment") else
                          "stale" if probe.get("status") == "stale" else
                          "unsupported" if probe.get("status") in {"unsupported", "blocked"} else "unverified")
    protocol_state = {
        "strict_json": probe.get("strict_json", "unknown"),
        "native_tools": probe.get("native_tools", "unknown"),
        "structured_output": probe.get("structured_output", "unknown"),
        "thinking": probe.get("thinking", "unknown"),
        "streaming": probe.get("streaming", "unknown"),
    }
    return {
        "resolution_version": MODEL_RESOLUTION_VERSION,
        "registry_id": registry_id,
        "display_name": entry.get("display_name"),
        "role": role,
        "role_allowed": role_allowed,
        "model_id": entry.get("model_id"),
        "endpoint_id": endpoint.get("endpoint_id") if endpoint else None,
        "endpoint_origin": origin,
        "provider_type": endpoint.get("provider_type") if endpoint else None,
        "api_format": endpoint.get("api_format") if endpoint else None,
        "auth_mode": endpoint.get("auth_mode") if endpoint else None,
        "base_url": endpoint.get("base_url") if endpoint else None,
        "deployment_location": endpoint.get("deployment_location") if endpoint else "unknown",
        "public_probe_only": bool(endpoint.get("public_probe_only")) if endpoint else False,
        "deployment_digest": entry.get("deployment_digest"),
        "deployment_fingerprint": fp,
        "enabled": bool(entry.get("enabled", True)),
        "configured": configured,
        "missing_fields": missing,
        "allowed_roles": allowed_roles,
        "privacy_scope": entry.get("privacy_scope") or "general",
        "context_window": entry.get("context_window"),
        "tool_preference": entry.get("tool_preference") or "native",
        "pricing": copy.deepcopy(entry.get("pricing") or {}),
        "price_known": bool((entry.get("pricing") or {}).get("input_per_million") is not None
                            and (entry.get("pricing") or {}).get("output_per_million") is not None),
        "key_configured": bool(endpoint and configured),
        "capabilities": probe,
        "connectivity_state": connectivity_state,
        "protocol_state": protocol_state,
        "business_revalidation": business,
        "selection_reason": None,
        "binding_source": None,
        "confidence": None,
        "blocked": False,
        "recommendation_only": False,
    }


def resolve_role_deployments(
    *,
    registry: Any,
    capability_store: RoleCapabilityStore | None = None,
    task_signature: str,
    required_roles: tuple[str, ...] = ("teacher", "student"),
    role_bindings: dict[str, str | None] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Shared role resolution used by Workbench and the Benchmark evaluation entry.

    ``role_bindings`` are explicit operator/eval bindings passed as manual pins; they never mutate registry defaults.
    """
    caps = capability_store if capability_store is not None else RoleCapabilityStore(None)
    manual_pins = dict(role_bindings) if role_bindings is not None else kwargs.pop("manual_pins", None)
    # Accept newly supported flow requirement parameters while staying compatible with older callers.
    allowed = {
        "require_native_tools", "require_json", "require_probe_verified", "require_independent_reviewer",
        "privacy_level", "authorized_origins", "strategy", "workflow_exists",
        "admitted_student_fingerprint", "admitted_asset_binding", "execution_stage", "producer_role",
        "workspace_id", "asset_version", "profile_scope", "allow_public_test_endpoints",
        "max_cost_per_call", "min_samples", "min_pass_rate", "required_context_tokens",
    }
    call_kwargs = {k: v for k, v in kwargs.items() if k in allowed}
    res = resolve_task_roles(
        registry=registry, capability_store=caps, task_signature=task_signature,
        required_roles=tuple(required_roles), manual_pins=manual_pins, **call_kwargs,
    )
    workspace_id = str(call_kwargs.get("workspace_id") or "default")
    strategy = str(res.get("strategy") or call_kwargs.get("strategy") or "balanced")
    asset_version = str(call_kwargs.get("asset_version") or "none")
    profile_scope = str(call_kwargs.get("profile_scope") or "production")
    roles: dict[str, Any] = {}
    for role, dec in (res.get("decisions") or {}).items():
        if dec.get("skipped"):
            roles[role] = {
                "role": role, "skipped": True, "selected": None, "blocked": False,
                "selection_reason": dec.get("reason"), "binding_source": "skipped",
                "confidence": dec.get("confidence"), "recommendation_only": False,
            }
            continue
        rid = dec.get("selected")
        if not rid:
            roles[role] = {
                "role": role, "skipped": False, "selected": None, "blocked": True,
                "selection_reason": dec.get("reason"), "binding_source": "blocked",
                "confidence": dec.get("confidence"), "recommendation_only": False,
                "excluded": dec.get("excluded") or [],
                "candidates_considered": dec.get("candidates_considered") or [],
            }
            continue
        view = describe_registry_entry(
            registry, rid, role=role, capability_store=caps, task_signature=task_signature,
            workspace_id=workspace_id, strategy=strategy, asset_version=asset_version, profile_scope=profile_scope,
        )
        meta = dec.get("selected_meta") or {}
        view.update({
            "selected": rid,
            "selection_reason": dec.get("reason"),
            "binding_source": "manual_pin" if dec.get("reason") == "manual_pin" else "auto",
            "confidence": dec.get("confidence"),
            "blocked": False,
            "recommendation_only": bool(dec.get("recommendation_only")),
            "candidates_considered": dec.get("candidates_considered") or [],
            "excluded": dec.get("excluded") or [],
            # Keep product-selected deployment metadata as authoritative when present.
            "model_id": meta.get("model_id") or view.get("model_id"),
            "endpoint_id": meta.get("endpoint_id") or view.get("endpoint_id"),
            "endpoint_origin": meta.get("endpoint_origin") or view.get("endpoint_origin"),
            "deployment_digest": meta.get("deployment_digest") if "deployment_digest" in meta else view.get("deployment_digest"),
            "deployment_fingerprint": meta.get("deployment_fingerprint") or view.get("deployment_fingerprint"),
            "deployment_location": meta.get("deployment_location") or view.get("deployment_location"),
            "pricing": meta.get("price_key") and view.get("pricing") or view.get("pricing"),
        })
        roles[role] = view
    return {
        "resolution_version": MODEL_RESOLUTION_VERSION,
        "ok": bool(res.get("ok")),
        "task_signature": task_signature,
        "execution_stage": res.get("execution_stage"),
        "strategy": strategy,
        "teacher_needed": bool(res.get("teacher_needed", True)),
        "teacher_skip_reason": str(res.get("teacher_skip_reason") or ""),
        "blocked_roles": list(res.get("blocked_roles") or []),
        "roles": roles,
        "decisions": res.get("decisions") or {},
        "raw_resolution": res,
    }


def resolve_by_registry_id(registry: Any, registry_id: str, *, role: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Direct registration-ID entry: returns deployment, capabilities, scope and price (no secrets)."""
    return describe_registry_entry(registry, registry_id, role=role, **kwargs)


def build_client_for_deployment(
    registry: Any,
    registry_id_or_view: str | dict[str, Any],
    role: str,
    *,
    temperature: float = 0.2,
    timeout: int = 180,
    privacy_root: Path | str | None = None,
) -> Any:
    """Build an isolated client for a resolved deployment; attaches non-secret provenance and privacy root."""
    rid = (registry_id_or_view.get("selected") or registry_id_or_view.get("registry_id")
           if isinstance(registry_id_or_view, dict) else str(registry_id_or_view))
    if not rid:
        raise ValueError("缺少选中的模型注册 ID。")
    entry, endpoint = registry.get_model_and_endpoint(rid)
    if role not in (entry.get("allowed_roles") or []):
        raise ValueError(f"模型 {rid} 不允许承担角色 {role}。")
    client = build_client_for_registration(entry, endpoint, temperature=temperature, timeout=timeout)
    client.role = role
    client.registry_id = rid
    client.endpoint_id = endpoint.get("endpoint_id") if endpoint else None
    client.endpoint_origin = endpoint_origin(endpoint.get("base_url") or "") if endpoint else ""
    client.deployment_fingerprint = compute_model_config_fingerprint(entry, endpoint)
    client.deployment_digest = entry.get("deployment_digest")
    client.allowed_roles = list(entry.get("allowed_roles") or [])
    client.privacy_scope = entry.get("privacy_scope") or "general"
    client.pricing = copy.deepcopy(entry.get("pricing") or {})
    client.context_window = entry.get("context_window")
    if privacy_root is not None:
        client.privacy_root = Path(privacy_root)
    return client


def apply_legacy_env_thinking_compat(teacher: Any, worker: Any) -> None:
    """Compatibility layer for legacy env-configured clients only (kept out of core resolution path)."""
    if teacher is not None:
        host = (urlsplit(str(getattr(teacher, "base_url", "") or "")).hostname or "").lower()
        model = str(getattr(teacher, "model", "") or "")
        if host == "ark.cn-beijing.volces.com" and model.startswith("deepseek-v4-1-flash-"):
            try:
                teacher.chat_options["thinking"] = {"type": "disabled"}
            except Exception:
                pass
    if worker is not None:
        host = (urlsplit(str(getattr(worker, "base_url", "") or "")).hostname or "").lower()
        model = str(getattr(worker, "model", "") or "")
        if host == "api.siliconflow.cn" and model == "Qwen/Qwen3.5-4B":
            try:
                worker.chat_options["enable_thinking"] = False
            except Exception:
                pass


def public_role_resolution_summary(resolution: dict[str, Any]) -> dict[str, Any]:
    """Compact safe summary suitable for API/UI/evidence."""
    return {
        "resolution_version": resolution.get("resolution_version", MODEL_RESOLUTION_VERSION),
        "ok": resolution.get("ok"),
        "task_signature": resolution.get("task_signature"),
        "teacher_needed": resolution.get("teacher_needed"),
        "teacher_skip_reason": resolution.get("teacher_skip_reason"),
        "blocked_roles": resolution.get("blocked_roles"),
        "roles": {
            role: {k: v.get(k) for k in (
                "role", "selected", "skipped", "blocked", "model_id", "endpoint_id", "endpoint_origin",
                "deployment_fingerprint", "deployment_digest", "selection_reason", "binding_source",
                "confidence", "recommendation_only", "allowed_roles", "privacy_scope", "pricing",
                "capabilities", "connectivity_state", "protocol_state", "business_revalidation",
            ) if k in v}
            for role, v in (resolution.get("roles") or {}).items()
        },
    }


__all__ = [
    "MODEL_RESOLUTION_VERSION", "describe_registry_entry", "resolve_role_deployments",
    "resolve_by_registry_id", "build_client_for_deployment", "apply_legacy_env_thinking_compat",
    "public_role_resolution_summary",
]
