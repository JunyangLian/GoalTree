"""Desktop model endpoints persisted outside the workspace.

The app has three roles: the main chat model, the Teacher used for workflow
drafting, and the Student (Worker) used for local judgment. Settings are stored
in ``%LOCALAPPDATA%\\GoalTree\\models.json`` and applied to environment variables
so the existing provider/role code picks them up without a restart.
"""
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from .cli import (DEFAULT_ANTHROPIC_BASE_URL, DEFAULT_ANTHROPIC_MODEL,
                  DEFAULT_DEEPSEEK_BASE_URL, DEFAULT_DEEPSEEK_MODEL,
                  DEFAULT_OPENAI_BASE_URL, DEFAULT_OPENAI_MODEL)
from .model_registry import (
    POOL_SCHEMA_VERSION,
    ModelRegistryStore,
    default_models_json_path,
)

PROVIDERS = ('openai', 'anthropic', 'deepseek')
DEFAULT_PROVIDER = 'deepseek'
FORMATS = ('chat_completions', 'responses')
TEACHER_DEFAULT_MODEL = 'deepseek-v4-1-flash-261017'
WORKER_DEFAULT_MODEL = 'Qwen/Qwen3.5-4B'

MAIN_FIELDS = {
    'openai': ('KERNEL_OPENAI_MODEL', 'KERNEL_OPENAI_API_BASE', 'KERNEL_OPENAI_API_KEY'),
    'anthropic': ('KERNEL_ANTHROPIC_MODEL', 'KERNEL_ANTHROPIC_API_BASE', 'KERNEL_ANTHROPIC_API_KEY'),
    'deepseek': ('KERNEL_DEEPSEEK_MODEL', 'KERNEL_DEEPSEEK_API_BASE', 'KERNEL_DEEPSEEK_API_KEY'),
}
MAIN_DEFAULTS = {
    'openai': (DEFAULT_OPENAI_MODEL, DEFAULT_OPENAI_BASE_URL),
    'anthropic': (DEFAULT_ANTHROPIC_MODEL, DEFAULT_ANTHROPIC_BASE_URL),
    'deepseek': (DEFAULT_DEEPSEEK_MODEL, DEFAULT_DEEPSEEK_BASE_URL),
}
ROLE_FIELDS = {
    'teacher': ('GOALTREE_TEACHER_MODEL', 'GOALTREE_TEACHER_BASE_URL', 'GOALTREE_TEACHER_KEY'),
    'student': ('GOALTREE_WORKER_MODEL', 'GOALTREE_WORKER_BASE_URL', 'GOALTREE_WORKER_KEY'),
}
ROLE_DEFAULTS = {'teacher': TEACHER_DEFAULT_MODEL, 'student': WORKER_DEFAULT_MODEL}


def config_path(workbench=None):
    if workbench is not None and getattr(workbench, 'models_path', None):
        return Path(workbench.models_path)
    return default_models_json_path()


def load(workbench=None):
    try:
        value = json.loads(config_path(workbench).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean(value, limit):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('模型设置必须是文本。')
    value = value.strip()
    if len(value) > limit:
        raise ValueError('模型设置过长。')
    return value


def _check_url(value):
    if not value:
        return ''
    parts = urlsplit(value)
    if parts.scheme == 'https' and parts.netloc:
        return value
    if parts.scheme == 'http' and parts.hostname in {'127.0.0.1', 'localhost', '::1'}:
        return value
    raise ValueError('接口地址必须是 https，或本机 http://127.0.0.1。')


def _current(provider):
    model_env, base_env, key_env = MAIN_FIELDS[provider]
    model_default, base_default = MAIN_DEFAULTS[provider]
    return {
        'model': os.environ.get(model_env, '').strip() or model_default,
        'base_url': os.environ.get(base_env, '').strip() or base_default,
        'key': os.environ.get(key_env, '').strip(),
    }


def snapshot(workbench=None):
    provider = os.environ.get('KERNEL_PROVIDER', DEFAULT_PROVIDER).strip() or DEFAULT_PROVIDER
    if provider not in PROVIDERS:
        provider = DEFAULT_PROVIDER
    main = _current(provider)
    result = {
        'main': {
            'provider': provider,
            'model': main['model'],
            'base_url': main['base_url'],
            'api_format': os.environ.get('KERNEL_OPENAI_API_FORMAT', '').strip() or 'chat_completions',
            'has_key': bool(main['key']),
        },
        'privacy_enabled': bool(workbench and workbench.privacy_store.enabled),
    }
    for role, (_, _, key_env) in ROLE_FIELDS.items():
        result[role] = {
            'model': os.environ.get(ROLE_FIELDS[role][0], '').strip() or ROLE_DEFAULTS[role],
            'base_url': os.environ.get(ROLE_FIELDS[role][1], '').strip(),
            'has_key': bool(os.environ.get(key_env, '').strip()),
        }
    reg = getattr(workbench, 'model_registry', None)
    if reg is None:
        reg = ModelRegistryStore(config_path(workbench))
    result['pool'] = reg.public_view()
    return result


def _validated(payload, previous):
    if not isinstance(payload, dict):
        raise ValueError('模型设置格式不正确。')
    old_main = previous.get('main') if isinstance(previous.get('main'), dict) else {}
    old_roles = {role: previous.get(role) if isinstance(previous.get(role), dict) else {}
                 for role in ROLE_FIELDS}
    main = payload.get('main')
    if not isinstance(main, dict):
        raise ValueError('缺少通用对话模型设置。')
    provider = _clean(main.get('provider'), 40) or DEFAULT_PROVIDER
    if provider not in PROVIDERS:
        raise ValueError('不支持的服务类型。')
    api_format = _clean(main.get('api_format'), 40) or 'chat_completions'
    if api_format not in FORMATS:
        raise ValueError('不支持的接口格式。')
    current = _current(provider)
    same_provider = old_main.get('provider') == provider
    key = (_clean(main.get('api_key'), 500)
           or (old_main.get('api_key') if same_provider else '')
           or current['key'])
    settings = {
        'main': {
            'provider': provider,
            'model': _clean(main.get('model'), 300),
            'base_url': _check_url(_clean(main.get('base_url'), 2000)),
            'api_key': key,
            'api_format': api_format,
        }
    }
    for role in ROLE_FIELDS:
        block = payload.get(role)
        if role == 'teacher' and block is None:
            # The desktop UI merges the chat and Teacher roles.
            settings[role] = {
                'model': settings['main']['model'],
                'base_url': settings['main']['base_url'],
                'api_key': settings['main']['api_key'],
            }
            continue
        if not isinstance(block, dict):
            raise ValueError('缺少%s模型设置。' % ('Teacher' if role == 'teacher' else 'Student'))
        old = old_roles[role]
        _, _, key_env = ROLE_FIELDS[role]
        role_key = (_clean(block.get('api_key'), 500) or old.get('api_key')
                    or os.environ.get(key_env, '').strip())
        settings[role] = {
            'model': _clean(block.get('model'), 300),
            'base_url': _check_url(_clean(block.get('base_url'), 2000)),
            'api_key': role_key,
        }
    return settings


def _set(name, value):
    if value:
        os.environ[name] = value
    else:
        os.environ.pop(name, None)


def _apply_env(settings):
    main = settings['main']
    provider = main['provider']
    model_env, base_env, key_env = MAIN_FIELDS[provider]
    os.environ['KERNEL_PROVIDER'] = provider
    _set(model_env, main['model'])
    _set(base_env, main['base_url'])
    _set(key_env, main['api_key'])
    if provider == 'openai':
        os.environ['KERNEL_OPENAI_API_FORMAT'] = main['api_format']
    for role, (role_model, role_base, role_key) in ROLE_FIELDS.items():
        _set(role_model, settings[role]['model'])
        _set(role_base, settings[role]['base_url'])
        _set(role_key, settings[role]['api_key'])


def _apply_privacy(workbench, settings):
    main = settings['main']
    base_url = main['base_url'] or MAIN_DEFAULTS[main['provider']][1]
    try:
        if workbench.privacy_store.enabled:
            workbench.privacy_store.add_model_destination(base_url)
    except Exception:
        logging.exception('could not update privacy destination for the model endpoint')


def save_and_apply(workbench, payload):
    previous_doc = load(workbench)
    settings = _validated(payload, previous_doc)
    names = {'KERNEL_PROVIDER', 'KERNEL_OPENAI_API_FORMAT',
             *(name for group in MAIN_FIELDS.values() for name in group),
             *(name for group in ROLE_FIELDS.values() for name in group)}
    previous = {name: os.environ.get(name) for name in names}
    try:
        _apply_env(settings)
        workbench.reload_model()
    except Exception:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        raise
    reg = getattr(workbench, 'model_registry', None)
    if reg is None:
        reg = ModelRegistryStore(config_path(workbench))
    reg.migrate_legacy_dict(settings)
    reg.save(record_revision=True, note='legacy_save_and_apply')
    _apply_privacy(workbench, settings)
    result = snapshot(workbench)
    result['ok'] = True
    return result


def apply_saved(workbench):
    settings = load(workbench)
    if not settings:
        return False
    if settings.get('schema_version') == POOL_SCHEMA_VERSION:
        reg = getattr(workbench, 'model_registry', None) or ModelRegistryStore(config_path(workbench))
        settings_for_env = reg.build_legacy_mirror()
    else:
        settings_for_env = settings
    try:
        validated = _validated(settings_for_env, settings_for_env)
    except ValueError:
        logging.exception('saved model settings are invalid; keeping environment defaults')
        return False
    names = {'KERNEL_PROVIDER', 'KERNEL_OPENAI_API_FORMAT',
             *(name for group in MAIN_FIELDS.values() for name in group),
             *(name for group in ROLE_FIELDS.values() for name in group)}
    previous = {name: os.environ.get(name) for name in names}
    try:
        _apply_env(validated)
        workbench.reload_model()
    except Exception:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        logging.exception('saved model settings could not be applied')
        return False
    _apply_privacy(workbench, validated)
    return True
