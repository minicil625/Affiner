# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-folder specification for TextPrompt AI (`dist\\TextPromptAI\\TextPromptAI.exe`)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

PROJECT_ROOT = Path(SPECPATH).resolve()

datas = [
    (str(PROJECT_ROOT / "config.yaml"), "."),
    (str(PROJECT_ROOT / "vocabulary.txt"), "."),
    (str(PROJECT_ROOT / "shorthand.txt"), "."),
]
datas += collect_data_files("promptcore")
datas += collect_data_files("symspellpy")

hiddenimports = (
    collect_submodules("promptcore")
    + [
        "pystray._win32",
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "keyring.backends.Windows",
        "win32timezone",
        "h2",
        "httpcore",
        "watchdog.observers.read_directory_changes",
    ]
)

a = Analysis(
    [str(PROJECT_ROOT / "textprompt" / "main.py")],
    pathex=[str(PROJECT_ROOT), str(PROJECT_ROOT.parent / "promptcore")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "torch",
        "torchaudio",
        "torchvision",
        "matplotlib",
        "scipy",
        "pytest",
        "IPython",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TextPromptAI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="TextPromptAI",
)
