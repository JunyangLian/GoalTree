# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir specification for the portable PauperAgent launcher."""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).resolve()
datas = [
    (str(ROOT / 'kernel' / 'web_assets'), 'kernel/web_assets'),
    (str(ROOT / 'kernel' / 'bundled_skills'), 'kernel/bundled_skills'),
    # Helper scripts spawned via sys.executable in the frozen app.
    (str(ROOT / 'kernel' / 'pdf_worker.py'), 'kernel'),
    (str(ROOT / 'kernel' / 'folder_picker.py'), 'kernel'),
    (str(ROOT / 'kernel' / 'mcp_docs_server.py'), 'kernel'),
]
# The WebView2 bridge injects these scripts at runtime.
datas += collect_data_files('webview', includes=['js/**/*.js'])
# The launcher imports the Workbench statically; lazy imports inside kernel are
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
    'kernel.evaluation', 'kernel.improver', 'kernel.improver_cli',
    'pauper_agent.improver', 'pauper_agent.learning',
    'pytest', 'tests', 'setuptools', 'pip',
]

a = Analysis(
    [str(ROOT / 'pauper_agent' / 'desktop.py')],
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
    name='PauperAgent',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / 'kernel' / 'web_assets' / 'icons' / 'goaltree.ico'),
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='PauperAgent',
)
