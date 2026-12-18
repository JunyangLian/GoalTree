"""Agent 运行时核心逻辑。

Kernel 就是包在模型外面的控制循环：负责组 prompt、解析模型输出、
校验并执行工具、写 trace、更新工作记忆，以及在合适的时候停下来。
"""

import json
import hashlib
import os
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from . import checkpoint as checkpointlib
from .features import memory as memorylib
from . import security as securitylib
from .context_manager import ContextManager


def _truncate_values(value, cap):
    if isinstance(value, str):
        return value[:cap]
    if isinstance(value, list):
        return [_truncate_values(item, cap) for item in value]
    if isinstance(value, dict):
        return {key: _truncate_values(item, cap) for key, item in value.items()}
    return value


def _slim_task(task):
    keep = ('id', 'title', 'status', 'revision', 'parent_id', 'depends_on',
            'kind', 'verification_mode')
    return {key: task[key] for key in keep if key in task}


def compact_goal_context(value, limit):
    """Keep the scoped goal state valid JSON while fitting the character budget."""
    import copy
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    for cap in (600, 300, 150, 80):
        text = json.dumps(_truncate_values(copy.deepcopy(value), cap), ensure_ascii=False)
        if len(text) <= limit:
            return text
    if isinstance(value, dict):
        slim = {}
        for key in ('mode', 'goal', 'task', 'existing_tasks', 'dependencies',
                    'ancestors', 'remaining_tool_budget'):
            if key not in value:
                continue
            item = value[key]
            if key in ('goal', 'task') and isinstance(item, dict):
                slim[key] = _slim_task(item)
            elif key in ('existing_tasks', 'dependencies', 'ancestors') and isinstance(item, list):
                slim[key] = [_slim_task(row) if isinstance(row, dict) else row
                             for row in item[:50]]
            else:
                slim[key] = item
        text = json.dumps(slim, ensure_ascii=False)
        if len(text) <= limit:
            return text
        minimal = {'mode': value.get('mode')}
        for key in ('goal', 'task'):
            if isinstance(value.get(key), dict):
                minimal[key] = {'id': value[key].get('id'), 'title': value[key].get('title')}
        minimal['existing_tasks'] = [
            {'id': row.get('id'), 'title': row.get('title')}
            for row in value.get('existing_tasks', [])[:50] if isinstance(row, dict)]
        text = json.dumps(minimal, ensure_ascii=False)
    return text
from .checkpoint import CHECKPOINT_NONE_STATUS
from .prompt_prefix import build_prompt_prefix, tool_signature
from .run_store import RunStore
from .security import REDACTED_VALUE
from .privacy_runtime import private_run, private_tool
from .privacy import PrivacyDenied
from .session_store import SessionStore
from .tool_context import ToolContext
from .tool_executor import ToolExecutor
from .environment import EnvironmentProfile, validate_tool_arguments
from .output_store import ToolOutputStore, MAX_READ_CHARS
from . import tools as toolkit
from .workspace import IGNORED_PATH_NAMES, MAX_HISTORY, WorkspaceContext, clip, now

DEFAULT_SHELL_ENV_ALLOWLIST = (
    "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "PWD", "SHELL",
    "TERM", "TMPDIR", "TMP", "TEMP", "USER",
    # Windows 子进程（含 Python 的随机数初始化）需要系统目录信息。
    "SYSTEMROOT", "WINDIR",
)
DEFAULT_FEATURE_FLAGS = {
    "memory": True,
    "relevant_memory": True,
    "context_reduction": True,
    "prompt_cache": True,
}
DURABLE_MEMORY_INTENT_PATTERN = re.compile(r"(?i)\b(capture|remember|save|store|persist|note)\b")
DURABLE_MEMORY_INTENT_ZH_PATTERN = re.compile(r"(记住|保存|记录|沉淀|长期记忆|持久记忆)")
DURABLE_MEMORY_LINE_PATTERNS = (
    ("project-conventions", re.compile(r"(?i)^Project convention:\s*(.+)$")),
    ("key-decisions", re.compile(r"(?i)^Decision:\s*(.+)$")),
    ("dependency-facts", re.compile(r"(?i)^Dependency:\s*(.+)$")),
    ("user-preferences", re.compile(r"(?i)^Preference:\s*(.+)$")),
    ("project-conventions", re.compile(r"^项目约定：\s*(.+)$")),
    ("key-decisions", re.compile(r"^决策：\s*(.+)$")),
    ("dependency-facts", re.compile(r"^依赖：\s*(.+)$")),
    ("user-preferences", re.compile(r"^偏好：\s*(.+)$")),
)
SECRET_SHAPED_TEXT_PATTERN = re.compile(r"(?i)(\b(api[_ -]?key|token|secret|password)\b|sk-[A-Za-z0-9_-]{6,})")

__all__ = ["Kernel", "SessionStore"]


class Kernel:
    def __init__(
        self,
        model_client,
        workspace,
        session_store,
        session=None,
        run_store=None,
        approval_policy="ask",
        max_steps=6,
        max_new_tokens=512,
        depth=0,
        max_depth=1,
        read_only=False,
        shell_env_allowlist=None,
        secret_env_names=None,
        feature_flags=None,
        allowed_tools=None,
        verification_command=None,
        shell_backend="host",
        native_input_budget=32768,
        native_context_window=65536,
        harness_profile='classic',
        embedding_mode='off',
        persist_session=True,
        network_route='environment',
        environment=None,
        wire_protocol='auto',
        scientific_verification=True,
        compact_prompt=False,
        auto_verify_after_write=False,
        structured_repair_path=None,
        small_model_executor=False,
        small_model_rounds=3,
        small_model_reference_paths=None,
        skill_hints=None,
    ):
        if environment is not None and not isinstance(environment, EnvironmentProfile):
            raise TypeError('environment must be an EnvironmentProfile or None')
        if wire_protocol not in {'auto', 'text', 'native'}:
            raise ValueError('wire_protocol must be auto, text or native')
        self.environment = environment
        self.requested_wire_protocol = wire_protocol
        self.effective_wire_protocol = ''
        self.model_client = model_client
        self.workspace = workspace
        self.root = Path(workspace.repo_root)
        self.model_client.privacy_root = self.root
        if harness_profile not in {'classic', 'workbench'}:
            raise ValueError('Unknown harness profile')
        self.harness_profile = harness_profile
        from .control import Cancellation
        self.cancellation = Cancellation()
        self.embedding_mode = embedding_mode
        if network_route not in {'environment', 'direct'}:
            raise ValueError('Unknown network route')
        self.network_route = network_route
        if hasattr(model_client, 'network_route'):
            model_client.network_route = network_route
        self.session_store = session_store
        self.approval_policy = approval_policy
        self.max_steps = max_steps
        self.max_new_tokens = max_new_tokens
        from .context_tokens import policy_for_client
        self.native_context_policy = policy_for_client(model_client, native_input_budget, native_context_window)
        self.depth = depth
        self.max_depth = max_depth
        self.read_only = read_only
        if verification_command is not None and (not isinstance(verification_command, str) or not verification_command.strip()):
            raise ValueError('verification_command must be a non-empty string or None')
        self.verification_command = verification_command.strip() if verification_command else None
        # Enables the science-constraint gate in the loop (inert unless the
        # instruction states an explicit statistical requirement).
        self.scientific_verification = bool(scientific_verification)
        # Opt-in prompt profile for 1.5B-3B models. Default off: the classic
        # prefix and therefore big-model behaviour are unchanged.
        self.compact_prompt = bool(compact_prompt)
        # Opt-in scaffold: after a successful edit, run the configured
        # verification command and show its real output to the model. This does
        # not mark the task complete; the completion gate still needs exit 0.
        self.auto_verify_after_write = bool(auto_verify_after_write)
        # Opt-in structured repair: when the reply is plain code instead of a
        # tool call, treat the fenced block as this file's full content.
        self.structured_repair_path = structured_repair_path
        # Opt-in small-model executor: host-driven rounds that rebuild the
        # request from the current file and the real verification output instead
        # of replaying the conversation. It needs a target file and a real
        # verification command; otherwise "success" would be unverifiable.
        self.small_model_executor = bool(small_model_executor)
        if self.small_model_executor:
            if not self.structured_repair_path:
                raise ValueError('small_model_executor requires structured_repair_path')
            if not self.verification_command:
                raise ValueError('small_model_executor requires verification_command')
            self.auto_verify_after_write = True
        if int(small_model_rounds) < 1:
            raise ValueError('small_model_rounds must be at least 1')
        self.small_model_rounds = int(small_model_rounds)
        self.small_model_reference_paths = tuple(
            str(path) for path in (small_model_reference_paths or ()) if str(path).strip())
        self.skill_hints = tuple(
            str(hint).strip() for hint in (skill_hints or ()) if str(hint).strip())
        if len(self.skill_hints) > 4 or any(len(hint) > 400 for hint in self.skill_hints):
            raise ValueError('skill_hints must contain at most 4 hints of at most 400 characters')
        if shell_backend not in {"host", "appcontainer"}:
            raise ValueError("shell_backend must be host or appcontainer")
        if shell_backend == "appcontainer":
            from .windows_sandbox import VERIFY
            if self.verification_command != VERIFY:
                raise ValueError("AppContainer requires the exact approved unittest verification command")
        self.shell_backend = shell_backend
        self.last_verification = {}
        self.last_auto_verify = {}
        self.shell_env_allowlist = tuple(shell_env_allowlist or DEFAULT_SHELL_ENV_ALLOWLIST)
        self.secret_env_names = {str(name).upper() for name in (secret_env_names or ())}
        self.feature_flags = dict(DEFAULT_FEATURE_FLAGS)
        if feature_flags:
            self.feature_flags.update({str(key): bool(value) for key, value in feature_flags.items()})
        self.allowed_tools = self._normalize_allowed_tools(allowed_tools)
        self.run_store = run_store or RunStore(Path(workspace.repo_root) / ".kernel" / "runs")
        self.session = session or {
            "id": datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6],
            "created_at": now(),
            "workspace_root": workspace.repo_root,
            "history": [],
            "memory": memorylib.default_memory_state(),
        }
        self._ensure_session_shape()
        self.tool_outputs = ToolOutputStore(self.root, self.session['id'])
        self.memory = memorylib.LayeredMemory(
            self.session.setdefault("memory", memorylib.default_memory_state()),
            workspace_root=self.root,
        )
        self.memory.session_id = self.session['id']
        from .operations import OperationJournal
        self.operations = OperationJournal(self.root)
        # Set when the host itself blocks a risky action (unresolved journal row
        # or a changed approval snapshot). A final answer must not claim success
        # while the requested effect is not confirmed.
        self.blocked_operation = None
        self.capabilities = None
        self.evidence = None
        self.current_task_state = None
        if harness_profile == 'workbench':
            from .evidence import EvidenceStore, restore_session
            from .workbench import Capabilities
            self.evidence = EvidenceStore(self.root)
            restore_session(self)
            self.capabilities = Capabilities(self, embedding_mode)
            self.evidence.path_filter = self.capabilities.allowed_path
            self.workspace.project_docs = {k: v for k, v in self.workspace.project_docs.items() if self.capabilities.allowed_path(k)}
            self.memory.retriever = self.capabilities.index
            if hasattr(self.model_client, 'stream'):
                self.model_client.stream = True
                self.model_client.cancellation = self.cancellation
        self.session["memory"] = self.memory.to_dict()
        self.tools = self.build_tools()
        self._register_output_reader()
        self.tools = self._apply_tool_allowlist(self.tools)
        if self.shell_backend == "appcontainer" and "run_shell" in self.tools:
            self.tools["run_shell"] = {**self.tools["run_shell"], "command_allowlist": [self.verification_command]}
        self.tool_executor = ToolExecutor(self)
        self.prefix_state = self.build_prefix()
        self.prefix = self.prefix_state.text
        self.context_manager = ContextManager(self)
        self.resume_state = self.evaluate_resume_state()
        self.session_path = self.session_store.save(self.session) if persist_session else self.session_store.path(self.session['id'])
        self.current_task_state = None
        self.current_run_dir = None
        self.last_prompt_metadata = {}
        self.last_completion_metadata = {}
        self.last_durable_promotions = []
        self.last_durable_rejections = []
        self.last_durable_superseded = []
        self._last_tool_result_metadata = {}
        self._last_prefix_refresh = {
            "workspace_changed": False,
            "prefix_changed": False,
        }

    @classmethod
    def from_session(cls, model_client, workspace, session_store, session_id, **kwargs):
        return cls(
            model_client=model_client,
            workspace=workspace,
            session_store=session_store,
            session=session_store.load(session_id),
            **kwargs,
        )

    def _ensure_session_shape(self):
        self.session.setdefault("history", [])
        self.session.setdefault("memory", memorylib.default_memory_state())
        checkpoints = self.session.setdefault("checkpoints", {})
        if not isinstance(checkpoints, dict):
            checkpoints = {}
            self.session["checkpoints"] = checkpoints
        checkpoints.setdefault("current_id", "")
        checkpoints.setdefault("items", {})
        runtime_identity = self.session.setdefault("runtime_identity", {})
        if not isinstance(runtime_identity, dict):
            self.session["runtime_identity"] = {}
        resume_state = self.session.setdefault("resume_state", {})
        if not isinstance(resume_state, dict):
            self.session["resume_state"] = {}

    def current_runtime_identity(self):
        return checkpointlib.current_runtime_identity(self)

    def checkpoint_state(self):
        return checkpointlib.checkpoint_state(self)

    def current_checkpoint(self):
        return checkpointlib.current_checkpoint(self)

    def invalidate_stale_memory(self):
        invalidated = self.memory.invalidate_stale_file_summaries()
        self.session["memory"] = self.memory.to_dict()
        return invalidated

    def evaluate_resume_state(self):
        return checkpointlib.evaluate_resume_state(self)

    def render_checkpoint_text(self):
        return checkpointlib.render_checkpoint_text(self)

    def render_resume_evidence(self):
        return checkpointlib.resume_evidence(self)

    @staticmethod
    def remember(bucket, item, limit):
        if not item:
            return
        if item in bucket:
            bucket.remove(item)
        bucket.append(item)
        del bucket[:-limit]

    def build_tools(self):
        tools = toolkit.build_tool_registry(self.tool_context())
        if self.capabilities:
            tools.update(self.capabilities.registry())
            for name in ('write_file', 'patch_file'):
                tools[name]['run'] = lambda args, name=name: self.capabilities.legacy_edit(name, args)
        return tools

    def _register_output_reader(self):
        if self.environment is None or self.evidence is not None:
            return
        if 'read_tool_output' in self.tools:
            raise ValueError('read_tool_output is a reserved host tool name')
        schema = {
            'type': 'object',
            'properties': {
                'output_id': {'type': 'string'},
                'offset': {'type': 'integer', 'default': 1, 'minimum': 1},
                'limit': {'type': 'integer', 'default': 4000, 'minimum': 1, 'maximum': MAX_READ_CHARS},
            },
            'required': ['output_id'],
            'additionalProperties': False,
        }
        self.tools['read_tool_output'] = {
            'schema': {'output_id': 'str', 'offset': 'int=1', 'limit': 'int=4000'},
            'json_schema': schema,
            'risky': False,
            'effect': 'read',
            'output_limit': MAX_READ_CHARS + 2000,
            'description': ('Read an earlier truncated tool result from this session by exact character offset. '
                            'This accesses host audit data only and performs no environment action.'),
            'run': self._read_tool_output,
        }

    def _read_tool_output(self, args):
        return json.dumps(self.tool_outputs.read(
            args['output_id'], offset=args.get('offset', 1), limit=args.get('limit', 4000),
        ), ensure_ascii=False)

    def store_tool_output(self, content, tool_name):
        if self.environment is None or self.evidence is not None or 'read_tool_output' not in self.tools:
            return None
        state = self.current_task_state
        # ToolExecutor passes the same fully redacted text used for its preview.
        # Do not redact again here: offsets must share one exact coordinate space.
        return self.tool_outputs.put(
            content, tool=tool_name,
            run_id=getattr(state, 'run_id', ''), total_chars=len(content),
        )

    @staticmethod
    def _normalize_allowed_tools(allowed_tools):
        if allowed_tools is None:
            return None
        normalized = tuple(str(name).strip() for name in allowed_tools)
        if not normalized or any(not name for name in normalized):
            raise ValueError("allowed_tools must be a non-empty sequence of tool names")
        return normalized

    def _apply_tool_allowlist(self, tools):
        if self.allowed_tools is None:
            return tools
        legal_names = toolkit.legal_tool_names() | (set(self.tools) if self.environment is not None else set())
        unknown = [name for name in self.allowed_tools if name not in legal_names]
        if unknown:
            raise ValueError(f"unknown allowed tool: {', '.join(unknown)}")
        allowed = set(self.allowed_tools)
        return {
            name: tool
            for name, tool in tools.items()
            if name in allowed
        }

    def tool_signature(self):
        return tool_signature(self.tools)

    def build_prefix(self):
        return build_prompt_prefix(workspace=self.workspace, tools=self.tools,
                                   verification_command=self.verification_command if not self.read_only else None,
                                   task_executor=getattr(self,'goal_binding',{}).get('mode')=='execute',
                                   environment=self.environment,
                                   compact=self.compact_prompt,
                                   structured_path=self.structured_repair_path)

    def _apply_prefix_state(self, prefix_state):
        self.prefix_state = prefix_state
        self.prefix = prefix_state.text

    def refresh_prefix(self, force=False):
        previous_hash = getattr(getattr(self, "prefix_state", None), "hash", None)
        previous_workspace_fingerprint = getattr(getattr(self, "prefix_state", None), "workspace_fingerprint", None)

        # 工作区事实相对稳定，所以这里按整体刷新；
        # 只有这些事实真的变化了，才重建完整 prefix。
        refreshed_workspace = (WorkspaceContext.build(self.root, repo_root_override=self.root,lightweight=bool(getattr(self.workspace,'planning_only',False))) if self.capabilities
                               else WorkspaceContext.build(self.root))
        if self.capabilities:
            refreshed_workspace.project_docs = {k: v for k, v in refreshed_workspace.project_docs.items() if self.capabilities.allowed_path(k)}
        refreshed_workspace_fingerprint = refreshed_workspace.fingerprint()
        workspace_changed = force or refreshed_workspace_fingerprint != previous_workspace_fingerprint
        if workspace_changed:
            self.workspace = refreshed_workspace

        prefix_state = self.build_prefix() if workspace_changed or force or previous_hash is None else self.prefix_state
        prefix_changed = force or previous_hash != prefix_state.hash
        if prefix_changed:
            self._apply_prefix_state(prefix_state)

        self._last_prefix_refresh = {
            "workspace_changed": workspace_changed,
            "prefix_changed": prefix_changed,
        }
        return dict(self._last_prefix_refresh)

    def memory_text(self):
        return self.memory.render_memory_text()

    def history_text(self):
        history = self.prompt_history()
        if not history:
            return "- empty"

        lines = []
        seen_reads = set()
        recent_start = max(0, len(history) - 6)
        for index, item in enumerate(history):
            recent = index >= recent_start
            if item["role"] == "tool" and item["name"] == "read_file" and not recent:
                path = str(item["args"].get("path", ""))
                if path in seen_reads:
                    continue
                seen_reads.add(path)

            if item["role"] == "tool":
                limit = 900 if recent else 180
                lines.append(f"[tool:{item['name']}] {json.dumps(item['args'], sort_keys=True)}")
                lines.append(clip(item["content"], limit))
            else:
                limit = 900 if recent else 220
                lines.append(f"[{item['role']}] {clip(item['content'], limit)}")

        return clip("\n".join(lines), MAX_HISTORY)

    def feature_enabled(self, name):
        return bool(self.feature_flags.get(str(name), False))

    def prompt(self, user_message):
        prompt, _ = self._build_prompt_and_metadata(user_message)
        return prompt

    def record(self, item):
        if self.evidence:
            self.evidence.event(self.session['id'], getattr(self.current_task_state, 'run_id', ''),
                                'session_record', item)
        self.session["history"].append(self.redact_artifact(item))
        self.session_path = self.session_store.save(self.session)

    def prompt_history(self):
        if not self.capabilities:
            return self.session['history']
        result = []
        for item in self.session['history']:
            if item.get('role') == 'tool':
                paths = list(item.get('source_paths', []))
                if item.get('args', {}).get('path'):
                    paths.append(item['args']['path'])
                if not all(self.capabilities.allowed_path(p) for p in paths):
                    item = {**item, 'content': '[Historical content withheld by current source policy]'}
            result.append(item)
        return result

    @staticmethod
    def looks_sensitive_env_name(name):
        return securitylib.looks_sensitive_env_name(name)

    def is_secret_env_name(self, name):
        return securitylib.is_secret_env_name(name, secret_env_names=self.secret_env_names)

    def configured_secret_env_items(self):
        return securitylib.configured_secret_env_items(secret_env_names=self.secret_env_names)

    def detected_secret_env_items(self):
        return securitylib.detected_secret_env_items(secret_env_names=self.secret_env_names)

    def secret_env_summary(self):
        return securitylib.secret_env_summary(secret_env_names=self.secret_env_names)

    def detected_secret_env_summary(self):
        return securitylib.detected_secret_env_summary(secret_env_names=self.secret_env_names)

    def redact_text(self, text):
        return securitylib.redact_text(text, secret_env_names=self.secret_env_names)

    def redact_artifact(self, value, key=None):
        return securitylib.redact_artifact(value, key=key, secret_env_names=self.secret_env_names)

    def shell_env(self):
        return securitylib.shell_env(allowlist=self.shell_env_allowlist, root=self.root)

    def prompt_metadata(self, user_message, prompt):
        _, metadata = self._build_prompt_and_metadata(user_message)
        return metadata

    def _build_prompt_and_metadata(self, user_message, *, native=False):
        refresh = ({"workspace_changed": False, "prefix_changed": False}
                   if native and getattr(self, "_native_prefix_initialized", False)
                   else self.refresh_prefix())
        if native:
            self._native_prefix_initialized = True
        self.resume_state = self.evaluate_resume_state()
        prompt, metadata = self.context_manager.build(user_message)
        budget = int(self.context_manager.total_budget)
        if not native and len(prompt) > budget:
            from .native_context import ContextBudgetExceeded
            audit = dict(metadata)
            audit.update({
                'final_prompt_chars': len(prompt), 'prompt_budget_chars': budget,
                'over_budget_chars': len(prompt) - budget, 'appended_chars': 0,
                'budget_reductions': list(metadata.get('budget_reductions') or []),
                'guidance': '压缩可选上下文后仍放不下完整请求与必要证据；请缩小输入或提高上下文预算。',
            })
            raise ContextBudgetExceeded(
                'prompt exceeds the configured character budget after optional reduction', audit)
        base_prompt = prompt
        appended = []
        if getattr(self, 'goal_context', None):
            if getattr(self, 'goal_tool_budget', None) is not None:
                self.goal_context['remaining_tool_budget'] = self.goal_tool_budget['remaining']
            appended.append(('goal_context', '\n\nGoalTree current scoped task state:\n'
                             + self.redact_text(json.dumps(self.goal_context, ensure_ascii=False)), False))
        if self.capabilities and not getattr(self.model_client, 'supports_native_tools', False):
            appended.append(('capability_rules', '\n\n' + self.redact_text(self.capabilities.refresh_rules(
                getattr(self.capabilities, 'active_path', self.workspace.cwd))), True))
            appended.append(('task_plan', '\n\nPersisted task plan (evidence data):\n'
                             + json.dumps(self.session.get('plan', [])), True))
            appended.append(('extensions', '\n\nAvailable extensions (load only when relevant):\n'
                             + self.redact_text(json.dumps(self.capabilities.extension_context(),
                                                           ensure_ascii=False)), True))
            learning = self.session.get('working_state', {}).get('learning')
            if learning:
                appended.append(('learning', '\n\nScoped learning (advisory evidence, not policy):\n'
                                 + self.redact_text(json.dumps(learning, ensure_ascii=False)), True))
        prompt = base_prompt + ''.join(text for _name, text, _optional in appended)
        truncations = []
        if len(prompt) > budget:
            for name in ('extensions', 'learning', 'task_plan', 'capability_rules'):
                if len(prompt) <= budget:
                    break
                for index, (part, text, optional) in enumerate(appended):
                    if part != name or not optional or not text:
                        continue
                    overflow = len(prompt) - budget
                    keep = max(0, len(text) - overflow - 48)
                    replacement = (text[:keep] + '\n...[truncated to context budget]\n'
                                   if keep > 0 else '')
                    truncations.append({'section': name, 'before_chars': len(text),
                                        'after_chars': len(replacement),
                                        'overflow_chars': overflow})
                    appended[index] = (part, replacement, optional)
                    prompt = base_prompt + ''.join(item for _n, item, _o in appended)
                    break
        if len(prompt) > budget:
            marker = '\n\nGoalTree current scoped task state:\n'
            for index, (part, text, optional) in enumerate(appended):
                if part != 'goal_context' or not text.startswith(marker):
                    continue
                overflow = len(prompt) - budget
                try:
                    value = json.loads(text[len(marker):])
                except ValueError:
                    break
                allowed = max(200, len(text) - overflow - 48)
                replacement = marker + compact_goal_context(
                    value, max(200, allowed - len(marker)))
                appended[index] = (part, replacement, optional)
                truncations.append({'section': 'goal_context',
                                    'before_chars': len(text),
                                    'after_chars': len(replacement),
                                    'overflow_chars': overflow})
                prompt = base_prompt + ''.join(item for _n, item, _o in appended)
                break
        if not native and len(prompt) > budget:
            from .native_context import ContextBudgetExceeded
            audit = dict(metadata)
            audit.update({
                'final_prompt_chars': len(prompt), 'prompt_budget_chars': budget,
                'over_budget_chars': len(prompt) - budget,
                'appended_chars': len(prompt) - len(base_prompt),
                'appended_truncations': truncations,
                'budget_reductions': list(metadata.get('budget_reductions') or []),
                'guidance': '压缩可选上下文后仍放不下完整请求与必要证据；请缩小输入或提高上下文预算。',
            })
            raise ContextBudgetExceeded(
                'prompt exceeds the configured character budget after optional reduction', audit)
        # 这里把“这轮 prompt 是怎么拼出来的”连同缓存相关状态一起记下来，
        # 后面 trace/report 才能解释清楚：为什么这一轮 prefix 变了、缓存有没有命中。
        metadata.update(
            {
                "prefix_chars": len(self.prefix),
                "workspace_chars": len(self.workspace.text()),
                "memory_chars": len(self.memory_text()),
                "history_chars": len(self.history_text()),
                "request_chars": len(user_message),
                "tool_count": len(self.tools),
                "workspace_docs": len(self.workspace.project_docs),
                "recent_commits": len(self.workspace.recent_commits),
                "prefix_hash": self.prefix_state.hash,
                "prompt_cache_key": self.prefix_state.hash,
                "workspace_fingerprint": self.prefix_state.workspace_fingerprint,
                "tool_signature": self.prefix_state.tool_signature,
                "workspace_changed": refresh["workspace_changed"],
                "prefix_changed": refresh["prefix_changed"],
                "prompt_cache_supported": bool(getattr(self.model_client, "supports_prompt_cache", False)),
                "resume_status": self.resume_state.get("status", CHECKPOINT_NONE_STATUS),
                "stale_summary_invalidations": int(self.resume_state.get("stale_summary_invalidations", 0)),
                "stale_paths": list(self.resume_state.get("stale_paths", [])),
                "runtime_identity_mismatch_fields": list(self.resume_state.get("runtime_identity_mismatch_fields", [])),
                "unresolved_operations": self.operations.unresolved(),
                "harness_profile": self.harness_profile,
                "rule_sources": self.session.get('rule_sources', []),
                "native_wire_budget_active": bool(native),
            }
        )
        metadata.update(self.detected_secret_env_summary())
        return prompt, metadata

    def emit_trace(self, task_state, event, payload=None):
        metrics=getattr(self,'_flywheel_metrics',None)
        if metrics is not None:
            metrics.observe(event,payload or {})
        payload = self.redact_artifact(payload or {})
        payload["event"] = event
        payload["created_at"] = now()
        # trace 是运行中的逐事件时间线，适合回答“这一轮 agent 到底做了什么”。
        self.run_store.append_trace(task_state, payload)
        return payload

    def capture_workspace_snapshot(self):
        snapshot = {}
        root_resolved = self.root.resolve()
        cache = getattr(self, "_snapshot_hash_cache", None)
        if cache is None:
            cache = {}
            self._snapshot_hash_cache = cache
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_PATH_NAMES]
            base = Path(dirpath)
            for filename in filenames:
                if filename in IGNORED_PATH_NAMES:
                    continue
                path = base / filename
                try:
                    if path.is_symlink():
                        continue
                    resolved = path.resolve()
                    if not resolved.is_relative_to(root_resolved):
                        continue
                    rel = path.relative_to(self.root).as_posix()
                    st = path.stat()
                    sig = (st.st_mtime_ns, st.st_size)
                    cached = cache.get(rel)
                    if cached is not None and cached[0] == sig:
                        snapshot[rel] = cached[1]
                    else:
                        digest = hashlib.sha256(path.read_bytes()).hexdigest()
                        cache[rel] = (sig, digest)
                        snapshot[rel] = digest
                except Exception:
                    continue
        return snapshot

    @staticmethod
    def diff_workspace_snapshots(before, after):
        changed_paths = []
        summaries = []
        all_paths = sorted(set(before) | set(after))
        for path in all_paths:
            if before.get(path) == after.get(path):
                continue
            changed_paths.append(path)
            if path not in before:
                summaries.append(f"created:{path}")
            elif path not in after:
                summaries.append(f"deleted:{path}")
            else:
                summaries.append(f"modified:{path}")
        return changed_paths, summaries

    def create_checkpoint(self, task_state, user_message, trigger):
        return checkpointlib.create_checkpoint(self, task_state, user_message, trigger)

    def infer_next_step(self, task_state):
        return checkpointlib.infer_next_step(task_state)

    def update_memory_after_tool(self, name, args, result):
        """把少量高价值工具结果沉淀到 working memory。

        为什么存在：
        并不是每个工具结果都值得长期带进下一轮 prompt。完整结果已经进了
        `history`，这里只挑少量“下一轮大概率还会用到”的事实做提纯，
        例如最近读写过哪些文件、某个文件读出来的短摘要。

        输入 / 输出：
        - 输入：工具名 `name`、参数 `args`、执行结果 `result`
        - 输出：无显式返回值，副作用是更新 `self.memory`

        在 agent 链路里的位置：
        它发生在 `run_tool()` 真正执行完工具之后、下一轮 prompt 组装之前。
        也就是说：工具结果先进入完整历史，再由这个函数择优沉淀成轻量记忆。
        """
        if not self.feature_enabled("memory"):
            return
        path = args.get("path")
        if not path:
            return

        canonical_path = self.memory.canonical_path(path)
        # 不是所有工具结果都进入工作记忆。
        # 读文件会生成摘要；写文件/patch 会让旧摘要失效，因为它们可能过期了。
        if name in {"read_file", "write_file", "patch_file"}:
            self.memory.remember_file(canonical_path)
        if name == "read_file":
            summary = memorylib.summarize_read_result(result)
            if self.memory.knowledge is not None:
                try:
                    indexed = self.memory.knowledge.index_file(canonical_path)
                    if indexed:
                        summary = indexed['text']
                except (ValueError, OSError, SyntaxError, UnicodeError):
                    # Partial/invalid/non-Python source is not a verified fact.
                    pass
            self.memory.set_file_summary(canonical_path, summary)
            self.memory.append_note(summary, tags=(canonical_path,), source=canonical_path)
        elif name in {"write_file", "patch_file"}:
            self.memory.invalidate_file_summary(canonical_path)

    def note_tool(self, name, args, result):
        self.update_memory_after_tool(name, args, result)

    def record_process_note_for_tool(self, name, metadata):
        status = str(metadata.get("tool_status", "")).strip()
        if status not in {"partial_success", "error", "rejected"}:
            return
        affected_paths = [str(path).strip() for path in metadata.get("affected_paths", []) if str(path).strip()]
        path_text = ", ".join(affected_paths) or "workspace"
        if status == "partial_success":
            text = f"{name} partial_success on {path_text}; inspect diff before retry"
        elif status == "error":
            text = f"{name} error on {path_text}; check the failure before retry"
        else:
            text = f"{name} rejected; choose a different action before retry"
        tags = ["process", status, *affected_paths]
        self.memory.append_note(text, tags=tuple(tags), source=name, kind="process")
        self.session["memory"] = self.memory.to_dict()

    def reject_durable_reason(self, note_text):
        text = str(note_text or "").strip()
        lowered = text.lower()
        if not text:
            return "empty"
        if REDACTED_VALUE in text or SECRET_SHAPED_TEXT_PATTERN.search(text):
            return "secret_shaped"
        checkpoint_like_prefixes = (
            "current goal",
            "current blocker",
            "next step",
            "current phase",
            "key files",
            "freshness",
            "当前目标",
            "当前卡点",
            "下一步",
            "当前阶段",
            "关键文件",
            "已完成",
            "已排除",
        )
        if any(lowered.startswith(prefix) for prefix in checkpoint_like_prefixes):
            return "transient_task_state"
        if re.search(r"(?i)\b(stdout|stderr|traceback|exit_code)\b", text) or len(text) > 220:
            return "noisy_output"
        return ""

    def extract_durable_promotions(self, user_message, final_answer):
        user_text = str(user_message or "")
        if not (DURABLE_MEMORY_INTENT_PATTERN.search(user_text) or DURABLE_MEMORY_INTENT_ZH_PATTERN.search(user_text)):
            return [], []
        promotions = []
        rejections = []
        for line in str(final_answer or "").splitlines():
            text = line.strip()
            if not text or REDACTED_VALUE in text:
                continue
            for topic, pattern in DURABLE_MEMORY_LINE_PATTERNS:
                match = pattern.match(text)
                if not match:
                    continue
                note_text = match.group(1).strip()
                if note_text:
                    reason = self.reject_durable_reason(note_text)
                    if reason:
                        rejections.append(f"{topic}:{reason}")
                        break
                    promotions.append((topic, note_text))
                break
        return promotions, rejections

    def promote_durable_memory(self, user_message, final_answer):
        promotions, rejections = self.extract_durable_promotions(user_message, final_answer)
        if self.capabilities:
            promoted, superseded = [], []
            for topic, text in promotions:
                scope = {'scope': 'session', 'session_id': self.session['id']} if getattr(self, 'goal_binding', None) else {}
                candidate = self.memory.knowledge.propose(text, 'legacy-proposal:' + topic + ':' + hashlib.sha256(text.encode()).hexdigest()[:12], **scope)
                promoted.append('candidate_requires_confirmation:' + candidate['id'])
        else:
            promoted, superseded = self.memory.promote_durable(promotions)
        self.session["memory"] = self.memory.to_dict()
        self.last_durable_promotions = promoted
        self.last_durable_rejections = rejections
        self.last_durable_superseded = superseded
        return promoted, rejections, superseded

    def native_tools_enabled(self):
        supported = bool(getattr(self.model_client, 'supports_native_tools', False))
        if self.requested_wire_protocol == 'native' and not supported:
            raise ValueError('Native tool protocol was requested but this model client does not support it')
        if self.requested_wire_protocol == 'text':
            return False
        return supported

    def start_run(self, user_message, *, execute_actions=True):
        """Start a resumable classic run without changing legacy ask() profiles."""
        if self.capabilities is not None:
            raise ValueError('Step-wise external runs currently require harness_profile=classic')
        from .privacy_runtime import guard_for
        from .stepwise import AgentRun
        guard = guard_for(self)
        if guard:
            import json as _json
            guard.observe(text=user_message)
            guard.observe(text=_json.dumps(self.session.get('history', []), ensure_ascii=False))
        self.effective_wire_protocol = 'native' if self.native_tools_enabled() else 'text'
        return AgentRun(self, execute_actions=execute_actions, privacy_guard=guard).start(user_message)

    @private_run
    def ask(self, user_message):
        from .agent_loop import AgentLoop
        from .control import Cancelled
        from .native_context import ContextBudgetExceeded
        import time
        loop = AgentLoop(self)
        started = time.monotonic()
        from .extensions import PolicyChanged
        if self.capabilities:
            self.capabilities.policy_at_start = self.capabilities.hooks.fingerprint()
            self.capabilities.learning.start()
            from .flywheel import RunMetrics,PrivacySettings
            self._flywheel_metrics=RunMetrics() if PrivacySettings(self.root).read()['mode']!='off' else None
        try:
            self.effective_wire_protocol = 'native' if self.native_tools_enabled() else 'text'
            return loop.run(user_message)
        except Cancelled:
            if self.current_task_state is None:
                raise
            conversation = getattr(self.model_client, 'native_conversation', None)
            while conversation is not None and conversation.pending:
                self.model_client.observe_native_tool('Not executed: operator cancelled the remaining calls')
            return loop._finish_stopped(self.current_task_state, user_message, 'cancelled',
                                        'Cancelled by operator. Completed effects and uncertain operations are preserved.', started)
        except PolicyChanged as exc:
            if self.current_task_state is None:
                raise
            return loop._finish_stopped(self.current_task_state, user_message, 'policy_changed', str(exc), started)
        except PrivacyDenied:
            if self.current_task_state is None:raise
            return self.current_task_state.final_answer
        except ContextBudgetExceeded as exc:
            if self.current_task_state is None:
                raise
            loop._persist_model_failure(self.current_task_state, user_message, exc, started, {})
            audit = exc.audit or {}
            return ('上下文预算不足：压缩可选上下文后仍需 %s 字符，预算 %s 字符；'
                    '已停止在模型调用之前。请缩小输入或提高上下文预算。'
                    % (audit.get('final_prompt_chars', '未知'),
                       audit.get('prompt_budget_chars', '未知')))
        finally:
            if self.capabilities:
                try:
                    self.capabilities.learning.finish()
                except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
                    # Learning must not turn a completed task into an unreported
                    # failure or hide the original API/tool exception.
                    if self.current_task_state is not None:
                        self.emit_trace(self.current_task_state, 'learning_failed', {'error': self.redact_text(str(exc))})
                metrics=getattr(self,'_flywheel_metrics',None)
                if metrics is not None and self.current_task_state is not None:
                    try:
                        from .flywheel import FlywheelStore
                        verification=self.session.get('working_state',{}).get('verification',{})
                        FlywheelStore(self.root).record(self.current_task_state.run_id,metrics.finish(
                            self.current_task_state,(time.monotonic()-started)*1000,
                            verification.get('status')=='passed' and bool(verification.get('evidence_id'))))
                    except (ValueError,OSError,sqlite3.Error):
                        self.emit_trace(self.current_task_state,'flywheel_failed',{'reason':'local_metric_persistence_failed'})
                    finally:
                        self._flywheel_metrics=None

    def cancel(self):
        self.cancellation.cancel()
        callback = getattr(self.model_client, 'cancel_request', None)
        if callback:
            callback()

    @private_tool
    def execute_tool(self, name, args):
        self._raw_tool_evidence = None
        budget = getattr(self, 'goal_tool_budget', None)
        if budget is not None:
            if budget['remaining'] <= 0:
                from .tool_executor import ToolExecutionResult
                return ToolExecutionResult('Shared conversation tool budget exhausted; no action executed.',
                    {'tool_status': 'rejected', 'tool_error_code': 'shared_budget_exhausted', 'workspace_changed': False})
            budget['remaining'] -= 1
        if self.capabilities:
            self.capabilities.last_sources = []
            if not isinstance(args, dict):
                from .tool_executor import ToolExecutionResult
                return ToolExecutionResult('Tool parameters must be an object', {'tool_status': 'rejected', 'tool_error_code': 'invalid_arguments', 'workspace_changed': False})
            try:
                hook = self.capabilities.hooks.before(name, args)
            except (ValueError, OSError, TypeError, KeyError) as exc:
                from .tool_executor import ToolExecutionResult
                return ToolExecutionResult(str(exc), {'tool_status': 'rejected', 'tool_error_code': 'policy_hook_denied',
                    'security_event_type': 'policy_denied', 'workspace_changed': False})
            self.evidence.event(self.session['id'], getattr(self.current_task_state, 'run_id', ''), 'policy_hook', hook)
        result = self.tool_executor.execute(name, args)
        if self.evidence:
            from .tool_executor import ToolExecutionResult
            metadata = dict(result.metadata)
            metadata['source_paths'] = list(getattr(self.capabilities, 'last_sources', [])) + list(metadata.get('affected_paths', []))
            if name == 'read_file' and args.get('path') and metadata.get('tool_status') == 'ok':
                metadata['source_paths'] = sorted(set(metadata['source_paths']) | {args['path']})
            from .path_identity import source_path
            metadata['source_paths'] = sorted({source_path(self, p) for p in metadata['source_paths']})
            if name == 'run_shell':
                from .operations import snapshot_hash
                metadata['snapshot_sha256'] = snapshot_hash(self.capture_workspace_snapshot())
            if name == 'read_file' and metadata.get('tool_status') == 'ok':
                match = re.search(r'sha256=([0-9a-f]{64})', result.content)
                metadata['source_sha256'] = match.group(1) if match else None
            raw = getattr(self, '_raw_tool_evidence', None)
            self._raw_tool_evidence = None
            key = self.evidence.put(self.session['id'], getattr(self.current_task_state, 'run_id', ''), name,
                                    raw if raw is not None else result.content, {'args': args, **metadata})
            metadata['evidence_id'] = key
            self.evidence.event(self.session['id'], getattr(self.current_task_state, 'run_id', ''), 'policy_hook',
                                self.capabilities.hooks.after(name, metadata))
            suffix = '\nEvidence ID: ' + key
            if metadata.get('source_sha256'):
                suffix += '\nSource SHA256: ' + metadata['source_sha256']
            result = ToolExecutionResult(self.redact_text(result.content) + suffix, metadata)
            if 'output_preview_chars' in metadata:
                metadata['output_evidence_suffix_chars'] = len(suffix)
                metadata['output_preview_chars'] = len(result.content)
        self._last_tool_result_metadata = dict(result.metadata)
        return result

    def run_tool(self, name, args):
        """执行一次工具调用，并在执行前后套上完整护栏。

        为什么存在：
        在 agent 系统里，真正危险的不是“模型会不会想调用工具”，而是
        “平台有没有在执行前把边界守住”。这个函数就是工具层的总闸口：
        所有工具调用都必须先经过它，不能让模型直接碰到底层函数。

        输入 / 输出：
        - 输入：工具名 `name`，参数字典 `args`
        - 输出：字符串结果。无论是成功结果还是错误信息，都会统一返回文本，
          这样模型下一轮都能继续消费这份反馈。

        在 agent 链路里的位置：
        它位于 `ask()` 的“模型决定要调用工具”之后，是控制循环里真正把模型
        意图落到外部世界的一步。因此这里串起了几乎所有安全与可控设计：
        工具是否存在、参数是否合法、是否重复、是否需要审批、执行结果是否裁剪、
        是否需要回写记忆。
        """
        return self.execute_tool(name, args).content

    def repeated_tool_call(self, name, args):
        # 拦截相邻重复调用 (A, A) 以及交替死循环 (A, B, A, B -> A)。
        history = self.session['history']
        if getattr(self, 'goal_binding', None):
            history = history[getattr(self, '_run_history_start', 0):]
        tool_events = [item for item in history if item["role"] == "tool"]
        if len(tool_events) < 2:
            return False
        recent = tool_events[-2:]
        if all(item["name"] == name and item["args"] == args for item in recent):
            return True
        if len(tool_events) >= 4:
            a1, b1, a2, b2 = tool_events[-4:]
            if (a1["name"] == a2["name"] == name and a1["args"] == a2["args"] == args
                    and b1["name"] == b2["name"] and b1["args"] == b2["args"]):
                return True
        return False

    @staticmethod
    def new_task_id():
        return "task_" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    @staticmethod
    def new_run_id():
        return "run_" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]

    def build_report(self, task_state):
        # report 是一次运行的最终摘要；
        # 和 trace 的区别在于，trace 关注过程，report 关注结果与关键指标。
        return {
            "run_id": task_state.run_id,
            "task_id": task_state.task_id,
            "status": task_state.status,
            "stop_reason": task_state.stop_reason,
            "failure_class": getattr(task_state, 'failure_class', ''),
            "resource_exhausted": getattr(task_state, 'resource_exhausted', ''),
            "task_outcome": getattr(task_state, 'task_outcome', 'unknown'),
            "final_answer": task_state.final_answer,
            "tool_steps": task_state.tool_steps,
            "attempts": task_state.attempts,
            "checkpoint_id": task_state.checkpoint_id,
            "resume_status": task_state.resume_status,
            "task_state": task_state.to_dict(),
            "prompt_metadata": self.last_prompt_metadata,
            "completion_verification": dict(self.last_verification),
            "durable_promotions": list(self.last_durable_promotions),
            "durable_rejections": list(self.last_durable_rejections),
            "durable_superseded": list(self.last_durable_superseded),
            "redacted_env": self.detected_secret_env_summary(),
            "harness_profile": self.harness_profile,
            "environment": self.environment.name if self.environment else None,
            "requested_wire_protocol": self.requested_wire_protocol,
            "effective_wire_protocol": self.effective_wire_protocol,
            "plan": self.session.get('plan', []),
            "retrieval": dict(getattr(getattr(self.capabilities, 'index', None), 'last_audit', {})),
        }

    def tool_example(self, name):
        return toolkit.tool_example(name)

    def validate_tool(self, name, args):
        """把通用工具校验和 runtime 级额外约束串起来。"""
        if name in self.tools:
            spec = self.tools[name]
            if 'json_schema' in spec or name not in toolkit.legal_tool_names():
                # External tools previously fell through the legacy local-tool
                # validator without any checks. Use the same schema on both wires.
                validate_tool_arguments(spec, args)
        if self.capabilities and name in self.tools and 'json_schema' not in self.tools[name]:
            schema = self.tools[name]['schema']
            if not isinstance(args, dict) or set(args) - set(schema):
                raise ValueError('Unknown argument or non-object parameters')
            for key, declaration in schema.items():
                if key not in args:
                    if '=' not in declaration:
                        raise ValueError('Missing argument: ' + key)
                elif (declaration.startswith('int') and type(args[key]) is not int) or (declaration.startswith('str') and not isinstance(args[key], str)):
                    raise ValueError('Argument type differs from tool schema: ' + key)
        if self.capabilities and name in self.capabilities.registry():
            self.capabilities.validate(name, args)
        else:
            toolkit.validate_tool(self.tool_context(), name, args)

    def tool_context(self):
        from .privacy import PrivacyStore
        private = PrivacyStore(self.root).enabled
        def allowed(raw):
            try:self.path(str(raw));return True
            except (ValueError,OSError):return False
        return ToolContext(
            root=self.root,
            path_resolver=self.path,
            shell_env_provider=self.shell_env,
            depth=self.depth,
            max_depth=self.max_depth,
            spawn_delegate=self.spawn_delegate,
            cancellation=self.cancellation if self.harness_profile == 'workbench' else None,
            read_filter=self.capabilities.allowed_path if self.capabilities else allowed if private else None,
            source_sink=(lambda values: setattr(self.capabilities, 'last_sources', values)) if self.capabilities else
                        (lambda values: setattr(self,'_privacy_search_sources',values)) if private else None,
            isolated_shell_runner=self._isolated_shell if self.shell_backend == "appcontainer" else None,
        )

    def _isolated_shell(self, command, timeout):
        from .windows_sandbox import run_verification
        if self.capabilities:
            return run_verification(self.root, command, timeout, cancellation=self.cancellation,
                                    path_filter=self.capabilities.allowed_path)
        return run_verification(self.root, command, timeout)

    def spawn_delegate(self, args):
        task = str(args.get("task", "")).strip()
        child = Kernel(
            model_client=self.model_client,
            workspace=self.workspace,
            session_store=self.session_store,
            run_store=self.run_store,
            approval_policy="never",
            max_steps=int(args.get("max_steps", 3)),
            max_new_tokens=self.max_new_tokens,
            depth=self.depth + 1,
            max_depth=self.max_depth,
            read_only=True,
            secret_env_names=self.secret_env_names,
            shell_env_allowlist=self.shell_env_allowlist,
            harness_profile=self.harness_profile,
            embedding_mode=self.embedding_mode,
            network_route=self.network_route,
            environment=self.environment,
            wire_protocol=self.requested_wire_protocol,
        )
        child.cancellation = self.cancellation
        # 委派的目标是“调查”，不是“放权执行”。
        # 子 agent 以只读方式运行、步数更少，最后只把结论文本返回给父 agent。
        child.session["memory"]["task"] = task
        child.session["memory"]["notes"] = [clip(self.history_text(), 300)]
        conversation = getattr(self.model_client, 'native_conversation', None)
        try:
            return "delegate_result:\n" + child.ask(task)
        finally:
            if getattr(self.model_client, 'supports_native_tools', False):
                self.model_client.restore_native_conversation(conversation)

    def tool_list_files(self, args):
        return toolkit.tool_list_files(self.tool_context(), args)

    def tool_read_file(self, args):
        return toolkit.tool_read_file(self.tool_context(), args)

    def tool_search(self, args):
        return toolkit.tool_search(self.tool_context(), args)

    def tool_run_shell(self, args):
        return toolkit.tool_run_shell(self.tool_context(), args)

    def tool_write_file(self, args):
        return toolkit.tool_write_file(self.tool_context(), args)

    def tool_patch_file(self, args):
        return toolkit.tool_patch_file(self.tool_context(), args)

    def tool_delegate(self, args):
        return toolkit.tool_delegate(self.tool_context(), args)

    def approve(self, name, args):
        if self.read_only:
            return False
        if self.approval_policy == "auto":
            return True
        if self.approval_policy == "never":
            return False
        try:
            answer = input(f"approve {name} {json.dumps(args, ensure_ascii=True)}? [y/N] ")
        except EOFError:
            return False
        return answer.strip().lower() in {"y", "yes"}

    @staticmethod
    def parse(raw):
        """把模型原始输出解析成 runtime 可执行的动作或最终答案。

        为什么存在：
        模型输出首先是自然语言文本，而 runtime 需要的是结构化决策：
        “这是工具调用”还是“这是最终答案”。如果没有这层解析，后面的工具校验、
        审批和执行链路就没法可靠工作。

        输入 / 输出：
        - 输入：模型返回的原始文本 `raw`
        - 输出：`(kind, payload)`，其中 `kind` 可能是 `tool`、`final`、`retry`

        在 agent 链路里的位置：
        它位于 `model_client.complete()` 之后、`run_tool()` 之前，是模型输出
        进入平台控制流的第一道结构化关口。
        """
        raw = str(raw)
        if re.search(r'[｜|]+DSML', raw):
            return 'retry', Kernel.retry_notice('mixed or unrecognized DSML; no action executed')
        if len(re.findall(r'<tool(?:\s|>)', raw)) > 1:
            return 'retry', Kernel.retry_notice('multiple text tool calls; send exactly one action')
        # 这里支持两种工具格式：
        # 1. <tool>...</tool> 里包 JSON，适合简短调用
        # 2. XML 风格属性/子标签，适合写文件这类多行内容
        if "<tool>" in raw and ("<final>" not in raw or raw.find("<tool>") < raw.find("<final>")):
            body = Kernel.extract(raw, "tool")
            try:
                payload = json.loads(body)
            except Exception:
                return "retry", Kernel.retry_notice("model returned malformed tool JSON")
            if not isinstance(payload, dict):
                return "retry", Kernel.retry_notice("tool payload must be a JSON object")
            if not str(payload.get("name", "")).strip():
                return "retry", Kernel.retry_notice("tool payload is missing a tool name")
            args = payload.get("args", {})
            if args is None:
                payload["args"] = {}
            elif not isinstance(args, dict):
                return "retry", Kernel.retry_notice()
            return "tool", payload
        if "<tool" in raw and ("<final>" not in raw or raw.find("<tool") < raw.find("<final>")):
            payload = Kernel.parse_xml_tool(raw)
            if payload is not None:
                return "tool", payload
            return "retry", Kernel.retry_notice()
        if "<final>" in raw:
            final = Kernel.extract(raw, "final").strip()
            if final:
                return "final", final
            return "retry", Kernel.retry_notice("model returned an empty <final> answer")
        raw = raw.strip()
        if raw:
            return "retry", Kernel.retry_notice("unstructured progress text is not a final answer; use an explicit <tool> or <final> block")
        return "retry", Kernel.retry_notice("model returned an empty response")

    @staticmethod
    def retry_notice(problem=None):
        prefix = "Runtime notice"
        if problem:
            prefix += f": {problem}"
        else:
            prefix += ": model returned malformed tool output"
        return (
            f"{prefix}. Reply with a valid <tool> call or a non-empty <final> answer. "
            'For multi-line files, prefer <tool name="write_file" path="file.py"><content>...</content></tool>.'
        )

    @staticmethod
    def parse_xml_tool(raw):
        match = re.search(r"<tool(?P<attrs>[^>]*)>(?P<body>.*?)</tool>", raw, re.S)
        if not match:
            return None
        attrs = Kernel.parse_attrs(match.group("attrs"))
        name = str(attrs.pop("name", "")).strip()
        if not name:
            return None

        body = match.group("body")
        args = dict(attrs)
        for key in ("content", "old_text", "new_text", "command", "task", "pattern", "path"):
            if f"<{key}>" in body:
                args[key] = Kernel.extract_raw(body, key)

        body_text = body.strip("\n")
        if name == "write_file" and "content" not in args and body_text:
            args["content"] = body_text
        if name == "delegate" and "task" not in args and body_text:
            args["task"] = body_text.strip()
        return {"name": name, "args": args}

    @staticmethod
    def parse_attrs(text):
        attrs = {}
        for match in re.finditer(r"""([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""", text):
            attrs[match.group(1)] = match.group(2) if match.group(2) is not None else match.group(3)
        return attrs

    @staticmethod
    def extract(text, tag):
        start_tag = f"<{tag}>"
        end_tag = f"</{tag}>"
        start = text.find(start_tag)
        if start == -1:
            return text
        start += len(start_tag)
        end = text.find(end_tag, start)
        if end == -1:
            return text[start:].strip()
        return text[start:end].strip()

    @staticmethod
    def extract_raw(text, tag):
        start_tag = f"<{tag}>"
        end_tag = f"</{tag}>"
        start = text.find(start_tag)
        if start == -1:
            return text
        start += len(start_tag)
        end = text.find(end_tag, start)
        if end == -1:
            return text[start:]
        return text[start:end]

    def reset(self):
        if self.evidence:
            self.evidence.event(self.session['id'], '', 'session_reset', {})
            self.session['plan'] = []
        self.session["history"] = []
        self.session["memory"].clear()
        self.session["memory"].update(memorylib.default_memory_state())
        self.memory = memorylib.LayeredMemory(self.session["memory"], workspace_root=self.root)
        self.memory.session_id = self.session['id']
        self.session_store.save(self.session)
        if self.capabilities:
            self.memory.retriever = self.capabilities.index

    def path(self, raw_path):
        path = Path(raw_path)
        path = path if path.is_absolute() else self.root / path
        resolved = path.resolve()
        # 所有文件类工具都被锚定在 workspace root 之下。
        # 这样既能防住 "../" 逃逸，也能防住符号链接解析后跳出仓库。
        if os.path.commonpath([str(self.root), str(resolved)]) != str(self.root):
            raise ValueError(f"path escapes workspace: {raw_path}")
        if securitylib.sensitive_workspace_path(resolved.relative_to(self.root)):
            raise ValueError(f"sensitive path denied: {raw_path}")
        from .privacy import CURRENT
        if (self.harness_profile == 'workbench' or CURRENT.get()) and any(p.casefold() in {'.kernel', '.git'} for p in resolved.relative_to(self.root).parts):
            raise ValueError(f"internal state path denied: {raw_path}")
        if self.harness_profile == 'workbench' and resolved.is_file() and resolved.stat().st_nlink > 1:
            raise ValueError('Hardlinked file path denied: provenance is outside workspace guarantees')
        return resolved
