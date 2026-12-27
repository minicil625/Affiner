# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller one-folder specification for VoicePrompt AI (`dist\\VoicePromptAI\\VoicePromptAI.exe`)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

PROJECT_ROOT = Path(SPECPATH).resolve()

datas = [
    (str(PROJECT_ROOT / "config.yaml"), "."),
    (str(PROJECT_ROOT / "vocabulary.txt"), "."),
]

# Bundle local Silero VAD ONNX model if present in project assets/models
for rel_candidate in (
    Path("voiceprompt") / "assets" / "silero_vad.onnx",
    Path("models") / "silero_vad.onnx",
    Path("silero_vad.onnx"),
):
    candidate = PROJECT_ROOT / rel_candidate
    if candidate.exists():
        datas.append((str(candidate), str(rel_candidate.parent)))

datas += collect_data_files("promptcore")
datas += collect_data_files("sounddevice")
datas += collect_data_files("soundfile")
datas += collect_data_files("_sounddevice_data")
datas += collect_data_files("_soundfile_data")

binaries = []
binaries += collect_dynamic_libs("onnxruntime")
binaries += collect_dynamic_libs("_sounddevice_data")
binaries += collect_dynamic_libs("_soundfile_data")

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
        "onnxruntime",
        "watchdog.observers.read_directory_changes",
    ]
)

a = Analysis(
    [str(PROJECT_ROOT / "voiceprompt" / "main.py")],
    pathex=[str(PROJECT_ROOT), str(PROJECT_ROOT.parent / "promptcore")],
    binaries=binaries,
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
    name="VoicePromptAI",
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
    name="VoicePromptAI",
)
