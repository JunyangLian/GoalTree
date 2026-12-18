import json

import pytest

from kernel.retail_flow import FAMILY
from kernel.retail_samples import DEMO_ITEMS, DEMO_REVIEW, TEACHER_RULES
from kernel.web import RequestError, Workbench


class RoleModel:
    model = 'injected-fixture / no LLM'
    supports_prompt_cache = False
    last_completion_metadata = {}

    def complete(self, prompt, max_new_tokens, **kwargs):
        self.last_completion_metadata = {'input_tokens': None, 'output_tokens': None,
                                         'source': 'scripted_fixture_no_model'}
        if 'Complete one verified after-sales demonstration' in prompt:
            return json.dumps(DEMO_REVIEW, ensure_ascii=False)
        if 'Extract the reusable extraction rules' in prompt:
            return json.dumps({'rules': TEACHER_RULES, 'escalations': []},
                              ensure_ascii=False)
        if 'Extract every after-sales request' in prompt:
            return json.dumps({'items': DEMO_ITEMS}, ensure_ascii=False)
        return 'invalid extraction'


def configure_real(monkeypatch, complete=True):
    for role in ('TEACHER', 'WORKER'):
        monkeypatch.delenv(f'GOALTREE_{role}_MODEL', raising=False)
    values = {
        'GOALTREE_TEACHER_BASE_URL': 'https://ark.example.com/v1',
        'GOALTREE_TEACHER_KEY': 'test-teacher-key',
        'GOALTREE_WORKER_BASE_URL': 'https://siliconflow.example.com/v1',
        'GOALTREE_WORKER_KEY': 'test-worker-key',
    }
    if not complete:
        values.pop('GOALTREE_WORKER_BASE_URL')
        monkeypatch.delenv('GOALTREE_WORKER_BASE_URL', raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_injected_offline_client_wins_even_when_real_env_is_configured(tmp_path, monkeypatch):
    configure_real(monkeypatch)
    app = Workbench(tmp_path, model_factory=RoleModel, harness_profile='workbench',
                    shell_backend='host')
    roles = app.workflow_roles()
    assert roles['mode'] == 'offline' and roles['configured'] is True
    taught = app.teach_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    assert taught['status'] == 'candidate'
    assert taught['acceptance']['passed']
    assert taught['roles']['mode'] == 'offline'


def test_real_mode_reports_each_missing_configuration_field(tmp_path, monkeypatch):
    configure_real(monkeypatch, complete=False)
    app = Workbench(tmp_path, model_factory=RoleModel, workflow_offline=False,
                    harness_profile='workbench', shell_backend='host')
    roles = app.workflow_roles()
    assert roles['mode'] == 'real'
    assert roles['configured'] is False
    assert roles['missing'] == ['GOALTREE_WORKER_BASE_URL']
    with pytest.raises(RequestError) as captured:
        app.demo_workflow({'family': FAMILY, 'case_id': 'retail_teach_refund'})
    assert 'GOALTREE_WORKER_BASE_URL' in str(captured.value)


def test_real_mode_builds_the_fixed_teacher_and_worker_models(tmp_path, monkeypatch):
    configure_real(monkeypatch)
    monkeypatch.setenv('GOALTREE_TEACHER_BASE_URL', 'https://ark.cn-beijing.volces.com/api/v3')
    monkeypatch.setenv('GOALTREE_WORKER_BASE_URL', 'https://api.siliconflow.cn/v1')
    app = Workbench(tmp_path, model_factory=RoleModel, workflow_offline=False,
                    harness_profile='workbench', shell_backend='host')
    teacher, worker, roles = app._workflow_clients(app.model)
    assert roles['configured'] is True
    assert teacher.model == 'deepseek-v4-1-flash-261017'
    assert worker.model == 'Qwen/Qwen3.5-4B'
    assert teacher.chat_options['thinking'] == {'type': 'disabled'}
    assert worker.chat_options['enable_thinking'] is False


def test_retail_task_uses_workflow_credentials_without_a_default_chat_key(tmp_path, monkeypatch):
    class UnconfiguredChat(RoleModel):
        api_key = ''

    configure_real(monkeypatch)
    app = Workbench(tmp_path, model_factory=UnconfiguredChat, workflow_offline=False,
                    harness_profile='workbench', shell_backend='host')
    agent = app._build_agent('', 'ask', 6, workflow={'family': FAMILY})
    assert agent.model_client.model == 'Qwen/Qwen3.5-4B'
    with pytest.raises(RequestError, match='API Key'):
        app._build_agent('', 'ask', 6)
