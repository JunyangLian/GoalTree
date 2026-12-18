"""Versioned multi-model pool registry, endpoint separation, legacy migration & client factory."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .persistence import write_json_atomic
from .providers.clients import (
    AnthropicCompatibleModelClient,
    OllamaModelClient,
    OpenAICompatibleModelClient,
)

POOL_SCHEMA_VERSION = "goaltree.model_pool.v1"
PUBLIC_TEST_ALLOWED_HOSTS = frozenset({"x.chuangxin.com"})
PUBLIC_TEST_ALLOWED_PORTS = frozenset({11434})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

VALID_PROVIDER_TYPES = frozenset({"openai_compatible", "anthropic", "ollama"})
VALID_API_FORMATS = frozenset({"chat_completions", "responses", "messages", "generate"})
VALID_AUTH_MODES = frozenset({"bearer", "none"})
VALID_ROLES = ("main", "teacher", "student", "reviewer")
VALID_PRIVACY_SCOPES = ("public", "general", "sensitive", "core")
VALID_DEPLOY_LOCATIONS = frozenset({"cloud", "local", "lan", "public_test_remote", "unknown"})
VALID_THINKING_MODES = frozenset({"off", "on", "auto"})
VALID_THINKING_WIRE_STYLES = frozenset({"auto", "reasoning_effort", "enable_thinking", "ark_thinking", "none"})
VALID_STRATEGIES = frozenset({"balanced", "quality_first", "cost_first", "local_first"})
VALID_PROBE_STATUSES = frozenset({"unconfigured", "unverified", "verified", "unsupported", "unknown", "blocked", "stale"})


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _clean_str(val: Any, limit: int = 500) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError("配置字段必须是字符串。")
    s = val.strip()
    if len(s) > limit:
        raise ValueError(f"配置字段长度超过上限 ({limit})。")
    return s


def _normalize_url(base_url: str) -> str:
    return str(base_url or "").strip().rstrip("/")


def validate_endpoint_url(
    base_url: str,
    *,
    auth_mode: str = "bearer",
    public_probe_only: bool = False,
    api_key_present: bool = False,
) -> str:
    """Enforce HTTPS or loopback HTTP, plus strict narrow exception for Qwen4 public test endpoint."""
    url = _normalize_url(base_url)
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.username or parts.password or parts.fragment:
        raise ValueError("接口地址不允许包含用户名、密码或片段。")
    if parts.scheme == "https" and parts.netloc:
        return url
    host = (parts.hostname or "").lower()
    if parts.scheme == "http" and host in LOOPBACK_HOSTS:
        return url
    if (
        parts.scheme == "http"
        and host in PUBLIC_TEST_ALLOWED_HOSTS
        and parts.port in PUBLIC_TEST_ALLOWED_PORTS
        and public_probe_only
        and auth_mode == "none"
    ):
        if api_key_present:
            raise ValueError("公开 HTTP 测试端点禁止绑定任何 API Key。")
        return url
    raise ValueError("接口地址必须是 https 或本机 127.0.0.1（仅授权的公开测试 HTTP 端点需明确启用 no-auth + 仅公开测试）。")


def is_loopback_url(base_url: str) -> bool:
    parts = urlsplit(str(base_url or ""))
    return (parts.hostname or "").lower() in LOOPBACK_HOSTS


def endpoint_origin(base_url: str) -> str:
    parts = urlsplit(_normalize_url(base_url))
    if not parts.scheme or not parts.hostname:
        return ""
    host = parts.hostname.lower()
    if parts.port:
        return f"{parts.scheme}://{host}:{parts.port}"
    return f"{parts.scheme}://{host}"


def default_pricing() -> dict[str, Any]:
    return {
        "input_per_million": None,
        "output_per_million": None,
        "currency": None,
        "unit": None,
    }


def _normalize_pricing(raw: Any) -> dict[str, Any]:
    base = default_pricing()
    if not isinstance(raw, dict):
        return base
    for k in ("input_per_million", "output_per_million"):
        v = raw.get(k)
        if v is None or v == "":
            base[k] = None
        elif isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(f"无效价格数值 {k}: {v!r}")
        else:
            base[k] = float(v)
    cur = _clean_str(raw.get("currency"), 16)
    unit = _clean_str(raw.get("unit"), 32)
    base["currency"] = cur or None
    base["unit"] = unit or ("per_1m_tokens" if (base["input_per_million"] is not None or base["output_per_million"] is not None) else None)
    return base


def _default_probe_state(status: str = "unconfigured") -> dict[str, Any]:
    return {
        "status": status if status in VALID_PROBE_STATUSES else "unconfigured",
        "fingerprint": None,
        "last_probe": None,
        "calibration": None,
        "historical_records": [],
    }


def build_builtin_presets() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Six built-in editable/disableable presets (NEVER claims unconfigured items are online)."""
    endpoints: dict[str, dict[str, Any]] = {
        "ep_glm": {
            "endpoint_id": "ep_glm",
            "label": "GLM Endpoint (待配置)",
            "provider_type": "openai_compatible",
            "api_format": "chat_completions",
            "base_url": "",
            "auth_mode": "bearer",
            "api_key": "",
            "deployment_location": "cloud",
            "public_probe_only": False,
        },
        "ep_ark": {
            "endpoint_id": "ep_ark",
            "label": "Volcengine Ark",
            "provider_type": "openai_compatible",
            "api_format": "chat_completions",
            "base_url": "https://ark.cn-beijing.volces.com/api/v3",
            "auth_mode": "bearer",
            "api_key": "",
            "deployment_location": "cloud",
            "public_probe_only": False,
        },
        "ep_qwen4_pubtest": {
            "endpoint_id": "ep_qwen4_pubtest",
            "label": "Qwen4 Public Test HTTP (仅公开测试)",
            "provider_type": "openai_compatible",
            "api_format": "chat_completions",
            "base_url": "http://x.chuangxin.com:11434/v1",
            "auth_mode": "none",
            "api_key": "",
            "deployment_location": "public_test_remote",
            "public_probe_only": True,
        },
        "ep_qwen38": {
            "endpoint_id": "ep_qwen38",
            "label": "Qwen3.8-27B Endpoint (待配置)",
            "provider_type": "openai_compatible",
            "api_format": "chat_completions",
            "base_url": "",
            "auth_mode": "bearer",
            "api_key": "",
            "deployment_location": "unknown",
            "public_probe_only": False,
        },
        "ep_siliconflow": {
            "endpoint_id": "ep_siliconflow",
            "label": "SiliconFlow",
            "provider_type": "openai_compatible",
            "api_format": "chat_completions",
            "base_url": "https://api.siliconflow.cn/v1",
            "auth_mode": "bearer",
            "api_key": "",
            "deployment_location": "cloud",
            "public_probe_only": False,
        },
    }

    models: dict[str, dict[str, Any]] = {
        "glm54": {
            "registry_id": "glm54",
            "display_name": "GLM-5.4",
            "endpoint_id": "ep_glm",
            "model_id": "",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["main", "teacher", "reviewer"],
            "privacy_scope": "general",
            "context_window": None,
            "total_params_b": None,
            "active_params_b": None,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "auto"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unconfigured"),
            "notes": "困难任务 Teacher 与独立 Reviewer 候选，请先配置服务端点、实际模型 ID 与 Key。",
        },
        "ds-flash": {
            "registry_id": "ds-flash",
            "display_name": "DeepSeek Flash",
            "endpoint_id": "ep_ark",
            "model_id": "deepseek-v4-1-flash-261017",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["main", "teacher", "student", "reviewer"],
            "privacy_scope": "general",
            "context_window": 65536,
            "total_params_b": None,
            "active_params_b": None,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "ark_thinking"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unconfigured"),
            "notes": "兼容现有 Ark DeepSeek Flash；历史模型 ID 为 deepseek-v4-1-flash-261017。",
        },
        "qwen4-a3b": {
            "registry_id": "qwen4-a3b",
            "display_name": "Qwen4-35B-A3B-Fast",
            "endpoint_id": "ep_qwen4_pubtest",
            "model_id": "Qwen4-35B-A3B-fast:latest",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["student", "teacher"],
            "privacy_scope": "public",
            "context_window": 65536,
            "total_params_b": 35.0,
            "active_params_b": 3.0,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "reasoning_effort"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unverified"),
            "notes": "35B 总参数 / 3B 激活 MoE；当前绑定公开测试 HTTP 端点（仅公开测试，无认证）。",
        },
        "qwen38-27b": {
            "registry_id": "qwen38-27b",
            "display_name": "Qwen3.8-27B",
            "endpoint_id": "ep_qwen38",
            "model_id": "",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["main", "teacher", "student"],
            "privacy_scope": "general",
            "context_window": None,
            "total_params_b": 27.0,
            "active_params_b": 27.0,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "auto"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unconfigured"),
            "notes": "与 Qwen4 并列的多步执行候选；请按服务商实际模型 ID 配置。",
        },
        "qwen35-9b": {
            "registry_id": "qwen35-9b",
            "display_name": "Qwen3.5-9B",
            "endpoint_id": "ep_siliconflow",
            "model_id": "Qwen/Qwen3.5-9B",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["main", "student"],
            "privacy_scope": "general",
            "context_window": 32768,
            "total_params_b": 9.0,
            "active_params_b": 9.0,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "enable_thinking"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unconfigured"),
            "notes": "正式轻量主力候选，待测原生工具与受教收益。",
        },
        "qwen35-4b": {
            "registry_id": "qwen35-4b",
            "display_name": "Qwen3.5-4B",
            "endpoint_id": "ep_siliconflow",
            "model_id": "Qwen/Qwen3.5-4B",
            "enabled": True,
            "preset": True,
            "deployment_digest": None,
            "deployment_fingerprint": None,
            "allowed_roles": ["student"],
            "privacy_scope": "general",
            "context_window": 32768,
            "total_params_b": 4.0,
            "active_params_b": 4.0,
            "pricing": default_pricing(),
            "thinking_policy": {"mode": "off", "wire_style": "enable_thinking"},
            "tool_preference": "native",
            "probe_state": _default_probe_state("unconfigured"),
            "notes": "低成本局部抽取/边界清晰复跑候选。",
        },
    }
    return endpoints, models


def compute_model_config_fingerprint(entry: dict[str, Any], endpoint: dict[str, Any]) -> str:
    """Fingerprint identifying deployment + protocol + critical inference params (excluding secrets)."""
    payload = {
        "registry_id": entry.get("registry_id"),
        "base_url": _normalize_url(endpoint.get("base_url") or ""),
        "provider_type": endpoint.get("provider_type"),
        "api_format": endpoint.get("api_format"),
        "auth_mode": endpoint.get("auth_mode"),
        "model_id": entry.get("model_id"),
        "deployment_digest": entry.get("deployment_digest"),
        "thinking_policy": entry.get("thinking_policy"),
        "tool_preference": entry.get("tool_preference"),
        "context_window": entry.get("context_window"),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clean_key_ref(value: Any) -> str:
    s = _clean_str(value, 120)
    if not s:
        return ""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
        raise ValueError("密钥引用必须是环境变量名（字母/数字/下划线）。")
    return s


def resolve_endpoint_api_key(endpoint: dict[str, Any] | None) -> str:
    """Resolve explicit key or environment key reference without mutating os.environ or exposing the value."""
    if not endpoint:
        return ""
    if endpoint.get("auth_mode") == "none":
        return ""
    raw = str(endpoint.get("api_key") or "").strip()
    if raw:
        return raw
    ref = str(endpoint.get("key_ref") or endpoint.get("api_key_env") or "").strip()
    if ref:
        return str(os.environ.get(ref) or "").strip()
    return ""


def is_entry_configured(entry: dict[str, Any], endpoint: dict[str, Any] | None) -> tuple[bool, list[str]]:
    missing: list[str] = []
    if not entry.get("model_id"):
        missing.append("model_id")
    if not endpoint or not _normalize_url(endpoint.get("base_url") or ""):
        missing.append("base_url")
    elif endpoint.get("auth_mode", "bearer") == "bearer" and not resolve_endpoint_api_key(endpoint):
        missing.append("api_key")
    return len(missing) == 0, missing


def _derive_ui_status(entry: dict[str, Any], endpoint: dict[str, Any] | None) -> str:
    if not entry.get("enabled", True):
        return "disabled"
    ok, _ = is_entry_configured(entry, endpoint)
    if not ok:
        return "unconfigured"
    pst = (entry.get("probe_state") or {}).get("status") or "unverified"
    if pst in VALID_PROBE_STATUSES:
        return pst
    return "unverified"


def sanitize_endpoint_public(ep: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(ep)
    raw_key = str(out.pop("api_key", "") or "").strip()
    ref = str(out.get("key_ref") or out.get("api_key_env") or "").strip()
    out["key_ref"] = ref or None
    out.pop("api_key_env", None)
    out["has_key"] = bool(raw_key or (ref and str(os.environ.get(ref) or "").strip()))
    return out


def sanitize_model_public(entry: dict[str, Any], endpoint: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(entry)
    ok, missing = is_entry_configured(entry, endpoint)
    out["configured"] = ok
    out["missing_fields"] = missing
    out["status_badge"] = _derive_ui_status(entry, endpoint)
    if endpoint:
        out["endpoint"] = sanitize_endpoint_public(endpoint)
        out["public_probe_only"] = bool(endpoint.get("public_probe_only", False))
        out["deployment_location"] = endpoint.get("deployment_location", "unknown")
        out["base_url"] = endpoint.get("base_url", "")
        out["auth_mode"] = endpoint.get("auth_mode", "bearer")
        out["has_key"] = bool(resolve_endpoint_api_key(endpoint))
        out["provider_type"] = endpoint.get("provider_type", "openai_compatible")
        out["api_format"] = endpoint.get("api_format", "chat_completions")
    else:
        out["endpoint"] = None
        out["public_probe_only"] = False
        out["deployment_location"] = "unknown"
        out["base_url"] = ""
        out["auth_mode"] = "bearer"
        out["has_key"] = False
        out["provider_type"] = "openai_compatible"
        out["api_format"] = "chat_completions"
    return out


def resolve_thinking_chat_options(entry: dict[str, Any], endpoint: dict[str, Any]) -> dict[str, Any]:
    """Compute wire chat_options solely from entry thinking_policy & provider capability (no hardcoded ID branching)."""
    tp = entry.get("thinking_policy") or {}
    mode = str(tp.get("mode") or "off").lower()
    style = str(tp.get("wire_style") or "auto").lower()
    if mode != "off" or style == "none":
        return {}
    if style == "ark_thinking":
        return {"thinking": {"type": "disabled"}}
    if style == "enable_thinking":
        return {"enable_thinking": False}
    if style == "reasoning_effort":
        return {"reasoning_effort": "none"}
    # Auto fallback derived strictly from endpoint host characteristics if explicitly 'auto'
    host = (urlsplit(_normalize_url(endpoint.get("base_url") or "")).hostname or "").lower()
    if host.endswith(".volces.com") or host == "ark.cn-beijing.volces.com":
        return {"thinking": {"type": "disabled"}}
    if host == "api.siliconflow.cn":
        return {"enable_thinking": False}
    if urlsplit(_normalize_url(endpoint.get("base_url") or "")).port == 11434:
        return {"reasoning_effort": "none"}
    return {}


def build_client_for_registration(
    entry: dict[str, Any],
    endpoint: dict[str, Any],
    *,
    temperature: float = 0.2,
    timeout: int = 180,
) -> Any:
    """Instantiate an isolated model client from registry/endpoint config WITHOUT mutating os.environ."""
    configured, missing = is_entry_configured(entry, endpoint)
    if not configured:
        raise ValueError(f"模型 {entry.get('registry_id')} 配置不完整：{', '.join(missing)}")
    if not entry.get("enabled", True):
        raise ValueError(f"模型 {entry.get('registry_id')} 已被禁用。")

    ptype = endpoint.get("provider_type", "openai_compatible")
    api_format = endpoint.get("api_format", "chat_completions")
    if ptype not in VALID_PROVIDER_TYPES:
        raise ValueError(f"不支持的接口类型：{ptype}（需要独立协议适配器）。")
    if api_format not in VALID_API_FORMATS:
        raise ValueError(f"不支持的协议格式：{api_format}（需要独立协议适配器）。")
    if ptype == "ollama" and api_format != "generate":
        raise ValueError(f"不支持的协议组合：{ptype}+{api_format}。")
    if ptype == "anthropic" and api_format not in {"messages", "chat_completions"}:
        raise ValueError(f"不支持的协议组合：{ptype}+{api_format}。")
    base_url = _normalize_url(endpoint.get("base_url") or "")
    auth_mode = endpoint.get("auth_mode", "bearer")
    api_key = "" if auth_mode == "none" else resolve_endpoint_api_key(endpoint)
    model_id = str(entry.get("model_id") or "").strip()

    if ptype == "anthropic":
        tp = entry.get("thinking_policy") or {}
        th = {"type": "disabled"} if tp.get("mode") == "off" and tp.get("wire_style") == "ark_thinking" else None
        return AnthropicCompatibleModelClient(
            model=model_id,
            base_url=base_url,
            api_key=api_key,
            temperature=temperature,
            timeout=timeout,
            thinking=th,
        )

    if ptype == "ollama" and api_format == "generate":
        host = base_url[:-3] if base_url.endswith("/v1") else base_url
        return OllamaModelClient(
            model=model_id,
            host=host,
            temperature=temperature,
            top_p=0.95,
            timeout=timeout,
            num_ctx=entry.get("context_window"),
        )

    fmt = api_format if api_format in {"chat_completions", "responses"} else "chat_completions"
    chat_opts = resolve_thinking_chat_options(entry, endpoint)
    native_pref = entry.get("tool_preference")
    native_flag = None if native_pref in {None, "auto", "native"} else False

    client = OpenAICompatibleModelClient(
        model=model_id,
        base_url=base_url,
        api_key=api_key,
        temperature=temperature,
        timeout=timeout,
        api_format=fmt,
        chat_options=chat_opts,
        native_tools=native_flag,
    )
    if is_loopback_url(base_url) or endpoint.get("deployment_location") in {"local", "public_test_remote"}:
        client.network_route = "direct"
    # Attach non-secret provenance attributes for observability
    client.registry_id = entry.get("registry_id")
    client.endpoint_id = endpoint.get("endpoint_id")
    client.deployment_digest = entry.get("deployment_digest")
    client.auth_mode = auth_mode
    return client


def default_models_json_path() -> Path:
    override = os.environ.get("GOALTREE_MODELS_PATH", "").strip()
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "GoalTree" / "models.json"


class ModelRegistryStore:
    """Thread-safe, atomic, versioned multi-model pool persisted alongside legacy fields."""

    MAX_REVISIONS = 15

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_models_json_path()
        self.recovery_notice: str | None = None
        self.data = self._load_or_init()

    def _fresh_state(self) -> dict[str, Any]:
        endpoints, models = build_builtin_presets()
        return {
            "schema_version": POOL_SCHEMA_VERSION,
            "endpoints": endpoints,
            "models": models,
            "role_bindings": {
                "main": "ds-flash",
                "teacher": None,  # None keeps follow-main behavior unless explicitly pinned
                "student": "qwen35-4b",
                "reviewer": None,
            },
            "routing": {
                "strategy": "balanced",
                "require_independent_reviewer": False,
            },
            "revisions": [],
            "updated_at": _utc_now_iso(),
        }

    def _ensure_builtin_presets(self, state: dict[str, Any]) -> None:
        def_eps, def_mods = build_builtin_presets()
        eps = state.setdefault("endpoints", {})
        mods = state.setdefault("models", {})
        for eid, ep in def_eps.items():
            if eid not in eps:
                eps[eid] = ep
        for mid, md in def_mods.items():
            if mid not in mods:
                mods[mid] = md

    def _load_or_init(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._fresh_state()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Corrupt configuration: preserve backup and recover cleanly without crashing
            backup = self.path.with_name(f"{self.path.stem}.corrupt-{int(time.time())}.json")
            try:
                if self.path.is_file():
                    backup.write_bytes(self.path.read_bytes())
            except OSError:
                pass
            self.recovery_notice = f"recovered_from_corrupt_config:{exc}"
            return self._fresh_state()

        if not isinstance(raw, dict):
            self.recovery_notice = "recovered_from_non_dict_config"
            return self._fresh_state()

        if raw.get("schema_version") == POOL_SCHEMA_VERSION and isinstance(raw.get("models"), dict) and isinstance(raw.get("endpoints"), dict):
            state = copy.deepcopy(raw)
            self._ensure_builtin_presets(state)
            state.setdefault("role_bindings", {"main": "ds-flash", "teacher": None, "student": "qwen35-4b", "reviewer": None})
            state.setdefault("routing", {"strategy": "balanced", "require_independent_reviewer": False})
            state.setdefault("revisions", [])
            return state

        # Legacy format detected -> migrate idempotently in memory
        state = self._fresh_state()
        self.migrate_legacy_dict(raw, state=state)
        return state

    def save(self, *, record_revision: bool = False, note: str = "") -> None:
        if record_revision and self.path.exists():
            try:
                prev_raw = json.loads(self.path.read_text(encoding="utf-8"))
                snap = copy.deepcopy(prev_raw)
                snap.pop("revisions", None)
                revs = list(self.data.get("revisions") or [])
                revs.append({
                    "revision_id": f"rev_{uuid.uuid4().hex[:8]}",
                    "saved_at": _utc_now_iso(),
                    "note": note,
                    "snapshot": snap,
                })
                self.data["revisions"] = revs[-self.MAX_REVISIONS :]
            except Exception:
                pass

        self.data["updated_at"] = _utc_now_iso()
        # Synchronize legacy compatibility top-level keys (`main`, `teacher`, `student`)
        # so any older reader inspecting models.json still works smoothly.
        legacy_mirror = self.build_legacy_mirror()
        disk_doc = copy.deepcopy(self.data)
        disk_doc.update(legacy_mirror)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, disk_doc)

    def reload(self) -> dict[str, Any]:
        self.data = self._load_or_init()
        return self.data

    def _snapshot_for_revision(self) -> dict[str, Any]:
        snap = copy.deepcopy(self.data)
        snap.pop("revisions", None)
        for k in ("main", "teacher", "student"):
            snap.pop(k, None)
        return snap

    def _push_revision(self, note: str) -> None:
        revs = list(self.data.get("revisions") or [])
        revs.append({
            "revision_id": f"rev_{uuid.uuid4().hex[:8]}",
            "saved_at": _utc_now_iso(),
            "note": note,
            "snapshot": self._snapshot_for_revision(),
        })
        self.data["revisions"] = revs[-self.MAX_REVISIONS :]

    def rollback(self, revision_id: str | None = None) -> dict[str, Any]:
        revs = list(self.data.get("revisions") or [])
        if not revs:
            raise ValueError("没有可回滚的历史版本。")
        if revision_id:
            idx = next((i for i, r in enumerate(revs) if r.get("revision_id") == revision_id), -1)
            if idx < 0:
                raise ValueError(f"未找到修订版本 {revision_id}。")
            chosen = revs[idx]
            remaining_revs = revs[:idx]
        else:
            chosen = revs[-1]
            remaining_revs = revs[:-1]
        restored = copy.deepcopy(chosen["snapshot"])
        restored["revisions"] = remaining_revs
        self._ensure_builtin_presets(restored)
        self.data = restored
        self.save(record_revision=False)
        return self.public_view()

    def build_legacy_mirror(self) -> dict[str, Any]:
        """Build compatible main/teacher/student dicts without touching added pool models."""
        rb = self.data.get("role_bindings") or {}
        main_id = rb.get("main")
        teacher_id = rb.get("teacher") or main_id
        student_id = rb.get("student")

        def _role_block(rid: str | None, *, default_model: str, is_main: bool = False) -> dict[str, Any]:
            m = self.data["models"].get(rid or "") if rid else None
            ep = self.data["endpoints"].get(m["endpoint_id"]) if m else None
            blk = {
                "model": (m.get("model_id") if m else "") or default_model,
                "base_url": (ep.get("base_url") if ep else "") or "",
                "api_key": "" if (ep and ep.get("auth_mode") == "none") else ((ep.get("api_key") if ep else "") or ""),
            }
            if ep and (ep.get("api_key_env") or ep.get("key_ref")):
                blk["key_ref"] = ep.get("api_key_env") or ep.get("key_ref")
            if is_main:
                blk["provider"] = "anthropic" if (ep and ep.get("provider_type") == "anthropic") else ("deepseek" if "deepseek" in blk["base_url"] else "openai")
                blk["api_format"] = (ep.get("api_format") if ep else None) or "chat_completions"
                if blk["api_format"] not in {"chat_completions", "responses"}:
                    blk["api_format"] = "chat_completions"
            return blk

        return {
            "main": _role_block(main_id, default_model="deepseek-v4-1-flash-261017", is_main=True),
            "teacher": _role_block(teacher_id, default_model="deepseek-v4-1-flash-261017"),
            "student": _role_block(student_id, default_model="Qwen/Qwen3.5-4B"),
        }

    def _find_or_create_endpoint(
        self,
        *,
        base_url: str,
        provider_type: str,
        api_format: str,
        auth_mode: str,
        api_key: str,
        deployment_location: str,
        public_probe_only: bool,
        preferred_id: str | None = None,
        key_ref: str = "",
    ) -> str:
        norm_url = _normalize_url(base_url)
        validate_endpoint_url(
            norm_url,
            auth_mode=auth_mode,
            public_probe_only=public_probe_only,
            api_key_present=bool(api_key),
        )
        eps = self.data["endpoints"]

        # Reuse exact matching endpoint if preferred_id matches URL identity
        if preferred_id and preferred_id in eps:
            cur = eps[preferred_id]
            cur_url = _normalize_url(cur.get("base_url") or "")
            if cur_url == norm_url:
                cur["provider_type"] = provider_type
                cur["api_format"] = api_format
                cur["auth_mode"] = auth_mode
                cur["deployment_location"] = deployment_location
                cur["public_probe_only"] = public_probe_only
                if auth_mode == "none":
                    cur["api_key"] = ""
                    cur["key_ref"] = ""
                else:
                    if api_key:
                        cur["api_key"] = api_key
                    if key_ref:
                        cur["api_key_env"] = key_ref
                    elif "api_key_env" in cur:
                        cur.pop("api_key_env", None)
                return preferred_id
            # URL changed -> NEVER inherit old endpoint's key when creating/re-binding!

        # Check if any existing endpoint has exact same (base_url, auth_mode, provider_type, api_format)
        for eid, cur in eps.items():
            if (
                _normalize_url(cur.get("base_url") or "") == norm_url
                and cur.get("auth_mode") == auth_mode
                and cur.get("provider_type") == provider_type
                and cur.get("api_format") == api_format
                and bool(cur.get("public_probe_only")) == bool(public_probe_only)
            ):
                if auth_mode != "none" and api_key:
                    cur["api_key"] = api_key
                if auth_mode != "none" and key_ref:
                    cur["api_key_env"] = key_ref
                return eid

        new_eid = f"ep_{hashlib.sha256(f'{norm_url}|{auth_mode}|{uuid.uuid4().hex[:6]}'.encode()).hexdigest()[:10]}"
        eps[new_eid] = {
            "endpoint_id": new_eid,
            "label": endpoint_origin(norm_url) or "Custom Endpoint",
            "provider_type": provider_type,
            "api_format": api_format,
            "base_url": norm_url,
            "auth_mode": auth_mode,
            "api_key": "" if auth_mode == "none" else api_key,
            "api_key_env": "" if auth_mode == "none" else key_ref,
            "deployment_location": deployment_location,
            "public_probe_only": public_probe_only,
        }
        return new_eid

    def upsert_model(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Add or edit any compatible model configuration cleanly (returns sanitized entry)."""
        if not isinstance(payload, dict):
            raise ValueError("模型配置必须是 JSON 对象。")
        self._push_revision(f"upsert:{payload.get('registry_id') or payload.get('display_name') or 'new'}")

        raw_id = _clean_str(payload.get("registry_id"), 64)
        if raw_id:
            if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_id):
                raise ValueError("registry_id 仅允许字母、数字、点、下划线和连字符。")
            rid = raw_id
        else:
            slug_base = re.sub(r"[^a-z0-9-]+", "-", _clean_str(payload.get("display_name") or payload.get("model_id"), 48).lower()).strip("-") or "custom"
            rid = f"{slug_base}-{uuid.uuid4().hex[:6]}"
            while rid in self.data["models"]:
                rid = f"{slug_base}-{uuid.uuid4().hex[:6]}"

        existing = self.data["models"].get(rid)
        old_ep = self.data["endpoints"].get(existing["endpoint_id"]) if existing else None

        display_name = _clean_str(payload.get("display_name"), 120) or (existing.get("display_name") if existing else "") or _clean_str(payload.get("model_id"), 120) or rid
        model_id = _clean_str(payload.get("model_id"), 300) if "model_id" in payload else (existing.get("model_id") if existing else "")
        enabled = bool(payload["enabled"]) if "enabled" in payload else (existing.get("enabled", True) if existing else True)

        provider_type = _clean_str(payload.get("provider_type"), 40) or (old_ep.get("provider_type") if old_ep else "openai_compatible")
        if provider_type not in VALID_PROVIDER_TYPES:
            raise ValueError(f"不支持的接口类型：{provider_type}")
        api_format = _clean_str(payload.get("api_format"), 40) or (old_ep.get("api_format") if old_ep else "chat_completions")
        if api_format not in VALID_API_FORMATS:
            raise ValueError(f"不支持的协议格式：{api_format}")
        auth_mode = _clean_str(payload.get("auth_mode"), 20) or (old_ep.get("auth_mode") if old_ep else "bearer")
        if auth_mode not in VALID_AUTH_MODES:
            raise ValueError(f"不支持的认证方式：{auth_mode}")

        base_url = _normalize_url(_clean_str(payload.get("base_url"), 2000) if "base_url" in payload else (old_ep.get("base_url") if old_ep else ""))
        old_url = _normalize_url(old_ep.get("base_url") or "") if old_ep else ""
        url_changed = (base_url != old_url)
        clear_key = bool(payload.get("clear_api_key", False))
        new_key = _clean_str(payload.get("api_key"), 500)
        new_key_ref = _clean_key_ref(payload.get("key_ref") or payload.get("api_key_env") or "")

        if auth_mode == "none" or clear_key:
            eff_key = ""
            eff_key_ref = ""
        elif new_key:
            eff_key = new_key
            eff_key_ref = new_key_ref or (str(old_ep.get("api_key_env") or "") if (not url_changed and old_ep is not None) else "")
        elif new_key_ref:
            eff_key = ""
            eff_key_ref = new_key_ref
        elif (not url_changed) and old_ep is not None:
            # Keep existing key/key-ref ONLY when endpoint identity (base_url) did not change
            eff_key = str(old_ep.get("api_key") or "")
            eff_key_ref = str(old_ep.get("api_key_env") or "")
        else:
            # Changing base_url without supplying a new key/ref MUST NOT copy old endpoint's credential
            eff_key = ""
            eff_key_ref = ""

        public_probe_only = bool(payload["public_probe_only"]) if "public_probe_only" in payload else (old_ep.get("public_probe_only", False) if old_ep else False)
        dep_loc = _clean_str(payload.get("deployment_location"), 40) or (
            "local" if is_loopback_url(base_url) else (old_ep.get("deployment_location") if (old_ep and not url_changed) else "cloud")
        )
        if dep_loc not in VALID_DEPLOY_LOCATIONS:
            raise ValueError(f"无效的部署位置：{dep_loc}")

        # Validate & create/update endpoint
        # Note: if shared preset endpoint has changed URL specifically for this model, allocate new endpoint so siblings are untouched.
        shared_count = sum(1 for m in self.data["models"].values() if m.get("endpoint_id") == (existing.get("endpoint_id") if existing else None))
        pref_eid = existing.get("endpoint_id") if (existing and shared_count <= 1 and not url_changed) else (
            existing.get("endpoint_id") if (existing and url_changed is False and (not eff_key or eff_key == (old_ep or {}).get("api_key"))) else None
        )
        # If editing clear_api_key or updating key cleanly on a shared endpoint where URL is same, allow updating shared endpoint unless requested separate
        if existing and not url_changed:
            pref_eid = existing.get("endpoint_id")
        eid = self._find_or_create_endpoint(
            base_url=base_url,
            provider_type=provider_type,
            api_format=api_format,
            auth_mode=auth_mode,
            api_key=eff_key,
            deployment_location=dep_loc,
            public_probe_only=public_probe_only,
            preferred_id=pref_eid,
            key_ref=eff_key_ref,
        )
        # Handle explicit clear_api_key on reused endpoint
        if clear_key and eid in self.data["endpoints"]:
            self.data["endpoints"][eid]["api_key"] = ""
            self.data["endpoints"][eid]["api_key_env"] = ""

        roles = payload.get("allowed_roles")
        if roles is not None:
            if not isinstance(roles, list) or not roles or any(r not in VALID_ROLES for r in roles):
                raise ValueError(f"allowed_roles 必须为 {VALID_ROLES} 的非空子集。")
            allowed_roles = list(dict.fromkeys(roles))
        else:
            allowed_roles = list(existing.get("allowed_roles") or ["main", "teacher", "student", "reviewer"]) if existing else ["main", "teacher", "student", "reviewer"]

        priv_scope = _clean_str(payload.get("privacy_scope"), 20) or (existing.get("privacy_scope") if existing else ("public" if public_probe_only else "general"))
        if priv_scope not in VALID_PRIVACY_SCOPES:
            raise ValueError(f"无效 privacy_scope: {priv_scope}")
        if public_probe_only:
            priv_scope = "public"

        tp_in = payload.get("thinking_policy")
        if isinstance(tp_in, dict):
            t_mode = _clean_str(tp_in.get("mode"), 20) or "off"
            t_style = _clean_str(tp_in.get("wire_style"), 32) or "auto"
            if t_mode not in VALID_THINKING_MODES or t_style not in VALID_THINKING_WIRE_STYLES:
                raise ValueError("无效 thinking_policy 配置。")
            thinking_policy = {"mode": t_mode, "wire_style": t_style}
        else:
            thinking_policy = dict(existing.get("thinking_policy") or {"mode": "off", "wire_style": "auto"}) if existing else {"mode": "off", "wire_style": "auto"}

        pricing = _normalize_pricing(payload["pricing"]) if "pricing" in payload else (copy.deepcopy(existing.get("pricing") or default_pricing()) if existing else default_pricing())

        def _opt_num(key: str) -> float | None:
            if key not in payload:
                return existing.get(key) if existing else None
            val = payload[key]
            if val is None or val == "":
                return None
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
                raise ValueError(f"{key} 必须为正数或 null。")
            return float(val)

        ctx_win = payload.get("context_window") if "context_window" in payload else (existing.get("context_window") if existing else None)
        if ctx_win is not None and ctx_win != "":
            if isinstance(ctx_win, bool) or not isinstance(ctx_win, int) or ctx_win <= 0:
                raise ValueError("context_window 必须为正整数或 null。")
        else:
            ctx_win = None if "context_window" in payload else (existing.get("context_window") if existing else None)

        new_entry = {
            "registry_id": rid,
            "display_name": display_name,
            "endpoint_id": eid,
            "model_id": model_id,
            "enabled": enabled,
            "preset": bool(existing.get("preset", False)) if existing else False,
            "deployment_digest": payload.get("deployment_digest") if "deployment_digest" in payload else (None if url_changed or (existing and model_id != existing.get("model_id")) else (existing.get("deployment_digest") if existing else None)),
            "deployment_fingerprint": None,
            "allowed_roles": allowed_roles,
            "privacy_scope": priv_scope,
            "context_window": ctx_win,
            "total_params_b": _opt_num("total_params_b"),
            "active_params_b": _opt_num("active_params_b"),
            "pricing": pricing,
            "thinking_policy": thinking_policy,
            "tool_preference": _clean_str(payload.get("tool_preference"), 24) or (existing.get("tool_preference") if existing else "native"),
            "probe_state": copy.deepcopy(existing.get("probe_state") or _default_probe_state("unverified")) if existing else _default_probe_state("unverified"),
            "notes": _clean_str(payload.get("notes"), 500) if "notes" in payload else (existing.get("notes") if existing else ""),
        }

        # Reset probe validity cleanly if identity-defining config changed
        new_fp = compute_model_config_fingerprint(new_entry, self.data["endpoints"][eid])
        old_fp = (existing or {}).get("probe_state", {}).get("fingerprint")
        configured, _ = is_entry_configured(new_entry, self.data["endpoints"][eid])
        if not configured:
            new_entry["probe_state"]["status"] = "unconfigured"
            new_entry["probe_state"]["fingerprint"] = None
        elif old_fp and old_fp != new_fp:
            if new_entry["probe_state"].get("last_probe"):
                new_entry["probe_state"]["historical_records"] = [
                    *list(new_entry["probe_state"].get("historical_records") or [])[-9:],
                    {"archived_at": _utc_now_iso(), "reason": "config_changed", "probe": new_entry["probe_state"].get("last_probe")},
                ]
            new_entry["probe_state"]["status"] = "stale"
            new_entry["probe_state"]["fingerprint"] = None
        elif new_entry["probe_state"].get("status") == "unconfigured":
            new_entry["probe_state"]["status"] = "unverified"
        new_entry["deployment_fingerprint"] = new_fp

        self.data["models"][rid] = new_entry
        self.save(record_revision=False)
        return sanitize_model_public(new_entry, self.data["endpoints"][eid])

    def delete_model(self, registry_id: str) -> dict[str, Any]:
        rid = _clean_str(registry_id, 64)
        entry = self.data["models"].get(rid)
        if not entry:
            raise ValueError(f"模型 {rid} 不存在。")
        if entry.get("preset"):
            raise ValueError("内置预设不可删除，请改用禁用（enabled=false）。")
        rb = self.data.get("role_bindings") or {}
        refs = [role for role in VALID_ROLES if rb.get(role) == rid]
        if refs:
            raise ValueError(f"模型 {rid} 当前正绑定于角色 {', '.join(refs)}，请先切换角色绑定后再删除。")
        self._push_revision(f"delete:{rid}")
        del self.data["models"][rid]
        self.save(record_revision=False)
        return {"deleted": rid, "ok": True}

    def set_roles(
        self,
        *,
        role_bindings: dict[str, str | None] | None = None,
        routing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._push_revision("set_roles")
        rb = dict(self.data.get("role_bindings") or {})
        if isinstance(role_bindings, dict):
            for role in VALID_ROLES:
                if role not in role_bindings:
                    continue
                val = role_bindings[role]
                if val is None or val == "":
                    if role == "main":
                        raise ValueError("Main 角色必须绑定模型。")
                    rb[role] = None
                    continue
                if val not in self.data["models"]:
                    raise ValueError(f"角色 {role} 引用的模型 {val} 不存在。")
                rb[role] = val
        rt = dict(self.data.get("routing") or {"strategy": "balanced", "require_independent_reviewer": False})
        if isinstance(routing, dict):
            if "strategy" in routing:
                st = str(routing["strategy"] or "").strip()
                if st not in VALID_STRATEGIES:
                    raise ValueError(f"不支持的路由策略：{st}")
                rt["strategy"] = st
            if "require_independent_reviewer" in routing:
                rt["require_independent_reviewer"] = bool(routing["require_independent_reviewer"])
        self.data["role_bindings"] = rb
        self.data["routing"] = rt
        self.save(record_revision=False)
        return self.public_view()

    def migrate_legacy_dict(self, raw: dict[str, Any], *, state: dict[str, Any] | None = None) -> bool:
        """Idempotently import legacy {main, teacher, student} structure without duplicating models."""
        target = state if state is not None else self.data
        changed = False

        def _upsert_into_target(slot_name: str, blk: dict[str, Any], default_rid: str, allowed: list[str]) -> str | None:
            nonlocal changed
            model_name = str(blk.get("model") or "").strip()
            base_url = _normalize_url(str(blk.get("base_url") or ""))
            api_key = str(blk.get("api_key") or "").strip()
            provider = str(blk.get("provider") or "openai").strip().lower()
            api_format = str(blk.get("api_format") or "chat_completions").strip()
            if not model_name and not base_url:
                return None

            # Match existing entry by (model_id + base_url) first -> idempotent on repeated imports!
            for rid, m in target["models"].items():
                ep = target["endpoints"].get(m.get("endpoint_id") or "")
                if m.get("model_id") == model_name and ep and _normalize_url(ep.get("base_url") or "") == base_url:
                    if api_key and ep.get("auth_mode", "bearer") == "bearer" and not ep.get("api_key"):
                        ep["api_key"] = api_key
                        changed = True
                    return rid

            # If default_rid exists and shares base_url or is unconfigured, update it instead of creating dup
            if default_rid in target["models"]:
                m = target["models"][default_rid]
                ep = target["endpoints"].get(m.get("endpoint_id") or "")
                ep_url = _normalize_url(ep.get("base_url") or "") if ep else ""
                if (not m.get("model_id") or m.get("model_id") == model_name) and (not ep_url or ep_url == base_url):
                    if model_name:
                        m["model_id"] = model_name
                    if ep is not None:
                        if base_url:
                            ep["base_url"] = base_url
                        if api_key and ep.get("auth_mode") != "none":
                            ep["api_key"] = api_key
                    changed = True
                    return default_rid

            # Create new imported endpoint + model
            ptype = "anthropic" if provider == "anthropic" else "openai_compatible"
            pub_only = (
                urlsplit(base_url).scheme == "http"
                and (urlsplit(base_url).hostname or "").lower() in PUBLIC_TEST_ALLOWED_HOSTS
                and urlsplit(base_url).port in PUBLIC_TEST_ALLOWED_PORTS
                and not api_key
            )
            auth_mode = "none" if pub_only else "bearer"
            validate_endpoint_url(base_url, auth_mode=auth_mode, public_probe_only=pub_only, api_key_present=bool(api_key))
            eid = f"ep_legacy_{slot_name}_{hashlib.sha256(base_url.encode()).hexdigest()[:6]}"
            target["endpoints"][eid] = {
                "endpoint_id": eid,
                "label": f"Migrated {slot_name}",
                "provider_type": ptype,
                "api_format": api_format if api_format in VALID_API_FORMATS else "chat_completions",
                "base_url": base_url,
                "auth_mode": auth_mode,
                "api_key": api_key,
                "deployment_location": "public_test_remote" if pub_only else ("local" if is_loopback_url(base_url) else "cloud"),
                "public_probe_only": pub_only,
            }
            new_rid = f"migrated-{slot_name}-{hashlib.sha256(f'{model_name}|{base_url}'.encode()).hexdigest()[:6]}"
            target["models"][new_rid] = {
                "registry_id": new_rid,
                "display_name": model_name or new_rid,
                "endpoint_id": eid,
                "model_id": model_name,
                "enabled": True,
                "preset": False,
                "deployment_digest": None,
                "deployment_fingerprint": None,
                "allowed_roles": list(allowed),
                "privacy_scope": "public" if pub_only else "general",
                "context_window": None,
                "total_params_b": None,
                "active_params_b": None,
                "pricing": default_pricing(),
                "thinking_policy": {"mode": "off", "wire_style": "auto"},
                "tool_preference": "native",
                "probe_state": _default_probe_state("unverified" if (model_name and base_url and (api_key or auth_mode == "none")) else "unconfigured"),
                "notes": f"Migrated from legacy {slot_name} config.",
            }
            changed = True
            return new_rid

        if isinstance(raw.get("main"), dict):
            mid = _upsert_into_target("main", raw["main"], "ds-flash", ["main", "teacher", "reviewer"])
            if mid:
                target["role_bindings"]["main"] = mid
        if isinstance(raw.get("teacher"), dict):
            tid = _upsert_into_target("teacher", raw["teacher"], "ds-flash", ["main", "teacher", "reviewer"])
            if tid and tid != target["role_bindings"].get("main"):
                target["role_bindings"]["teacher"] = tid
        if isinstance(raw.get("student"), dict):
            sid = _upsert_into_target("student", raw["student"], "qwen35-4b", ["student"])
            if sid:
                target["role_bindings"]["student"] = sid
        return changed

    def get_model_and_endpoint(self, registry_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        entry = self.data["models"].get(registry_id)
        if not entry:
            raise KeyError(f"Unknown registry_id: {registry_id}")
        ep = self.data["endpoints"].get(entry.get("endpoint_id") or "")
        return entry, ep

    def public_view(self) -> dict[str, Any]:
        """Sanitized snapshot suitable for UI/API responses: NEVER leaks API keys or fragments."""
        eps = {eid: sanitize_endpoint_public(ep) for eid, ep in self.data["endpoints"].items()}
        models_list = [
            sanitize_model_public(m, self.data["endpoints"].get(m.get("endpoint_id") or ""))
            for m in self.data["models"].values()
        ]
        revs = [
            {"revision_id": r.get("revision_id"), "saved_at": r.get("saved_at"), "note": r.get("note", "")}
            for r in (self.data.get("revisions") or [])
        ]
        return {
            "schema_version": self.data.get("schema_version", POOL_SCHEMA_VERSION),
            "endpoints": eps,
            "models": models_list,
            "models_by_id": {m["registry_id"]: m for m in models_list},
            "role_bindings": copy.deepcopy(self.data.get("role_bindings") or {}),
            "routing": copy.deepcopy(self.data.get("routing") or {}),
            "revisions": revs,
            "recovery_notice": self.recovery_notice,
            "updated_at": self.data.get("updated_at"),
        }
