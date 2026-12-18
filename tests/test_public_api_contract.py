from pathlib import Path
import subprocess
import sys

import pytest

import kernel
from kernel import Kernel, SessionStore, WorkspaceContext, build_agent, build_arg_parser, build_welcome, main


def test_public_api_exports_current_names_only():
    assert Kernel is not None
    assert SessionStore is not None
    assert WorkspaceContext is not None
    assert callable(build_agent)
    assert callable(build_arg_parser)
    assert callable(build_welcome)
    assert callable(main)
    assert not hasattr(kernel, "MiniAgent")
    assert "MiniAgent" not in kernel.__all__


def test_build_agent_returns_kernel(tmp_path):
    (tmp_path / "README.md").write_text("demo\n", encoding="utf-8")
    args = build_arg_parser().parse_args(["--cwd", str(tmp_path), "--approval", "auto"])

    agent = build_agent(args)

    assert isinstance(agent, Kernel)


def test_lightweight_package_split_uses_package_paths_without_legacy_shims():
    from kernel.evaluation.evaluator import BenchmarkEvaluator
    from kernel.evaluation.metrics import run_context_ablation_v2
    from kernel.features.memory import LayeredMemory
    from kernel.providers.clients import FakeModelClient as ProviderFakeModelClient

    assert BenchmarkEvaluator is not None
    assert LayeredMemory is not None
    assert ProviderFakeModelClient is not None
    assert callable(run_context_ablation_v2)
    for legacy_module in ("evaluator.py", "metrics.py", "models.py", "memory.py"):
        assert not (Path("kernel") / legacy_module).exists()


def test_packaging_discovers_kernel_subpackages():
    pyproject_text = Path("pyproject.toml").read_text(encoding="utf-8")

    assert "[tool.setuptools.packages.find]" in pyproject_text
    assert 'include = ["kernel*", "pauper_agent*"]' in pyproject_text


@pytest.mark.parametrize("script", [
    "collect_resume_metrics.py",
    "run_large_scale_experiments.py",
    "run_provider_experiments.py",
])
def test_experiment_script_help_loads_current_package_paths(script):
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, str(root / "scripts" / script), "--help"],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
