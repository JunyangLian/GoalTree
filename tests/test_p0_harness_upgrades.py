"""Regression tests for P0 GoalTree Agent Harness upgrades."""
import io
import json
import time

import pytest

from kernel.context_tokens import GLMTokenCounter
from kernel.native_context import encoded_size
from kernel.providers.clients import FakeModelClient, OpenAICompatibleModelClient
from kernel.providers.native_tools import NativeToolConversation
from kernel.providers.streaming import read_chat_stream
from kernel.runtime import Kernel, SessionStore
from kernel.tools import BASE_TOOL_SPECS
from kernel.workbench import Capabilities
from kernel.workspace import IGNORED_PATH_NAMES, WorkspaceContext


def test_kv_cache_prefix_is_strictly_monotonic_across_five_turns():
    conv = NativeToolConversation(BASE_TOOL_SPECS, 'workspace context', 'Fix the parser bug', None, require_reasoning=False)
    previous_prefix = None
    for step in range(5):
        conv.set_budget(10 - step)
        conv.context_state = {'step': step, 'changed_files': [f'file_{step}.py']}
        payload = {'max_tokens': 512, **conv.payload()}
        prepared = conv.prepare_payload(payload)
        prefix_count = conv.last_context_audit['kv_cache_prefix_count']
        current_prefix = prepared['messages'][:prefix_count]
        if previous_prefix is not None:
            assert current_prefix[:len(previous_prefix)] == previous_prefix
        previous_prefix = current_prefix
        call = {'id': f'call_{step}', 'type': 'function', 'function': {
            'name': 'read_file', 'arguments': json.dumps({'path': f'file_{step}.py'})}}
        reply = conv.accept({'choices': [{'message': {'content': None, 'tool_calls': [call]}, 'finish_reason': 'tool_calls'}]}, {})
        assert reply.action_kind == 'tool'
        conv.observe(f'contents of file_{step}.py')


def test_cjk_encoded_size_avoids_ascii_escape_inflation():
    sample = {'messages': [{'role': 'user', 'content': '请核对售后订单退款金额与政策版本' * 10}]}
    # UTF-8 Chinese char is 3 bytes (not 6 bytes \uXXXX)
    assert encoded_size(sample) < len(json.dumps(sample, ensure_ascii=True).encode('utf-8')) * 0.65


def test_glm_token_counter_handles_multimodal_images_without_crashing():
    counter = object.__new__(GLMTokenCounter)

    class StubTokenizer:
        def encode(self, text, add_special_tokens=False):
            return type('Enc', (), {'ids': [1] * max(1, len(text) // 4)})()

    counter.tokenizer = StubTokenizer()
    payload = {
        'messages': [{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': 'Inspect this screenshot'},
                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
            ],
        }],
        'tools': [],
    }
    count = counter.count(payload)
    assert count > 4096 + 1024


def test_streaming_accepts_more_than_8_tool_calls_for_graceful_accept_retry():
    lines = []
    for idx in range(10):
        chunk = {'choices': [{'delta': {'tool_calls': [{
            'index': idx, 'id': f'c{idx}', 'type': 'function',
            'function': {'name': 'list_files', 'arguments': '{}'},
        }]}, 'finish_reason': None}]}
        lines.append(f'data: {json.dumps(chunk)}\n\n'.encode('utf-8'))
    lines.append(b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n')
    lines.append(b'data: [DONE]\n\n')
    stream = io.BytesIO(b''.join(lines))
    data = read_chat_stream(stream)
    assert len(data['choices'][0]['message']['tool_calls']) == 10
    conv = NativeToolConversation(BASE_TOOL_SPECS, 'ctx', 'req', None, require_reasoning=False)
    conv.batch_limit = 8
    reply = conv.accept(data, {})
    assert reply.action_kind == 'retry'
    assert '10 > 8' in reply


def test_native_mode_bypasses_legacy_12k_char_prompt_limit(tmp_path):
    model = FakeModelClient([])
    model.supports_native_tools = True
    agent = Kernel(model, WorkspaceContext.build(tmp_path, repo_root_override=tmp_path),
                 SessionStore(tmp_path / '.kernel/sessions'), max_steps=2)
    long_prompt = '中文长需求描述' * 2200  # ~15,400 chars > legacy 12,000 char budget
    prompt, metadata = agent._build_prompt_and_metadata(long_prompt, native=True)
    assert len(prompt) > 12000
    assert metadata['native_wire_budget_active'] is True


def test_snapshot_prunes_node_modules_and_uses_stat_cache(tmp_path):
    assert {'node_modules', 'dist', 'build', 'target', 'artifacts'} <= IGNORED_PATH_NAMES
    nm = tmp_path / 'node_modules' / 'pkg'
    nm.mkdir(parents=True)
    for i in range(50):
        (nm / f'dep_{i}.js').write_text('x' * 1000, encoding='utf-8')
    (tmp_path / 'app.py').write_text('print(1)\n', encoding='utf-8')
    agent = Kernel(FakeModelClient([]), WorkspaceContext.build(tmp_path, repo_root_override=tmp_path),
                 SessionStore(tmp_path / '.kernel/sessions'))
    snap1 = agent.capture_workspace_snapshot()
    assert list(snap1.keys()) == ['app.py']
    started = time.perf_counter()
    snap2 = agent.capture_workspace_snapshot()
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert snap1 == snap2
    assert elapsed_ms < 200


def test_legacy_edit_preserves_crlf_line_endings(tmp_path):
    target = tmp_path / 'win.txt'
    target.write_bytes(b'line1\r\nold_val\r\nline3\r\n')
    agent = Kernel(FakeModelClient([]), WorkspaceContext.build(tmp_path, repo_root_override=tmp_path),
                 SessionStore(tmp_path / '.kernel/sessions'), approval_policy='auto')
    caps = Capabilities(agent)
    caps.legacy_edit('patch_file', {'path': 'win.txt', 'old_text': 'old_val', 'new_text': 'new_val'})
    assert target.read_bytes() == b'line1\r\nnew_val\r\nline3\r\n'


def test_repeated_tool_call_detects_ab_ab_alternating_loop(tmp_path):
    agent = Kernel(FakeModelClient([]), WorkspaceContext.build(tmp_path, repo_root_override=tmp_path),
                 SessionStore(tmp_path / '.kernel/sessions'))
    agent.session['history'] = [
        {'role': 'tool', 'name': 'read_file', 'args': {'path': 'a.py'}},
        {'role': 'tool', 'name': 'patch_file', 'args': {'path': 'a.py', 'old_text': 'x', 'new_text': 'y'}},
        {'role': 'tool', 'name': 'read_file', 'args': {'path': 'a.py'}},
        {'role': 'tool', 'name': 'patch_file', 'args': {'path': 'a.py', 'old_text': 'x', 'new_text': 'y'}},
    ]
    assert agent.repeated_tool_call('read_file', {'path': 'a.py'}) is True
    assert agent.repeated_tool_call('list_files', {'path': '.'}) is False


def test_generic_openai_compatible_client_supports_native_tools_without_vendor_flags():
    client = OpenAICompatibleModelClient('gpt-4.1-mini', 'https://api.openai.com/v1', 'key', 0.2, 30, 'chat_completions')
    assert client.supports_native_tools is True
    assert client.native_wire_options == {}
    assert client.require_native_reasoning is False
