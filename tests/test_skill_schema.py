"""The P2 skill record schema rejects executable escape hatches."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kernel.skill_schema import validate_skill_body  # noqa: E402


def _body():
    return {
        'description': 'Fix one failing module through the real test command.',
        'applicability': {
            'task_types': ['single_file_repair'],
            'path_patterns': ['*.py'],
            'tool_names': ['read_file', 'write_file', 'run_shell'],
        },
        'preconditions': ['the tests are visible and frozen'],
        'steps': [
            {'tool': 'read_file', 'args': {'path': 'demo.py'}},
            {'tool': 'write_file', 'args': {'path': 'demo.py', 'content': '<full file>'}},
            {'tool': 'run_shell', 'args': {'command': 'python -B -m unittest discover -v'}},
        ],
        'verify': 'python -B -m unittest discover -v',
        'failure_conditions': ['the verification output changes the workspace'],
        'source_trace': {'run_id': 'run_1', 'task_id': 'task_1', 'trace_sha256': 'a' * 64},
        'independent_test': {'task_id': 'task_2', 'run_id': 'run_2', 'passed': True},
    }


def test_valid_skill_body_is_canonical():
    result = validate_skill_body(_body())
    assert result['steps'][0] == {'tool': 'read_file', 'args': {'path': 'demo.py'}}
    assert result['source_trace']['run_id'] == 'run_1'
    assert result['independent_test']['passed'] is True
    assert 'prompt_hint' not in result


def test_prompt_hint_is_optional_and_bounded():
    body = {**_body(), 'prompt_hint': 'Keep the existing imports and signature.'}
    assert validate_skill_body(body)['prompt_hint'] == 'Keep the existing imports and signature.'
    with pytest.raises(ValueError, match='prompt_hint'):
        validate_skill_body({**_body(), 'prompt_hint': 'x' * 401})


def test_missing_or_unknown_fields_are_rejected():
    for key in ('verify', 'failure_conditions', 'independent_test'):
        body = _body()
        body.pop(key)
        with pytest.raises(ValueError):
            validate_skill_body(body)
    with pytest.raises(ValueError):
        validate_skill_body({**_body(), 'script': 'rm -rf /'})


def test_steps_are_templates_not_scripts():
    body = _body()
    body['steps'] = ['just do it']
    with pytest.raises(ValueError):
        validate_skill_body(body)
    body = _body()
    body['steps'][0] = {'tool': 'write_file', 'args': 'raw string'}
    with pytest.raises(ValueError):
        validate_skill_body(body)


def test_independent_test_must_be_an_explicit_boolean_result():
    body = _body()
    body['independent_test'] = {'task_id': 'task_2', 'run_id': 'run_2', 'passed': 'yes'}
    with pytest.raises(ValueError):
        validate_skill_body(body)


def _seed(store):
    return store.observe('seed', category='run', session_id='session', goal_id='goal',
                         task_id='task_a', run_id='seed', outcome='passed',
                         observation='host-observed outcome')


def test_evolution_store_accepts_the_rich_skill_and_keeps_validation(tmp_path):
    from kernel.evolution import EvolutionStore

    store = EvolutionStore(tmp_path)
    assert store.payload('skill', _body())['verify'] == 'python -B -m unittest discover -v'
    with pytest.raises(ValueError):
        store.payload('skill', {**_body(), 'script': 'rm -rf /'})
    with pytest.raises(ValueError):
        store.payload('skill', {k: v for k, v in _body().items() if k != 'verify'})


def test_rich_skill_activation_requires_a_passed_independent_test(tmp_path):
    from kernel.evolution import EvolutionStore

    store = EvolutionStore(tmp_path)
    source = _seed(store)
    body = _body()
    body['independent_test'] = {'task_id': 'task_2', 'run_id': 'run_2', 'passed': False}
    item = store.propose('skill', 'rich', body, [source['id']],
                         goal_id='goal', session_id='session')
    with pytest.raises(ValueError, match='independent_test'):
        store.activate(item['id'], 1, reviewer='operator')


def test_rich_skill_still_needs_transfer_evidence_on_another_task(tmp_path):
    from kernel.evolution import EvolutionStore

    store = EvolutionStore(tmp_path)
    source = _seed(store)
    item = store.propose('skill', 'rich', _body(), [source['id']],
                         goal_id='goal', session_id='session')
    with pytest.raises(ValueError, match='different task'):
        store.activate(item['id'], 1, reviewer='operator')
    store.expose(item['id'], 1, run_id='new', session_id='session',
                 goal_id='goal', task_id='task_b', trial=True)
    accepted = store.observe('accept:new', category='acceptance', session_id='session',
                             goal_id='goal', task_id='task_b', run_id='new',
                             outcome='passed', observation='Operator verified the task')
    store.settle(accepted)
    assert store.transfer_passed(item)
    assert store.activate(item['id'], 1, reviewer='operator')['status'] == 'active'
