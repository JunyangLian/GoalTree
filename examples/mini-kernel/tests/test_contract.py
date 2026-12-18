import subprocess
import sys
from pathlib import Path

import mini_kernel


def test_mini_kernel_module_and_public_exports():
    assert mini_kernel.Kernel is not None
    assert mini_kernel.FakeModelClient is not None
    assert not hasattr(mini_kernel, "MiniAgent")
    result = subprocess.run([sys.executable, "-m", "mini_kernel", "--help"], capture_output=True, text=True, check=True)
    assert "Teaching-sized Kernel agent harness" in result.stdout


def test_readme_main_mapping_points_to_existing_files():
    repo_root = Path(__file__).resolve().parents[3]
    main_files = [
        "kernel/cli.py",
        "kernel/runtime.py",
        "kernel/agent_loop.py",
        "kernel/context_manager.py",
        "kernel/providers/clients.py",
        "kernel/tool_executor.py",
        "kernel/tools.py",
        "kernel/task_state.py",
        "kernel/run_store.py",
        "kernel/workspace.py",
    ]
    for path in main_files:
        assert (repo_root / path).exists()
