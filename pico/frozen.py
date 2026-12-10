"""Spawn Python helper scripts from both source checkouts and the frozen app.

In a PyInstaller build ``sys.executable`` is ``GoalTree.exe``, not a Python
interpreter. The launcher understands ``--run-python-script <path>`` and runs
the bundled helper with its embedded interpreter, keeping the same behaviour
as ``python -I script.py`` in a source checkout.
"""
import sys
from pathlib import Path


def helper_command(script, *args, flags=('-I',)):
    script = Path(script).resolve()
    extra = [str(arg) for arg in args]
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--run-python-script', str(script)] + extra
    return [sys.executable, *flags, str(script)] + extra
