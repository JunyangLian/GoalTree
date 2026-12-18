"""模型后端适配层。

runtime 只关心一件事：给我一个 prompt，我拿回一段文本。
不同 provider 在 HTTP 接口、响应结构、是否支持 prompt cache 上都有差异，
这些差异都在这里被抹平成统一的 complete() 接口。
"""

import json
import hashlib
import threading
import time
from http.client import RemoteDisconnected, IncompleteRead
import urllib.error
import urllib.request
from urllib.parse import urlparse

from .deepseek_protocol import normalize_dsml_call
from .native_tools import NativeToolConversation
from .streaming import IncompleteSSEError
from ..privacy import CURRENT, outbound, incoming
from ..privacy_transport import open_checked
from ..privacy_runtime import private_client

OPENAI_COMPATIBLE_USER_AGENT = "kernel/0.1"


def _normalize_provider_text(client, text):
    if urlparse(client.base_url).hostname == 'api.deepseek.com' and 'DSML' in text:
        normalized=normalize_dsml_call(text)
        client.last_completion_metadata.update(
            response_protocol='deepseek_dsml', dsml_normalization='normalized' if normalized else 'unrecognized',
            provider_visible_text=text)
        if normalized:
            return normalized
    return text


class FakeModelClient:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []
        self.supports_prompt_cache = False
        self.last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.prompts.append(prompt)
        if not getattr(self, "last_completion_metadata", None):
            self.last_completion_metadata = {}
        if not self.outputs:
            raise RuntimeError("fake model ran out of outputs")
        return self.outputs.pop(0)


class OllamaModelClient:
    def __init__(self, model, host, temperature, top_p, timeout,
                 repeat_penalty=1.1, repeat_last_n=64, num_ctx=None, json_mode=False):
        self.model = model
        self.host = host.rstrip("/")
        self.temperature = temperature
        self.top_p = top_p
        self.timeout = timeout
        self.repeat_penalty = repeat_penalty
        self.repeat_last_n = repeat_last_n
        self.num_ctx = num_ctx
        self.json_mode = bool(json_mode)
        self.supports_prompt_cache = False
        self.last_completion_metadata = {}

    @private_client
    def complete(self, prompt, max_new_tokens, **kwargs):
        # Ollama 当前不支持我们这里接入的 prompt cache 语义，
        # 所以 runtime 传下来的缓存参数会被忽略。
        self.last_completion_metadata = {}
        payload = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "raw": False,
            "think": False,
            "options": {
                "num_predict": max_new_tokens,
                "temperature": self.temperature,
                "top_p": self.top_p,
                "repeat_penalty": self.repeat_penalty,
                "repeat_last_n": self.repeat_last_n,
                **({"num_ctx": self.num_ctx} if self.num_ctx else {}),
            },
        }
        if self.json_mode:
            # Let Ollama constrain decoding to valid JSON (Teacher responses).
            payload["format"] = "json"
        request = urllib.request.Request(
            self.host + "/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with open_checked(request, timeout=self.timeout) as response:
                data = json.loads(incoming(response.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            body = incoming(exc.read().decode("utf-8", errors="replace"))
            raise RuntimeError(f"Ollama request failed with HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                "Could not reach Ollama.\n"
                "Make sure `ollama serve` is running and the model is available.\n"
                f"Host: {self.host}\n"
                f"Model: {self.model}"
            ) from exc

        if data.get("error"):
            raise RuntimeError(f"Ollama error: {data['error']}")
        # Ollama reports its own counters; keep them in the same metadata shape
        # the OpenAI-compatible client uses so callers can record cost/usage.
        self.last_completion_metadata = {
            "input_tokens": int(data.get("prompt_eval_count") or 0),
            "output_tokens": int(data.get("eval_count") or 0),
            "calls": 1,
        }
        return data.get("response", "")


def _normalize_versioned_base_url(base_url):
    base = str(base_url).rstrip("/")
    parsed = urlparse(base)
    if parsed.hostname == 'open.bigmodel.cn' and parsed.path in {'/api/paas/v4', '/api/coding/paas/v4'}:
        return base
    # Volcengine Ark already exposes the OpenAI-compatible root under /api/v3.
    if parsed.hostname and parsed.hostname.endswith('.volces.com') and parsed.path.rstrip('/') in {'/api/v3'}:
        return base
    if not base.endswith("/v1"):
        base += "/v1"
    return base


def _extract_openai_text(data):
    if data.get("output_text"):
        return data["output_text"]

    for item in data.get("output", []):
        for content in item.get("content", []):
            if isinstance(content, dict):
                text = content.get("text")
                if text:
                    return text

    choices = data.get("choices", [])
    if choices:
        message = choices[0].get("message", {})
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    text = item.get("text")
                    if text:
                        return text

    return ""


def _extract_openai_text_from_sse(body_text):
    last_response = None
    deltas = []
    for line in body_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        event_type = event.get("type", "")
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                deltas.append(delta)
            continue
        if event_type == "response.output_text.done":
            text = event.get("text")
            if isinstance(text, str) and text:
                return text
        part = event.get("part")
        if isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text:
                return text
        item = event.get("item")
        if isinstance(item, dict):
            text = _extract_openai_text({"output": [item]})
            if text:
                return text
        response = event.get("response")
        if isinstance(response, dict):
            last_response = response
            text = _extract_openai_text(response)
            if text:
                return text
        text = _extract_openai_text(event)
        if text:
            return text
    if deltas:
        return "".join(deltas)
    if isinstance(last_response, dict):
        return _extract_openai_text(last_response)
    return ""


def _extract_openai_response_from_sse(body_text):
    last_response = None
    deltas = []
    for line in body_text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        response = event.get("response")
        if isinstance(response, dict):
            last_response = response
            if event.get("type") == "response.completed":
                text = _extract_openai_text(response)
                if text:
                    return text, response
        event_type = event.get("type", "")
        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                deltas.append(delta)
        elif event_type == "response.output_text.done":
            text = event.get("text")
            if isinstance(text, str) and text:
                return text, last_response or {}
        else:
            text = _extract_openai_text(event)
            if text:
                return text, event
    if deltas:
        return "".join(deltas), last_response or {}
    if isinstance(last_response, dict):
        return _extract_openai_text(last_response), last_response
    return "", {}


def _extract_usage_cache_details(data):
    # 把不同 OpenAI-compatible 返回里的 usage 字段整理成统一结构，
    # 让 runtime/trace/report 不需要关心 provider 细节。
    usage = data.get("usage") or {}
    input_tokens = usage.get("input_tokens", usage.get("prompt_tokens"))
    output_tokens = usage.get("output_tokens", usage.get("completion_tokens"))
    input_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached_tokens = int(input_details.get("cached_tokens") or 0)
    reported = type(input_details.get('cached_tokens')) is int and input_details['cached_tokens'] >= 0
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": usage.get("total_tokens"),
        "cached_tokens": cached_tokens,
        "cache_hit": cached_tokens > 0,
        "cache_usage_reported": reported,
        "observed_cache_hit": cached_tokens > 0 if reported else None,
    }


class OpenAICompatibleModelClient:
    def __init__(self, model, base_url, api_key, temperature, timeout, api_format="responses",
                 chat_options=None, native_tools=None):
        if api_format not in {"responses", "chat_completions"}:
            raise ValueError("api_format must be responses or chat_completions")
        self.model = model
        self.api_format = api_format
        self.base_url = _normalize_versioned_base_url(base_url)
        self.api_key = api_key
        self.temperature = temperature
        self.timeout = timeout
        # 额外 wire 选项只作用于 chat_completions 请求体，默认不带；
        # 用于显式关闭某些后端的思考模式等供应商特有开关。
        self.chat_options = dict(chat_options or {})
        # 当前只在明确支持 prompt cache 语义的后端上启用这条链路，
        # 避免对不支持的后端传一个“看起来统一、其实没意义”的伪参数。
        self.supports_prompt_cache = api_format == "responses" and any(
            host in self.base_url for host in ("openai.com", "right.codes")
        )
        self.last_completion_metadata = {}
        self.max_transport_attempts = 3
        self.on_transport_event = None
        self.on_wire_event = None
        host = urlparse(self.base_url).hostname
        self.deepseek_official = host == 'api.deepseek.com'
        self.siliconflow_deepseek = host == 'api.siliconflow.cn' and model == 'deepseek-ai/DeepSeek-V4.1-Flash'
        self.bigmodel_glm = host == 'open.bigmodel.cn' and model == 'glm-5.3-flash'
        # Enable standard OpenAI-compatible native function calling across all
        # chat_completions providers by default (opt-out via native_tools=False),
        # while keeping vendor-specific thinking wire options strictly scoped.
        if native_tools is None:
            self.supports_native_tools = api_format == 'chat_completions'
        else:
            self.supports_native_tools = bool(native_tools) and api_format == 'chat_completions'
        self.supports_reference_grounding = self.supports_native_tools
        if self.deepseek_official:
            self.native_wire_options = None
        elif self.siliconflow_deepseek:
            self.native_wire_options = {'enable_thinking': True, 'thinking_budget': 4096}
        elif self.bigmodel_glm:
            self.native_wire_options = {'thinking': {'type': 'enabled', 'clear_thinking': False},
                                        'reasoning_effort': 'max'}
        else:
            self.native_wire_options = {}
        self.require_native_reasoning = self.deepseek_official
        self.top_p = None
        self.request_options = None
        self.native_conversation = None
        self.stream = False
        self.cancellation = None
        self.on_delta = None
        self.on_progress = None
        self.active_response = None
        self._response_lock = threading.Lock()
        self.network_route = 'environment'

    def cancel_request(self):
        if self.cancellation:
            self.cancellation.cancel()
        # Best effort shutdown of an established socket. DNS/connect/header
        # waits remain bounded by the configured timeout, never claimed instant.
        import socket
        with self._response_lock:
            response = self.active_response
        try:
            response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass

    def begin_native_run(self, tools, context, request, verification_command, environment=None):
        self.native_conversation = NativeToolConversation(
            tools, context, request, verification_command,
            self.native_wire_options,
            require_reasoning=self.require_native_reasoning,
            environment=environment,
        )

    def observe_native_tool(self, content):
        self.native_conversation.observe(content)

    def native_notice(self, text):
        self.native_conversation.notice(text)

    def restore_native_conversation(self, conversation):
        self.native_conversation = conversation

    def _transport_event(self, event):
        self.transport_events.append(event)
        failures = sum(not item['ok'] for item in self.transport_events)
        self.last_completion_metadata.update(
            transport_attempts=len(self.transport_events), transport_failures=failures,
            unknown_usage_attempts=failures, transport_usage_complete=failures==0,
            transport_events=list(self.transport_events))
        if self.on_transport_event:
            self.on_transport_event(dict(event))

    @private_client
    def complete(self, prompt, max_new_tokens, prompt_cache_key=None, prompt_cache_retention=None):
        """向配置的 Responses 或 Chat Completions 接口发起一次模型调用。

        为什么存在：
        runtime 不应该知道 HTTP 细节、SSE 细节、usage 字段长什么样，
        更不应该自己去判断 prompt cache 参数要不要带。这个函数把这些后端
        细节都包起来，对上层暴露统一的 `complete()` 行为。

        输入 / 输出：
        - 输入：完整 prompt、最大输出 token，以及可选的 prompt cache 参数
        - 输出：模型最终文本；同时把 usage / cached_tokens 等元数据写进
          `self.last_completion_metadata`

        在 agent 链路里的位置：
        它位于 `Kernel.ask()` 的模型调用阶段，是稳定前缀缓存复用链路真正
        落到 provider API 的地方。
        """
        self.last_completion_metadata = {}
        self.transport_events = []
        if self.api_format == "chat_completions":
            endpoint = "/chat/completions"
            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_new_tokens,
                "stream": False,
            }
            payload.update(self.chat_options)
        else:
            endpoint = "/responses"
            payload = {
                "model": self.model,
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_text", "text": prompt}],
                    }
                ],
                "max_output_tokens": max_new_tokens,
                "stream": False,
            }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.top_p is not None:
            payload['top_p'] = self.top_p
        if self.request_options:
            if set(self.request_options) - {'thinking', 'reasoning_effort', 'response_format'}:
                raise ValueError('Unsupported explicit provider request option')
            payload.update(self.request_options)
        if self.native_conversation is not None:
            payload.update(self.native_conversation.payload())
        if self.stream and self.api_format == 'chat_completions':
            payload['stream'] = True
            payload['stream_options'] = {'include_usage': True}
            if self.bigmodel_glm:
                payload['tool_stream'] = True
        # runtime 传入的是“稳定前缀”的签名，而不是整段 prompt 的签名。
        # 这样缓存复用针对的是稳定段，不会因为动态 history 每轮变化而失效。
        if self.supports_prompt_cache and prompt_cache_key:
            payload["prompt_cache_key"] = prompt_cache_key
        if self.supports_prompt_cache and prompt_cache_retention:
            payload["prompt_cache_retention"] = prompt_cache_retention

        if self.native_conversation is not None:
            payload = self.native_conversation.prepare_payload(payload)

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": OPENAI_COMPATIBLE_USER_AGENT,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        request = urllib.request.Request(
            self.base_url + endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        if self.on_wire_event and not CURRENT.get():
            self.on_wire_event({'event':'request','body':request.data.decode('utf-8'),
                                'sha256':hashlib.sha256(request.data).hexdigest()})
        attempts = self.max_transport_attempts
        deadline = time.monotonic() + self.timeout * 2
        for attempt in range(attempts):
            if self.cancellation:
                self.cancellation.check()
            started = time.monotonic()
            remaining = deadline - started
            if remaining <= 0:
                raise TimeoutError('OpenAI-compatible transport retry budget exhausted; failed-request usage is unknown')
            try:
                headers = {}
                self.last_completion_metadata.pop('stream_diagnostics',None)
                phase = 'connect_or_response_headers'
                if self.network_route not in {'environment', 'direct'}:
                    raise ValueError('Unknown explicit network route')
                with open_checked(request, timeout=min(self.timeout, remaining),route=self.network_route) as response:
                    with self._response_lock:
                        self.active_response = response
                    if self.on_progress:
                        self.on_progress({'phase': 'connected'})
                    phase = 'response_body'
                    headers = getattr(response, "headers", {}) or {}
                    content_type = headers.get("Content-Type", "")
                    if self.stream and self.api_format == 'chat_completions' and content_type.startswith('text/event-stream'):
                        from .streaming import read_chat_stream
                        body_text = json.dumps(read_chat_stream(response, self.cancellation, None if CURRENT.get() else self.on_delta, self.on_progress,
                            lambda audit:self.last_completion_metadata.update(stream_diagnostics=audit),
                            max_seconds=max(0,min(self.timeout,remaining)-(time.monotonic()-started))))
                        content_type = 'application/json'
                        self.last_completion_metadata['streamed'] = True
                    else:
                        body_text = response.read().decode('utf-8')
                    with self._response_lock:
                        self.active_response = None
                    if self.cancellation:
                        self.cancellation.check()
                body_text = incoming(body_text)
                if self.on_wire_event and not CURRENT.get():
                    self.on_wire_event({'event':'response','body':body_text,
                                        'sha256':hashlib.sha256(body_text.encode('utf-8')).hexdigest()})
                self._transport_event({'attempt':attempt+1, 'ok':True,
                    'request_id':headers.get('x-request-id') or headers.get('X-Request-ID') or headers.get('x-siliconcloud-trace-id'),
                    **({'stream_diagnostics':self.last_completion_metadata['stream_diagnostics']}
                       if 'stream_diagnostics' in self.last_completion_metadata else {}),
                    'elapsed_ms':round((time.monotonic()-started)*1000)})
                break
            except IncompleteSSEError as exc:
                self.active_response = None
                if self.cancellation:self.cancellation.check()
                delay = 0.5 * (attempt + 1)
                retry = attempt<attempts-1 and deadline-time.monotonic()>delay
                self._transport_event({'attempt':attempt+1,'ok':False,'error_type':type(exc).__name__,
                    'phase':'response_body','failure_category':'stream_incomplete',
                    'request_id':headers.get('x-request-id') or headers.get('X-Request-ID') or headers.get('x-siliconcloud-trace-id'),
                    'stream_diagnostics':exc.diagnostics,'will_retry':retry,
                    'stream_reset':retry,'retry_delay_seconds':delay if retry else 0,
                    'elapsed_ms':round((time.monotonic()-started)*1000)})
                if retry:
                    # Nothing in the partial response reached accept()/observe().
                    # Reissue only this model request; completed tools stay intact.
                    self.cancellation.wait(delay) if self.cancellation else time.sleep(delay)
                    continue
                raise
            except urllib.error.HTTPError as exc:
                if self.cancellation:
                    self.cancellation.check()
                body = incoming(exc.read().decode("utf-8", errors="replace"))
                if self.on_wire_event and not CURRENT.get():
                    self.on_wire_event({'event':'http_error','status_code':exc.code,'body':body,
                                        'sha256':hashlib.sha256(body.encode('utf-8')).hexdigest()})
                delay = 0.5 * (attempt + 1)
                if exc.code==429:
                    retry_after = exc.headers.get('Retry-After','') if exc.headers else ''
                    if str(retry_after).isdigit():
                        delay = min(10, int(retry_after))
                retry = (exc.code in {408,429} or exc.code>=500) and attempt<attempts-1 and deadline-time.monotonic()>delay
                self._transport_event({'attempt':attempt+1,'ok':False,'status_code':exc.code,
                    'error_type':type(exc).__name__,'phase':phase,'will_retry':retry,'retry_delay_seconds':delay if retry else 0,
                    'elapsed_ms':round((time.monotonic()-started)*1000)})
                if retry:
                    self.cancellation.wait(delay) if self.cancellation else time.sleep(delay)
                    continue
                raise RuntimeError(f"OpenAI-compatible request failed with HTTP {exc.code}: {body}") from exc
            except (urllib.error.URLError, RemoteDisconnected, TimeoutError, ConnectionResetError, IncompleteRead) as exc:
                if self.cancellation:
                    self.cancellation.check()
                delay = 0.5 * (attempt + 1)
                retry = attempt<attempts-1 and deadline-time.monotonic()>delay
                self._transport_event({'attempt':attempt+1,'ok':False,'error_type':type(exc).__name__,'phase':phase,
                    'will_retry':retry,'retry_delay_seconds':delay if retry else 0,
                    'elapsed_ms':round((time.monotonic()-started)*1000)})
                if retry:
                    self.cancellation.wait(delay) if self.cancellation else time.sleep(delay)
                    continue
                if isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError):
                    raise TimeoutError(f'OpenAI-compatible request timed out after {attempt+1} transport attempts; failed-request usage is unknown') from exc
                raise RuntimeError(
                    "Could not reach the OpenAI-compatible backend.\n"
                    f"Base URL: {self.base_url}\n"
                    f"Model: {self.model}"
                ) from exc
            finally:
                with self._response_lock:
                    self.active_response = None

        # 有些兼容后端返回普通 JSON，有些返回 SSE。
        # 这里两种都接住，并尽量统一抽取文本和 usage/cache 元数据。
        if content_type.startswith("text/event-stream") or body_text.lstrip().startswith("data:"):
            if self.native_conversation is not None:
                raise RuntimeError('Native tool mode requested non-stream JSON but received SSE; no text-protocol fallback is permitted')
            text, response_data = _extract_openai_response_from_sse(body_text)
            if isinstance(response_data, dict) and response_data:
                # 这些元数据会一路传回 runtime，进入 trace 和 report，
                # 用来观察 prompt cache 是否真的命中。
                self.last_completion_metadata = {
                    **self.last_completion_metadata,
                    "prompt_cache_supported": self.supports_prompt_cache,
                    "prompt_cache_key": prompt_cache_key,
                    "prompt_cache_retention": prompt_cache_retention,
                    "response_model": response_data.get("model"),
                    **_extract_usage_cache_details(response_data),
                }
            if text:
                return _normalize_provider_text(self, text)
            raise RuntimeError("OpenAI-compatible error: could not extract text from event stream response")

        try:
            data = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "OpenAI-compatible error: backend returned non-JSON content that could not be parsed"
            ) from exc
        if data.get("error"):
            raise RuntimeError(f"OpenAI-compatible error: {data['error']}")
        self.last_completion_metadata = {
            **self.last_completion_metadata,
            "prompt_cache_supported": self.supports_prompt_cache,
            "prompt_cache_key": prompt_cache_key,
            "prompt_cache_retention": prompt_cache_retention,
            "response_model": data.get("model"),
            **_extract_usage_cache_details(data),
        }
        if self.bigmodel_glm and data.get('model') != self.model:
            raise RuntimeError('BigModel returned model mismatch; no silent substitution')
        if urlparse(self.base_url).hostname in {'api.deepseek.com','api.siliconflow.cn','open.bigmodel.cn'}:
            self.last_completion_metadata['provider_finish_reason']=(data.get('choices') or [{}])[0].get('finish_reason')
            self.last_completion_metadata.update(provider_model=data.get('model'),system_fingerprint=data.get('system_fingerprint'),
                reasoning_tokens=(data.get('usage',{}).get('completion_tokens_details') or {}).get('reasoning_tokens'),
                provider_usage=data.get('usage'))
        if self.native_conversation is not None:
            if self.bigmodel_glm:
                from .glm_protocol import measured_zero_reasoning, valid_optional_reasoning
                message = (data.get('choices') or [{}])[0].get('message') or {}
                self.last_completion_metadata['glm_measured_zero_reasoning_turn'] = measured_zero_reasoning(message, data.get('usage') or {})
                self.last_completion_metadata['glm_reasoning_text_missing'] = message.get('reasoning_content') is None
                if not valid_optional_reasoning(message):
                    raise RuntimeError('Malformed GLM reasoning_content type; no action accepted')
            return self.native_conversation.accept(data, self.last_completion_metadata)
        return _normalize_provider_text(self, _extract_openai_text(data))

    @private_client
    def chat_messages(self, messages, max_new_tokens, *, tools=None, tool_choice="auto"):
        """Send multi-turn OpenAI chat/completions messages with optional native function schemas."""
        if self.api_format != "chat_completions":
            raise RuntimeError("Native chat_messages requires chat_completions api_format")
        self.last_completion_metadata = {}
        payload = {
            "model": self.model,
            "messages": list(messages),
            "max_tokens": int(max_new_tokens),
            "stream": False,
            **self.chat_options,
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.top_p is not None:
            payload["top_p"] = self.top_p
        if tools is not None:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": OPENAI_COMPATIBLE_USER_AGENT,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        attempts = self.max_transport_attempts
        started = time.monotonic()
        body_text = ""
        for attempt in range(attempts):
            if self.cancellation:
                self.cancellation.check()
            try:
                with open_checked(request, timeout=self.timeout, route=self.network_route) as response:
                    body_text = incoming(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                err_b = incoming(exc.read().decode("utf-8", errors="replace"))
                delay = 0.5 * (attempt + 1)
                if (exc.code in {408, 429} or exc.code >= 500) and attempt < attempts - 1:
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"OpenAI-compatible request failed with HTTP {exc.code}: {err_b}") from exc
            except (urllib.error.URLError, RemoteDisconnected, TimeoutError, ConnectionResetError, IncompleteRead) as exc:
                if attempt < attempts - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Could not reach OpenAI-compatible backend ({self.base_url}): {exc}") from exc

        dur_ms = round((time.monotonic() - started) * 1000)
        data = json.loads(body_text)
        if data.get("error"):
            raise RuntimeError(f"OpenAI-compatible error: {data['error']}")
        usage_det = _extract_usage_cache_details(data)
        in_tok = usage_det.get("input_tokens")
        out_tok = usage_det.get("output_tokens")
        has_usage = isinstance(in_tok, int) and isinstance(out_tok, int) and in_tok >= 0 and out_tok >= 0
        c0 = (data.get("choices") or [{}])[0]
        msg = dict(c0.get("message") or {})
        meta = {
            "model": data.get("model") or None,
            "requested_model": self.model,
            "duration_ms": dur_ms,
            "input_tokens": in_tok if has_usage else None,
            "output_tokens": out_tok if has_usage else None,
            "usage": {"input_tokens": in_tok, "output_tokens": out_tok} if has_usage else None,
            "finish_reason": c0.get("finish_reason"),
            "response_model": data.get("model") or None,
        }
        self.last_completion_metadata = meta
        return msg, meta


def _extract_anthropic_text(data):
    texts = []
    for item in data.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
    return "\n".join(texts)


def _extract_anthropic_metadata(data):
    content_block_types = []
    for item in data.get("content", []):
        if isinstance(item, dict):
            block_type = str(item.get("type", "")).strip()
            if block_type:
                content_block_types.append(block_type)
    usage = data.get("usage") or {}
    return {
        "stop_reason": str(data.get("stop_reason", "") or ""),
        "content_block_types": content_block_types,
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
    }


class AnthropicCompatibleModelClient:
    def __init__(self, model, base_url, api_key, temperature, timeout, thinking=None):
        self.model = model
        self.base_url = _normalize_versioned_base_url(base_url)
        self.api_key = api_key
        self.temperature = temperature
        self.timeout = timeout
        self.thinking = dict(thinking) if thinking else None
        self.supports_prompt_cache = False
        self.last_completion_metadata = {}

    @private_client
    def complete(self, prompt, max_new_tokens, prompt_cache_key=None, prompt_cache_retention=None):
        # 为了保持统一接口，runtime 仍然会传缓存参数进来；
        # 这里只是显式丢弃，因为当前 Anthropic-compatible 路径没有接缓存复用。
        del prompt_cache_key, prompt_cache_retention
        self.last_completion_metadata = {}
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": prompt,
                        }
                    ],
                }
            ],
            "max_tokens": max_new_tokens,
            "stream": False,
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.thinking is not None:
            payload["thinking"] = dict(self.thinking)

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }

        request = urllib.request.Request(
            self.base_url + "/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        attempts = 3
        for attempt in range(attempts):
            try:
                with open_checked(request, timeout=self.timeout) as response:
                    body_text = incoming(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                body = incoming(exc.read().decode("utf-8", errors="replace"))
                delay = 0.5 * (attempt + 1)
                if exc.code == 429 and exc.headers:
                    retry_after = exc.headers.get("Retry-After", "")
                    if str(retry_after).isdigit():
                        delay = min(10, int(retry_after))
                if (exc.code in {408, 429} or exc.code >= 500) and attempt < attempts - 1:
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"Anthropic-compatible request failed with HTTP {exc.code}: {body}") from exc
            except (urllib.error.URLError, RemoteDisconnected) as exc:
                if attempt < attempts - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(
                    "Could not reach the Anthropic-compatible backend.\n"
                    f"Base URL: {self.base_url}\n"
                    f"Model: {self.model}"
                ) from exc

        try:
            data = json.loads(body_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "Anthropic-compatible error: backend returned non-JSON content that could not be parsed"
            ) from exc
        if data.get("error"):
            raise RuntimeError(f"Anthropic-compatible error: {data['error']}")
        self.last_completion_metadata = _extract_anthropic_metadata(data)
        text = _extract_anthropic_text(data)
        if text:
            return _normalize_provider_text(self, text)
        stop_reason = self.last_completion_metadata["stop_reason"] or "unknown"
        content_types = ",".join(self.last_completion_metadata["content_block_types"]) or "none"
        raise RuntimeError(
            "Anthropic-compatible response ended before a text block "
            f"(stop_reason={stop_reason}, content_types={content_types})"
        )
