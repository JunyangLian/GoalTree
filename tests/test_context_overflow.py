import json

import pytest

from kernel.native_context import ContextBudgetExceeded
from kernel.providers.clients import FakeModelClient
from kernel.runtime import Kernel
from kernel.runtime import SessionStore
from kernel.workspace import WorkspaceContext


def build_agent(tmp_path, outputs=()):
    (tmp_path / 'README.md').write_text('demo\n', encoding='utf-8')
    return Kernel(
        model_client=FakeModelClient(list(outputs)),
        workspace=WorkspaceContext.build(tmp_path),
        session_store=SessionStore(tmp_path / '.kernel/sessions'),
        approval_policy='auto',
    )


def test_normal_request_stays_within_budget(tmp_path):
    agent = build_agent(tmp_path)
    prompt, metadata = agent._build_prompt_and_metadata('small normal request')
    assert len(prompt) <= agent.context_manager.total_budget
    assert metadata['prompt_over_budget'] is False


def test_overlong_request_is_blocked_before_the_model_call(tmp_path):
    agent = build_agent(tmp_path, ['<final>should not be called</final>'])
    with pytest.raises(ContextBudgetExceeded) as captured:
        agent._build_prompt_and_metadata('A' * 20_000)
    audit = captured.value.audit
    assert audit['prompt_budget_chars'] == agent.context_manager.total_budget
    assert audit['final_prompt_chars'] >= 20_000
    assert audit['over_budget_chars'] > 0
    assert 'budget_reductions' in audit
    assert agent.model_client.prompts == []


def test_agent_ask_reports_context_budget_status_without_sending(tmp_path):
    agent = build_agent(tmp_path, ['<final>should not be called</final>'])
    answer = agent.ask('A' * 20_000)
    assert '上下文预算不足' in answer
    assert agent.current_task_state.stop_reason == 'context_budget_exceeded'
    assert agent.model_client.prompts == []
    audit = (agent.last_prompt_metadata or {}).get('native_context') or {}
    assert audit.get('final_prompt_chars', 0) >= 20_000
    assert audit.get('prompt_budget_chars') == agent.context_manager.total_budget


def test_resume_change_evidence_is_kept_under_budget_pressure(tmp_path):
    agent = build_agent(tmp_path)
    agent.prefix = 'RULES ' + ('A' * 6000)
    agent.render_resume_evidence = lambda: (
        'Resume file evidence (host check):\n'
        '- messages.json changed since the last checkpoint; re-read it before deciding.')
    agent.context_manager.total_budget = 3200
    prompt, metadata = agent._build_prompt_and_metadata('continue after the user edit')
    assert 'messages.json changed since the last checkpoint' in prompt
    assert len(prompt) <= 3200
    assert metadata['reduction_order'][-1] == 'resume_evidence'
