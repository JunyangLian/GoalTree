"""Teacher guidance contract (P2). Disabled by default; no provider is bundled.

There is deliberately no API-key lookup, environment fallback or network client
in this module. A host that wants Teacher guidance must pass an explicit caller
and set ``enabled=True``. Requests are checked against the privacy levels before
anything leaves the process, and a response is advice only: it must still pass
real execution verification before it can enter a skill/SFT pool.
"""
import json
from dataclasses import dataclass

from .privacy import LEVELS


class TeacherDisabled(RuntimeError):
    """Raised when guidance is requested without an explicit host opt-in."""


class TeacherDenied(RuntimeError):
    """Raised when the request would cross the configured privacy boundary."""


@dataclass(frozen=True)
class TeacherRequest:
    task_id: str
    failure_class: str
    goal_constraints: tuple = ()
    evidence: tuple = ()
    allowed_level: str = 'general'
    max_output_tokens: int = 800


@dataclass(frozen=True)
class TeacherResponse:
    hypothesis: str
    revised_actions: tuple = ()
    verification_conditions: tuple = ()
    confidence: str = 'low'


def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    if len(value) > limit:
        raise ValueError(f'{name} exceeds {limit} characters')
    return value.strip()


def _string_list(value, name, limit, item_limit, allow_empty=False):
    if not isinstance(value, (list, tuple)) or len(value) > limit:
        raise ValueError(f'{name} must contain at most {limit} items')
    if not value and not allow_empty:
        raise ValueError(f'{name} must contain at least one item')
    return tuple(_text(item, name + ' item', item_limit) for item in value)


class TeacherService:
    """Validated request/response boundary around an injected completion caller."""

    def __init__(self, complete=None, *, enabled=False, max_level='general'):
        if max_level not in LEVELS or max_level == 'core':
            raise ValueError('Teacher max_level must be public/general/sensitive; core is never external')
        self._complete = complete
        self._enabled = bool(enabled)
        self.max_level = max_level
        self.calls = 0

    @property
    def enabled(self):
        return self._enabled and self._complete is not None

    def _check_request(self, request):
        if not isinstance(request, TeacherRequest):
            raise TypeError('Teacher request must be a TeacherRequest')
        if request.allowed_level not in LEVELS:
            raise ValueError('allowed_level must be one of ' + '/'.join(LEVELS))
        if request.allowed_level == 'core':
            raise TeacherDenied('core content is never sent to a Teacher')
        if LEVELS.index(request.allowed_level) > LEVELS.index(self.max_level):
            raise TeacherDenied('requested level exceeds the configured Teacher maximum')
        if not 1 <= int(request.max_output_tokens) <= 4000:
            raise ValueError('max_output_tokens must be between 1 and 4000')
        _text(request.task_id, 'task_id', 200)
        _text(request.failure_class, 'failure_class', 80)
        for constraint in (request.goal_constraints or ()):
            _text(constraint, 'goal constraint', 600)
        evidence = request.evidence if isinstance(request.evidence, (list, tuple)) else ()
        if len(evidence) > 16:
            raise ValueError('evidence must contain at most 16 items')
        total = 0
        for item in evidence:
            if not isinstance(item, dict):
                raise ValueError('each evidence item must be an object')
            level = item.get('level')
            if level not in LEVELS:
                raise ValueError('each evidence item needs an explicit privacy level')
            if level == 'core':
                raise TeacherDenied('core evidence is never sent to a Teacher')
            if LEVELS.index(level) > LEVELS.index(request.allowed_level):
                raise TeacherDenied('evidence level exceeds the request allowance')
            total += len(_text(item.get('content'), 'evidence content', 4000))
        if total > 8000:
            raise ValueError('evidence content exceeds the total budget')

    def request(self, request):
        if not self.enabled:
            raise TeacherDisabled('Teacher guidance is disabled; pass enabled=True and an explicit client')
        self._check_request(request)
        payload = {
            'task_id': request.task_id,
            'failure_class': request.failure_class,
            'goal_constraints': list(request.goal_constraints),
            'evidence': list(request.evidence),
            'allowed_level': request.allowed_level,
        }
        prompt = ('You are a Teacher reviewing one failed coding run. '
                  'Return only a JSON object with hypothesis, revised_actions, '
                  'verification_conditions and confidence (low/medium/high). '
                  'Never claim a verification result you did not observe.\n\n'
                  + json.dumps(payload, ensure_ascii=False))
        raw = self._complete(prompt, request.max_output_tokens)
        self.calls += 1
        return self._parse(raw)

    @staticmethod
    def _parse(raw):
        text = str(raw or '').strip()
        if text.startswith('```'):
            text = text.strip('`').strip()
            if text.startswith('json'):
                text = text[4:].strip()
        try:
            data = json.loads(text)
        except ValueError:
            start, end = text.find('{'), text.rfind('}')
            if start < 0 or end <= start:
                raise ValueError('Teacher response is not a JSON object')
            data = json.loads(text[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError('Teacher response must be a JSON object')
        confidence = data.get('confidence', 'low')
        if confidence not in {'low', 'medium', 'high'}:
            raise ValueError('confidence must be low/medium/high')
        actions = data.get('revised_actions', [])
        if not isinstance(actions, list) or len(actions) > 8 or any(not isinstance(a, dict) for a in actions):
            raise ValueError('revised_actions must be at most 8 objects')
        return TeacherResponse(
            hypothesis=_text(data.get('hypothesis'), 'hypothesis', 4000),
            revised_actions=tuple(actions),
            verification_conditions=_string_list(data.get('verification_conditions', []),
                                                 'verification_conditions', 8, 600,
                                                 allow_empty=True),
            confidence=confidence,
        )
