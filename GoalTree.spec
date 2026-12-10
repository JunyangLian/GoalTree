# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir specification for the portable GoalTree launcher."""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve()
datas = [
    (str(ROOT / 'pico' / 'web_assets'), 'pico/web_assets'),
    (str(ROOT / 'pico' / 'bundled_skills'), 'pico/bundled_skills'),
    # Helper scripts spawned via sys.executable in the frozen app.
    (str(ROOT / 'pico' / 'pdf_worker.py'), 'pico'),
    (str(ROOT / 'pico' / 'folder_picker.py'), 'pico'),
    (str(ROOT / 'pico' / 'mcp_docs_server.py'), 'pico'),
]
# The WebView2 bridge injects these scripts at runtime.
datas += collect_data_files('webview', includes=['js/**/*.js'])
# The launcher imports the Workbench statically; lazy imports inside pico are
# still picked up by bytecode analysis. Avoid collect_submodules(), which
# drags optional evaluation/training stacks (torch, transformers, onnx) into
# the package and makes the build fragile on developer machines.
hiddenimports = [
    # pywebview selects its Windows backend through a runtime import.
    'webview.platforms.winforms',
    'webview.platforms.win32',
    'webview.platforms.edgechromium',
    'clr', 'clr_loader', 'pythonnet',
]
excludes = [
    'onnx', 'onnxruntime', 'onnxconverter_common',
    'torch', 'torchvision', 'torchaudio', 'transformers',
    'PyQt5', 'PySide2', 'PySide6', 'traitlets', 'IPython', 'jupyter',
    'matplotlib', 'scipy', 'pandas', 'geopandas', 'pyarrow', 'sklearn',
    'datasets', 'sentence_transformers',
    'pico.evaluation', 'pico.improver', 'pico.improver_cli',
    'goaltree.scientific', 'goaltree.improver', 'goaltree.learning',
    'pytest', 'tests', 'setuptools', 'pip',
]

a = Analysis(
    [str(ROOT / 'goaltree' / 'desktop.py')],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='GoalTree',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / 'pico' / 'web_assets' / 'icons' / 'goaltree.ico'),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='GoalTree',
)
