"""AST-audited isolated subprocess sandbox for Teacher-compiled workflow pipelines.

A Teacher Agent compiles task-specific deterministic logic into a pure Python
module defining `run(inputs, extracted)`. Before execution or freezing, the host
performs static AST verification (safe stdlib whitelist, no dunder access, no I/O
or subprocesses) and executes the function inside an isolated Python subprocess
with strict timeout bounds. The host retains sole authority over workspace writes.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

MAX_PIPELINE_CODE_CHARS = 16000
MAX_SANDBOX_OUTPUT_BYTES = 2_000_000

SAFE_IMPORTS = frozenset({
    "collections",
    "csv",
    "datetime",
    "decimal",
    "functools",
    "hashlib",
    "io",
    "itertools",
    "json",
    "math",
    "operator",
    "re",
    "statistics",
    "string",
})

FORBIDDEN_NAMES = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "dir",
    "eval",
    "exec",
    "getattr",
    "globals",
    "input",
    "locals",
    "memoryview",
    "open",
    "setattr",
    "type",
    "vars",
})

ALLOWED_TOP_LEVEL_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.FunctionDef,
    ast.Assign,
    ast.AnnAssign,
    ast.Expr,
)


class SandboxValidationError(ValueError):
    """Raised when Teacher-generated pipeline code violates static safety rules."""


class SandboxExecutionError(RuntimeError):
    """Raised when a sandboxed pipeline fails or times out at runtime."""


def validate_pipeline_code(code: str) -> str:
    """Statically verify Teacher-generated Python pipeline code via AST inspection."""
    if not isinstance(code, str) or not code.strip():
        raise SandboxValidationError("pipeline_code must be a non-empty string")
    if len(code) > MAX_PIPELINE_CODE_CHARS:
        raise SandboxValidationError(f"pipeline_code exceeds {MAX_PIPELINE_CODE_CHARS} characters")
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise SandboxValidationError(f"pipeline_code syntax error: {exc.msg} (line {exc.lineno})") from exc

    has_run = False
    for node in tree.body:
        if not isinstance(node, ALLOWED_TOP_LEVEL_NODES):
            raise SandboxValidationError(f"disallowed top-level statement: {type(node).__name__}")
        if isinstance(node, ast.Expr) and not isinstance(node.value, ast.Constant):
            raise SandboxValidationError("top-level expressions may only be docstrings/constants")
        if isinstance(node, ast.FunctionDef) and node.name == "run":
            args = node.args.args
            if len(args) != 2 or node.args.vararg or node.args.kwarg:
                raise SandboxValidationError("run() must have exact signature def run(inputs, extracted):")
            has_run = True

    if not has_run:
        raise SandboxValidationError("pipeline_code must define top-level def run(inputs, extracted):")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                if root_mod not in SAFE_IMPORTS:
                    raise SandboxValidationError(f"disallowed import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                raise SandboxValidationError("relative imports are forbidden in pipeline_code")
            root_mod = (node.module or "").split(".", 1)[0]
            if root_mod not in SAFE_IMPORTS:
                raise SandboxValidationError(f"disallowed from-import: {node.module}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                raise SandboxValidationError(f"dunder attribute access forbidden: {node.attr}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id in FORBIDDEN_NAMES:
                raise SandboxValidationError(f"forbidden identifier: {node.id}")
        elif isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.Global, ast.Nonlocal)):
            raise SandboxValidationError(f"disallowed construct: {type(node).__name__}")

    return code


def _safe_rel_path(path_str: str) -> str:
    if not isinstance(path_str, str) or not path_str.strip():
        raise SandboxExecutionError("output write path must be a non-empty string")
    if "\\" in path_str or path_str.startswith("/") or ":" in path_str:
        raise SandboxExecutionError(f"unsafe output path: {path_str}")
    parts = Path(path_str).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise SandboxExecutionError(f"path traversal rejected: {path_str}")
    return "/".join(parts)


_SUBPROCESS_BOOTSTRAP = r"""
import builtins as _b
import json as _json
import sys as _sys

_ALLOWED_IMPORTS = frozenset(%r) | {"_strptime", "time"}  # allow CPython datetime.strptime internals at runtime

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("relative imports disabled")
    root = name.split(".", 1)[0]
    if root not in _ALLOWED_IMPORTS:
        raise ImportError(f"import not allowed: {name}")
    return _b.__import__(name, globals, locals, fromlist, 0)

_SAFE_BUILTINS = {
    "__import__": _safe_import,
    "abs": _b.abs, "all": _b.all, "any": _b.any, "bool": _b.bool,
    "bytes": _b.bytes, "chr": _b.chr, "dict": _b.dict, "divmod": _b.divmod,
    "enumerate": _b.enumerate, "filter": _b.filter, "float": _b.float,
    "format": _b.format, "frozenset": _b.frozenset, "hash": _b.hash,
    "int": _b.int, "isinstance": _b.isinstance, "issubclass": _b.issubclass,
    "iter": _b.iter, "len": _b.len, "list": _b.list, "map": _b.map,
    "max": _b.max, "min": _b.min, "next": _b.next, "ord": _b.ord,
    "pow": _b.pow, "range": _b.range, "repr": _b.repr, "reversed": _b.reversed,
    "round": _b.round, "set": _b.set, "slice": _b.slice, "sorted": _b.sorted,
    "str": _b.str, "sum": _b.sum, "tuple": _b.tuple, "zip": _b.zip,
    "Exception": _b.Exception, "ValueError": _b.ValueError,
    "KeyError": _b.KeyError, "TypeError": _b.TypeError,
    "IndexError": _b.IndexError, "ZeroDivisionError": _b.ZeroDivisionError,
}

def _main():
    payload = _json.loads(_sys.stdin.buffer.read().decode("utf-8"))
    namespace = {"__builtins__": _SAFE_BUILTINS}
    exec(compile(payload["code"], "<compiled_pipeline>", "exec"), namespace, namespace)
    result = namespace["run"](payload["inputs"], payload["extracted"])
    _sys.stdout.buffer.write(_json.dumps(result, ensure_ascii=False).encode("utf-8"))

_main()
""" % sorted(SAFE_IMPORTS)


def validate_pipeline_output(result: object) -> dict:
    """Validate structured output returned by a sandboxed pipeline."""
    if not isinstance(result, dict):
        raise SandboxExecutionError("pipeline run() must return a JSON object")
    status = result.get("status")
    if status not in {"completed", "needs_review", "drift_detected"}:
        raise SandboxExecutionError(f"unsupported pipeline status: {status!r}")
    writes_raw = result.get("writes") or {}
    if not isinstance(writes_raw, dict):
        raise SandboxExecutionError("pipeline writes must be an object mapping path -> text")
    writes = {}
    for rel_path, content in writes_raw.items():
        clean = _safe_rel_path(rel_path)
        if not isinstance(content, str):
            raise SandboxExecutionError(f"write content for {clean} must be a string")
        writes[clean] = content
    items = result.get("items") or []
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise SandboxExecutionError("pipeline items must be a list of objects")
    invariants = result.get("invariants") or []
    if not isinstance(invariants, list) or not all(isinstance(inv, dict) for inv in invariants):
        raise SandboxExecutionError("pipeline invariants must be a list of objects")
    audit_targets = result.get("audit_targets") or []
    if not isinstance(audit_targets, list) or not all(isinstance(t, dict) for t in audit_targets):
        raise SandboxExecutionError("pipeline audit_targets must be a list of objects")
    return {
        "status": status,
        "writes": writes,
        "items": items,
        "invariants": invariants,
        "audit_targets": audit_targets,
        **({"drift_reason": str(result["drift_reason"])[:300]} if result.get("drift_reason") else {}),
        **({"reason": str(result["reason"])[:200]} if result.get("reason") else {}),
    }


def run_sandboxed_pipeline(
    code: str,
    inputs: dict[str, str],
    extracted: dict,
    *,
    timeout_seconds: float = 5.0,
) -> dict:
    """Execute validated pipeline code in an isolated Python subprocess."""
    validate_pipeline_code(code)
    stdin_payload = json.dumps(
        {"code": code, "inputs": inputs, "extracted": extracted},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", _SUBPROCESS_BOOTSTRAP],
            input=stdin_payload,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxExecutionError(f"sandboxed pipeline exceeded {timeout_seconds}s timeout") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SandboxExecutionError(f"pipeline runtime error (exit {proc.returncode}): {err[-500:]}")
    if len(proc.stdout) > MAX_SANDBOX_OUTPUT_BYTES:
        raise SandboxExecutionError("pipeline stdout exceeded bounded output size")
    try:
        parsed = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SandboxExecutionError(f"pipeline emitted invalid JSON: {exc}") from exc
    return validate_pipeline_output(parsed)
