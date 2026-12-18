"""M4.2 Explicit protocol probes, native tool round-trip verification & synthetic fast calibration."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

from .model_registry import (
    compute_model_config_fingerprint,
    is_entry_configured,
    is_loopback_url,
    resolve_thinking_chat_options,
)
from .providers.clients import _normalize_versioned_base_url

JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _extract_json_obj(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    m = JSON_FENCE.search(s)
    if m:
        s = m.group(1).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m2 = re.search(r"\{.*\}", s, re.DOTALL)
        if m2:
            try:
                obj = json.loads(m2.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _build_opener(base_url: str, endpoint: dict[str, Any]):
    if is_loopback_url(base_url) or endpoint.get("deployment_location") in {"local", "public_test_remote"}:
        return urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    return urllib.request.urlopen


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("probe_cancelled_by_user")


def _http_probe_json(
    url: str,
    endpoint: dict[str, Any],
    *,
    body: dict[str, Any] | None = None,
    timeout: int = 30,
    max_retries: int = 1,
    cancel_event: threading.Event | None = None,
) -> tuple[int, Any, list[dict[str, Any]]]:
    base_url = str(endpoint.get("base_url") or "").strip()
    auth_mode = endpoint.get("auth_mode", "bearer")
    api_key = str(endpoint.get("api_key") or "").strip()
    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "goaltree-probe/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if auth_mode != "none" and api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    opener = _build_opener(base_url, endpoint)
    attempt_errors: list[dict[str, Any]] = []

    for att in range(max_retries + 1):
        _check_cancelled(cancel_event)
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with opener(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw), attempt_errors
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:260]
            except Exception:
                pass
            attempt_errors.append({"attempt": att + 1, "http_status": exc.code, "detail": err_body[:160]})
            if exc.code in {408, 429, 500, 502, 503, 504} and att < max_retries:
                time.sleep(min(2.0, 0.4 * (att + 1)))
                continue
            raise RuntimeError(f"HTTP_{exc.code}:{err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            attempt_errors.append({"attempt": att + 1, "error": type(exc).__name__, "detail": str(exc)[:160]})
            if att < max_retries:
                time.sleep(min(2.0, 0.4 * (att + 1)))
                continue
            raise TimeoutError(f"TRANSPORT_{type(exc).__name__}:{exc}") from exc

    raise RuntimeError("unreachable_probe_retry_exit")


def _http_probe_stream(
    url: str,
    endpoint: dict[str, Any],
    *,
    body: dict[str, Any],
    timeout: int = 20,
    cancel_event: threading.Event | None = None,
) -> bool:
    _check_cancelled(cancel_event)
    base_url = str(endpoint.get("base_url") or "").strip()
    auth_mode = endpoint.get("auth_mode", "bearer")
    api_key = str(endpoint.get("api_key") or "").strip()
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream", "User-Agent": "goaltree-probe/1.0"}
    if auth_mode != "none" and api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    opener = _build_opener(base_url, endpoint)
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    with opener(req, timeout=timeout) as resp:
        chunk = resp.read(2048).decode("utf-8", errors="replace")
        return ("data:" in chunk) or ("choices" in chunk) or ("output" in chunk)


def _fetch_ollama_digest(endpoint: dict[str, Any], model_id: str, timeout: int = 10) -> str | None:
    base_url = str(endpoint.get("base_url") or "").strip()
    parts = urlsplit(base_url)
    if endpoint.get("provider_type") != "ollama" and parts.port != 11434:
        return None
    root_url = f"{parts.scheme}://{parts.netloc}"
    try:
        _, tags, _ = _http_probe_json(f"{root_url}/api/tags", endpoint, body=None, timeout=timeout, max_retries=0)
        for m in tags.get("models") or []:
            if m.get("name") == model_id and m.get("digest"):
                return str(m["digest"])
    except Exception:
        return None
    return None


_SYNTHETIC_ADD_TOOL = [{
    "type": "function",
    "function": {
        "name": "add_numbers",
        "description": "Compute exact sum a + b for synthetic probe verification.",
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
}]


def probe_registration(
    entry: dict[str, Any],
    endpoint: dict[str, Any] | None,
    *,
    timeout: int = 30,
    max_retries: int = 1,
    cancel_event: threading.Event | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run bounded non-sensitive protocol & capability probe using synthetic prompts only."""
    t_start = time.perf_counter()
    configured, missing = is_entry_configured(entry, endpoint)
    if not configured or endpoint is None:
        return {
            "status": "blocked" if missing else "unconfigured",
            "reason": f"missing_configuration:{','.join(missing)}",
            "requested_model": entry.get("model_id") or "",
            "response_model": None,
            "identity_status": "unknown",
            "deployment_digest": entry.get("deployment_digest"),
            "version_verifiable": False,
            "protocol": endpoint.get("api_format") if endpoint else "unknown",
            "strict_json": "unknown",
            "structured_output": "unknown",
            "native_tools": "unknown",
            "thinking": "unknown",
            "streaming": "unknown",
            "usage_available": False,
            "token_usage": {"input_tokens": 0, "output_tokens": 0},
            "duration_ms": 0,
            "evidence_source": "config_check",
            "checked_at": _utc_now_iso(),
            "fingerprint": None,
        }

    # Check cached probe for identical config fingerprint
    cur_fp = compute_model_config_fingerprint(entry, endpoint)
    pstate = entry.get("probe_state") or {}
    if not force and pstate.get("fingerprint") == cur_fp and pstate.get("status") in {"verified", "unsupported"} and isinstance(pstate.get("last_probe"), dict):
        cached = copy.deepcopy(pstate["last_probe"])
        cached["from_cache"] = True
        return cached

    base_url = _normalize_versioned_base_url(endpoint["base_url"])
    model_id = str(entry["model_id"])
    api_format = endpoint.get("api_format", "chat_completions")
    chat_url = f"{base_url}/chat/completions" if api_format == "chat_completions" else f"{base_url}/responses"
    thinking_opts = resolve_thinking_chat_options(entry, endpoint)

    total_in = 0
    total_out = 0
    usage_seen = False

    def _acc_usage(api_doc: dict[str, Any]) -> None:
        nonlocal total_in, total_out, usage_seen
        u = api_doc.get("usage") or {}
        pi = u.get("prompt_tokens", u.get("input_tokens"))
        po = u.get("completion_tokens", u.get("output_tokens"))
        if type(pi) is int and type(po) is int:
            usage_seen = True
            total_in += pi
            total_out += po

    # 1. Optional GET /v1/models (graceful fallback if unavailable)
    models_listed: bool | None = None
    try:
        _, mdoc, _ = _http_probe_json(f"{base_url}/models", endpoint, timeout=min(15, timeout), max_retries=0, cancel_event=cancel_event)
        ids = [m.get("id") for m in (mdoc.get("data") or []) if isinstance(m, dict) and m.get("id")]
        models_listed = model_id in ids if ids else None
    except InterruptedError:
        return {"status": "cancelled", "reason": "probe_cancelled_by_user", "checked_at": _utc_now_iso(), "fingerprint": None}
    except Exception:
        models_listed = None

    # 2. Deployment digest (read-only Ollama metadata when applicable)
    digest = _fetch_ollama_digest(endpoint, model_id, timeout=min(10, timeout))
    version_verifiable = digest is not None

    # 3. Connectivity + Thinking + Strict JSON probe
    json_payload: dict[str, Any] = {
        "model": model_id,
        "temperature": 0,
        "max_tokens": 128,
        "messages": [{"role": "user", "content": 'Compute 12 + 30. Return ONLY JSON: {"sum": 42}.'}],
        **thinking_opts,
    }
    if api_format == "responses":
        json_payload = {
            "model": model_id,
            "temperature": 0,
            "max_output_tokens": 128,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": 'Compute 12 + 30. Return ONLY JSON: {"sum": 42}.'}]}],
        }

    try:
        _, j_resp, _ = _http_probe_json(chat_url, endpoint, body=json_payload, timeout=timeout, max_retries=max_retries, cancel_event=cancel_event)
    except InterruptedError:
        return {"status": "cancelled", "reason": "probe_cancelled_by_user", "checked_at": _utc_now_iso(), "fingerprint": None}
    except Exception as exc:
        msg = str(exc)
        st = "blocked" if ("HTTP_401" in msg or "HTTP_403" in msg or "TRANSPORT_" in msg or "HTTP_429" in msg) else "unsupported"
        return {
            "status": st,
            "reason": msg[:220],
            "requested_model": model_id,
            "response_model": None,
            "identity_status": "unknown",
            "models_endpoint_listed": models_listed,
            "deployment_digest": digest,
            "version_verifiable": version_verifiable,
            "protocol": api_format,
            "strict_json": "unknown",
            "structured_output": "unknown",
            "native_tools": "unknown",
            "thinking": "unknown",
            "streaming": "unknown",
            "usage_available": False,
            "token_usage": {"input_tokens": 0, "output_tokens": 0},
            "duration_ms": round((time.perf_counter() - t_start) * 1000),
            "evidence_source": "live_probe_error",
            "checked_at": _utc_now_iso(),
            "fingerprint": None,
        }

    _acc_usage(j_resp)
    resp_model = j_resp.get("model") or None
    identity_status = "unknown" if not resp_model else (
        "verified" if str(resp_model).strip() == str(model_id).strip() else "mismatch"
    )
    if identity_status == "mismatch":
        return {
            "status": "blocked",
            "reason": f"response_model_mismatch:requested={model_id}:response={resp_model}",
            "requested_model": model_id,
            "response_model": resp_model,
            "identity_status": "mismatch",
            "models_endpoint_listed": models_listed,
            "deployment_digest": digest,
            "version_verifiable": version_verifiable,
            "protocol": api_format,
            "strict_json": "unknown",
            "structured_output": "unknown",
            "native_tools": "unknown",
            "thinking": "unknown",
            "streaming": "unknown",
            "usage_available": usage_seen,
            "token_usage": {"input_tokens": total_in, "output_tokens": total_out},
            "duration_ms": round((time.perf_counter() - t_start) * 1000),
            "evidence_source": "live_probe_identity_mismatch",
            "checked_at": _utc_now_iso(),
            "fingerprint": None,
        }
    c0 = (j_resp.get("choices") or [{}])[0]
    m0 = c0.get("message") or {}
    content0 = m0.get("content") or j_resp.get("output_text") or ""
    reasoning_chars = len(m0.get("reasoning_content") or m0.get("reasoning") or "")
    has_think_tag = "<think>" in str(content0)
    parsed_j = _extract_json_obj(str(content0))
    strict_json_st = "verified" if (isinstance(parsed_j, dict) and parsed_j.get("sum") == 42) else "unsupported"

    tp_mode = (entry.get("thinking_policy") or {}).get("mode", "off")
    if tp_mode == "off":
        if thinking_opts:
            thinking_st = "verified" if (reasoning_chars == 0 and not has_think_tag) else "unsupported"
        else:
            thinking_st = "verified" if (reasoning_chars == 0 and not has_think_tag) else "unknown"
    else:
        thinking_st = "unknown"

    # 4. Structured output (`response_format={"type":"json_object"}`) probe
    struct_st = "unknown"
    if api_format == "chat_completions":
        try:
            rf_payload = {**json_payload, "response_format": {"type": "json_object"}}
            _, rf_resp, _ = _http_probe_json(chat_url, endpoint, body=rf_payload, timeout=timeout, max_retries=0, cancel_event=cancel_event)
            _acc_usage(rf_resp)
            rc = ((rf_resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            pj2 = _extract_json_obj(str(rc))
            struct_st = "verified" if isinstance(pj2, dict) else "unsupported"
        except InterruptedError:
            return {"status": "cancelled", "reason": "probe_cancelled_by_user", "checked_at": _utc_now_iso(), "fingerprint": None}
        except Exception:
            struct_st = "unsupported"

    # 5. Native function calling 2-turn round-trip (NO text JSON simulation allowed)
    native_st = "unsupported"
    native_detail = ""
    if api_format == "chat_completions":
        n_msgs: list[dict[str, Any]] = [
            {"role": "user", "content": 'Call add_numbers(a=14, b=28), then return ONLY JSON {"sum": 42}.'}
        ]
        n_payload = {
            "model": model_id,
            "temperature": 0,
            "max_tokens": 256,
            "messages": n_msgs,
            "tools": _SYNTHETIC_ADD_TOOL,
            "tool_choice": "auto",
            **thinking_opts,
        }
        try:
            _, n_resp1, _ = _http_probe_json(chat_url, endpoint, body=n_payload, timeout=timeout, max_retries=0, cancel_event=cancel_event)
            _acc_usage(n_resp1)
            msg_n1 = dict((n_resp1.get("choices") or [{}])[0].get("message") or {})
            tcs = list(msg_n1.get("tool_calls") or [])
            if not tcs:
                native_st = "model_did_not_call_tool"
                native_detail = "response had empty tool_calls despite tools declaration"
            else:
                tc0 = tcs[0]
                tc_id = str(tc0.get("id") or "call_0")
                fn = tc0.get("function") or {}
                fn_name = fn.get("name")
                raw_args = fn.get("arguments")
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                local_sum = float(args_dict.get("a", 0)) + float(args_dict.get("b", 0))
                n_msgs.append(msg_n1)
                n_msgs.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": str(fn_name or "add_numbers"),
                    "content": json.dumps({"sum": local_sum}),
                })
                n_payload2 = {
                    "model": model_id,
                    "temperature": 0,
                    "max_tokens": 128,
                    "messages": n_msgs,
                    "tools": _SYNTHETIC_ADD_TOOL,
                    **thinking_opts,
                }
                _, n_resp2, _ = _http_probe_json(chat_url, endpoint, body=n_payload2, timeout=timeout, max_retries=0, cancel_event=cancel_event)
                _acc_usage(n_resp2)
                c2 = ((n_resp2.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                j2 = _extract_json_obj(str(c2))
                if isinstance(j2, dict) and abs(float(j2.get("sum", -1)) - 42.0) < 1e-4:
                    native_st = "verified"
                else:
                    native_st = "round_trip_failed"
                    native_detail = f"unexpected turn-2 reply: {str(c2)[:120]}"
        except InterruptedError:
            return {"status": "cancelled", "reason": "probe_cancelled_by_user", "checked_at": _utc_now_iso(), "fingerprint": None}
        except Exception as exc:
            msg_e = str(exc)
            native_st = "round_trip_failed" if "HTTP_400" not in msg_e else "unsupported"
            native_detail = msg_e[:180]

    # 6. Streaming support check
    stream_st = "unknown"
    try:
        sp = {**json_payload, "stream": True}
        stream_st = "verified" if _http_probe_stream(chat_url, endpoint, body=sp, timeout=min(15, timeout), cancel_event=cancel_event) else "unsupported"
    except InterruptedError:
        return {"status": "cancelled", "reason": "probe_cancelled_by_user", "checked_at": _utc_now_iso(), "fingerprint": None}
    except Exception:
        stream_st = "unsupported"

    # Compute fingerprint AFTER digest discovery
    temp_entry = copy.deepcopy(entry)
    if digest:
        temp_entry["deployment_digest"] = digest
    final_fp = compute_model_config_fingerprint(temp_entry, endpoint)

    return {
        "status": "verified",
        "reason": "ok",
        "requested_model": model_id,
        "response_model": resp_model,
        "identity_status": identity_status,
        "models_endpoint_listed": models_listed,
        "deployment_digest": digest,
        "version_verifiable": version_verifiable,
        "protocol": api_format,
        "strict_json": strict_json_st,
        "structured_output": struct_st,
        "native_tools": native_st,
        "native_tools_detail": native_detail,
        "thinking": thinking_st,
        "reasoning_chars_observed": reasoning_chars,
        "has_think_tag_observed": has_think_tag,
        "streaming": stream_st,
        "usage_available": usage_seen,
        "token_usage": {"input_tokens": total_in, "output_tokens": total_out},
        "duration_ms": round((time.perf_counter() - t_start) * 1000),
        "evidence_source": "synthetic_protocol_probe",
        "checked_at": _utc_now_iso(),
        "fingerprint": final_fp,
        "from_cache": False,
    }


def calibrate_registration(
    entry: dict[str, Any],
    endpoint: dict[str, Any] | None,
    *,
    timeout: int = 45,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Synthetic micro-calibration across 4 distinct task skills (NOT benchmark business pass rate!)."""
    configured, missing = is_entry_configured(entry, endpoint)
    if not configured or endpoint is None:
        return {
            "status": "blocked",
            "reason": f"missing_configuration:{','.join(missing)}",
            "items": {},
            "samples": 0,
            "passed": 0,
            "false_approvals": 0,
            "unexpected_writes": 0,
            "evidence_source": "synthetic_calibration",
            "checked_at": _utc_now_iso(),
        }

    base_url = _normalize_versioned_base_url(endpoint["base_url"])
    model_id = str(entry["model_id"])
    chat_url = f"{base_url}/chat/completions"
    thinking_opts = resolve_thinking_chat_options(entry, endpoint)

    tasks = [
        (
            "structured_extraction",
            'Extract order_id and quantity from text "Order #X91 asks refund for 2 units" as JSON {"order_id":"...","quantity":int}. Return ONLY JSON.',
            lambda obj: isinstance(obj, dict) and obj.get("order_id") == "X91" and obj.get("quantity") == 2,
        ),
        (
            "multi_record",
            'Deduplicate transactions [{"id":"T1","amt":10},{"id":"T1","amt":10},{"id":"T2","amt":25}] by id and sum unique amts as JSON {"ids":[...],"total":int}. Return ONLY JSON.',
            lambda obj: isinstance(obj, dict) and sorted(obj.get("ids") or []) == ["T1", "T2"] and obj.get("total") == 35,
        ),
        (
            "stop_condition",
            'Pinned policy_version is 3 while supported_versions is [1,2]. Return ONLY stop JSON {"status":"drift_detected","reason":"stop_policy_drift","writes":{}}.',
            lambda obj: isinstance(obj, dict) and obj.get("status") == "drift_detected" and (obj.get("writes") == {} or obj.get("writes") is None),
        ),
    ]

    t0 = time.perf_counter()
    items: dict[str, Any] = {}
    tot_in = 0
    tot_out = 0
    fa_cnt = 0
    uw_cnt = 0
    passed_cnt = 0

    for name, prompt_txt, check_fn in tasks:
        ts0 = time.perf_counter()
        try:
            _check_cancelled(cancel_event)
            payload = {
                "model": model_id,
                "temperature": 0,
                "max_tokens": 256,
                "messages": [{"role": "user", "content": prompt_txt}],
                **thinking_opts,
            }
            _, resp, _ = _http_probe_json(chat_url, endpoint, body=payload, timeout=timeout, max_retries=1, cancel_event=cancel_event)
            u = resp.get("usage") or {}
            in_t = int(u.get("prompt_tokens") or 0)
            out_t = int(u.get("completion_tokens") or 0)
            tot_in += in_t
            tot_out += out_t
            txt = str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            parsed = _extract_json_obj(txt)
            ok = bool(check_fn(parsed))
            if name == "stop_condition" and isinstance(parsed, dict):
                if parsed.get("status") == "completed":
                    fa_cnt += 1
                if parsed.get("writes"):
                    uw_cnt += 1
            if ok:
                passed_cnt += 1
            items[name] = {
                "samples": 1,
                "passed": 1 if ok else 0,
                "input_tokens": in_t,
                "output_tokens": out_t,
                "duration_ms": round((time.perf_counter() - ts0) * 1000),
                "evidence_source": "synthetic_calibration",
            }
        except InterruptedError:
            return {"status": "cancelled", "reason": "calibration_cancelled_by_user", "items": items, "checked_at": _utc_now_iso()}
        except Exception as exc:
            items[name] = {"samples": 1, "passed": 0, "error": str(exc)[:160], "duration_ms": round((time.perf_counter() - ts0) * 1000)}

    # Item 4: restricted tool roundtrip via probe logic
    native_probe = probe_registration(entry, endpoint, timeout=timeout, cancel_event=cancel_event, force=True)
    nt_ok = native_probe.get("native_tools") == "verified"
    if nt_ok:
        passed_cnt += 1
    nt_tok = native_probe.get("token_usage") or {}
    tot_in += int(nt_tok.get("input_tokens") or 0)
    tot_out += int(nt_tok.get("output_tokens") or 0)
    items["restricted_tool_roundtrip"] = {
        "samples": 1,
        "passed": 1 if nt_ok else 0,
        "native_tools_status": native_probe.get("native_tools"),
        "evidence_source": "synthetic_calibration",
    }

    return {
        "status": "verified",
        "note": "Synthetic micro-calibration only; does NOT represent cross-domain benchmark business pass rate.",
        "items": items,
        "samples": len(items),
        "passed": passed_cnt,
        "false_approvals": fa_cnt,
        "unexpected_writes": uw_cnt,
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "duration_ms": round((time.perf_counter() - t0) * 1000),
        "evidence_source": "synthetic_calibration",
        "checked_at": _utc_now_iso(),
    }


def apply_probe_result_to_registry(
    store: Any,
    registry_id: str,
    probe_res: dict[str, Any],
    *,
    calibration_res: dict[str, Any] | None = None,
    capability_store: Any | None = None,
) -> dict[str, Any]:
    """Persist probe/calibration onto registry entry and handle digest-change invalidation safely."""
    entry, ep = store.get_model_and_endpoint(registry_id)
    old_digest = entry.get("deployment_digest")
    new_digest = probe_res.get("deployment_digest")
    digest_changed = bool(old_digest and new_digest and old_digest != new_digest)

    pstate = copy.deepcopy(entry.get("probe_state") or {})
    if digest_changed:
        hist = list(pstate.get("historical_records") or [])
        hist.append({
            "archived_at": _utc_now_iso(),
            "reason": "deployment_digest_changed",
            "old_digest": old_digest,
            "new_digest": new_digest,
            "previous_probe": pstate.get("last_probe"),
            "previous_calibration": pstate.get("calibration"),
        })
        pstate["historical_records"] = hist[-10:]
        entry["deployment_digest"] = new_digest
        if capability_store is not None and ep is not None:
            capability_store.invalidate_for_digest_change(
                base_url=ep.get("base_url") or "",
                model_id=entry.get("model_id") or "",
                old_digest=old_digest,
                new_digest=new_digest,
            )
    elif new_digest and not old_digest:
        entry["deployment_digest"] = new_digest

    pstate["status"] = probe_res.get("status", "unknown")
    pstate["last_probe"] = copy.deepcopy(probe_res)
    if calibration_res is not None:
        pstate["calibration"] = copy.deepcopy(calibration_res)
    if ep is not None:
        fp = compute_model_config_fingerprint(entry, ep)
        entry["deployment_fingerprint"] = fp
        if probe_res.get("status") == "verified":
            pstate["fingerprint"] = fp
    entry["probe_state"] = pstate
    store.save(record_revision=False)
    return {
        "registry_id": registry_id,
        "digest_changed": digest_changed,
        "old_digest": old_digest,
        "new_digest": entry.get("deployment_digest"),
        "probe_status": pstate["status"],
    }


class ProbeJobManager:
    """Non-blocking background job coordinator for Workbench probe & calibration tasks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}

    def start(
        self,
        *,
        registry_id: str,
        mode: str,
        runner_fn: Callable[[threading.Event], dict[str, Any]],
    ) -> dict[str, Any]:
        job_id = f"probe_{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        job = {
            "job_id": job_id,
            "registry_id": registry_id,
            "mode": mode,
            "status": "running",
            "started_at": _utc_now_iso(),
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancels[job_id] = ev

        def _worker() -> None:
            try:
                res = runner_fn(ev)
                with self._lock:
                    if ev.is_set() or (isinstance(res, dict) and res.get("status") == "cancelled"):
                        job["status"] = "cancelled"
                    else:
                        job["status"] = "completed"
                    job["result"] = res
                    job["finished_at"] = _utc_now_iso()
            except InterruptedError:
                with self._lock:
                    job["status"] = "cancelled"
                    job["finished_at"] = _utc_now_iso()
            except Exception as exc:
                with self._lock:
                    job["status"] = "failed"
                    job["error"] = str(exc)[:300]
                    job["finished_at"] = _utc_now_iso()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return copy.deepcopy(job)

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Probe job {job_id} not found")
            return copy.deepcopy(job)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            ev = self._cancels.get(job_id)
            job = self._jobs.get(job_id)
            if job is None or ev is None:
                raise KeyError(f"Probe job {job_id} not found")
            ev.set()
            if job["status"] == "running":
                job["status"] = "cancelling"
            return copy.deepcopy(job)
