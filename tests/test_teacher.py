"""Teacher guidance stays off unless a host explicitly injects a client."""
import json

import pytest

from pico.teacher import TeacherDenied, TeacherDisabled, TeacherRequest, TeacherService


def _request(**overrides):
    values = {
        'task_id': 'task_1',
        'failure_class': 'output_format',
        'goal_constraints': ('do not edit tests',),
        'evidence': ({'source': 'run:1', 'content': 'tests failed at clamp',
                      'level': 'general'},),
        'allowed_level': 'general',
        'max_output_tokens': 400,
    }
    values.update(overrides)
    return TeacherRequest(**values)


def test_teacher_is_disabled_by_default():
    service = TeacherService()
    assert service.enabled is False
    with pytest.raises(TeacherDisabled):
        service.request(_request())
    assert service.calls == 0


def test_teacher_denies_core_evidence_before_any_call():
    prompts = []
    service = TeacherService(lambda prompt, limit: prompts.append(prompt) or '{}', enabled=True)
    with pytest.raises(TeacherDenied):
        service.request(_request(evidence=(
            {'source': 'secret.txt', 'content': 'api key', 'level': 'core'},)))
    assert prompts == []
    with pytest.raises(TeacherDenied):
        service.request(_request(allowed_level='core'))
    assert prompts == []


def test_teacher_returns_a_validated_response():
    captured = {}

    def complete(prompt, limit):
        captured['prompt'] = prompt
        captured['limit'] = limit
        return json.dumps({
            'hypothesis': 'the lower bound was not returned',
            'revised_actions': [{'tool': 'write_file', 'args': {'path': 'clamp.py'}}],
            'verification_conditions': ['run the frozen tests'],
            'confidence': 'high',
        })

    service = TeacherService(complete, enabled=True)
    response = service.request(_request())
    assert response.confidence == 'high'
    assert response.revised_actions[0]['tool'] == 'write_file'
    assert captured['limit'] == 400
    assert 'output_format' in captured['prompt']
    assert 'api key' not in captured['prompt']
    assert service.calls == 1


def test_teacher_rejects_invalid_responses_and_configuration():
    service = TeacherService(lambda prompt, limit: 'not json', enabled=True)
    with pytest.raises(ValueError):
        service.request(_request())
    with pytest.raises(ValueError):
        TeacherService(max_level='core')
    with pytest.raises(ValueError):
        TeacherService(max_level='secret')
