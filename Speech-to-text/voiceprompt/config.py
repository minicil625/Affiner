"""
AppSettings schema and live configuration/dictionary hot-reloader for VoicePrompt AI (Task 5.1, Task 4.5).
Extends `promptcore.config.CoreSettings` with VoicePrompt-specific sections (`hotkeys`,
`recording`, `stt`, `paste`, `ui`) and delegates config I/O and watching to `promptcore.desktop.config_io`.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from promptcore.config import CoreSettings
from promptcore.desktop.config_io import (
    get_app_appdata_dir,
    is_app_excluded,
    load_merged_settings,
    resolve_user_config_dir,
)
from promptcore.desktop.config_io import get_bundled_resource_dir as _get_bundled_resource_dir
from promptcore.desktop.config_io import save_state_field as _shared_save_state_field

logger = logging.getLogger(__name__)

_DEFAULT_USER_FILES = ("config.yaml", "vocabulary.txt")

STTProfileName = Literal["stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"]
LocalWhisperModelName = Literal["base.en", "small.en"]
LocalDeviceName = Literal["cpu", "cuda"]


class HotkeysConfig(BaseModel):
    push_to_talk: str = "ctrl+win"               # hold; alternatives: "right_ctrl", "mouse_x1"
    toggle: str = "ctrl+alt+shift+space"
    mode_1: str = "ctrl+alt+shift+1"
    mode_2: str = "ctrl+alt+shift+2"
    mode_3: str = "ctrl+alt+shift+3"
    cycle_mode: str = "ctrl+alt+shift+m"
    rerun_last: str = "ctrl+alt+shift+r"
    one_shot_json_modifier: str = "shift"


class RecordingConfig(BaseModel):
    pre_roll_ms: int = Field(default=300, ge=0, le=1500)
    post_roll_ms: int = Field(default=200, ge=0, le=1500)
    max_seconds: int = Field(default=120, ge=5, le=600)
    min_seconds: float = Field(default=0.3, ge=0.1, le=5.0)
    device: str | int = "default"


class STTConfig(BaseModel):
    profile: STTProfileName = "stt_cloud"
    chain: list[str] = Field(default_factory=lambda: ["groq", "gemini", "local_light"])
    allow_cloud_audio: bool = True
    groq_model: str = "whisper-large-v3-turbo"
    gemini_model: str = "gemini-2.5-flash-lite"
    local_model: LocalWhisperModelName = "base.en"
    local_device: LocalDeviceName = "cpu"
    local_preload: bool = False
    incremental: bool = True
    incremental_min_speech_s: float = Field(default=15.0, ge=5.0, le=60.0)
    incremental_min_pause_ms: int = Field(default=500, ge=200, le=2500)
    low_confidence_logprob: float = Field(default=-0.7, ge=-3.0, le=0.0)

    def resolved_chain(self) -> list[str]:
        """
        Resolve the active STT provider order according to `profile` (§2.1)
        unless the user explicitly customized `chain`.
        """
        default_chain = ["groq", "gemini", "local_light"]
        if self.profile == "stt_cloud_only":
            return [b for b in self.chain if b in ("groq", "gemini")] or ["groq", "gemini"]
        if self.profile in ("stt_local_light", "stt_local_accurate") and self.chain == default_chain:
            return ["local_light"]
        return list(self.chain)

    def resolved_local_model(self) -> LocalWhisperModelName:
        if self.profile == "stt_local_accurate":
            return "small.en"
        return self.local_model


class PasteConfig(BaseModel):
    restore_clipboard: bool = True
    restore_delay_ms: int = Field(default=400, ge=50, le=5000)
    wait_for_release: bool = False
    rules: dict[str, str] = Field(
        default_factory=lambda: {
            "WindowsTerminal.exe": "ctrl+shift+v",
            "cmd.exe": "ctrl+shift+v",
            "powershell.exe": "ctrl+shift+v",
            "pwsh.exe": "ctrl+shift+v",
            "alacritty.exe": "ctrl+shift+v",
            "wezterm-gui.exe": "ctrl+shift+v",
        }
    )

    def get_paste_shortcut(self, process_name: str) -> str:
        low = process_name.lower()
        for app_exe, shortcut in self.rules.items():
            if app_exe.lower() == low:
                return shortcut
        return "ctrl+v"


class UIConfig(BaseModel):
    overlay: bool = True
    sounds: bool = True
    done_sound: bool = False
    busy_behavior: Literal["ignore", "queue"] = "ignore"


class AppSettings(CoreSettings):
    """Combined shared CoreSettings + VoicePrompt desktop settings."""

    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    paste: PasteConfig = Field(default_factory=PasteConfig)
    ui: UIConfig = Field(default_factory=UIConfig)

    def is_app_excluded(self, process_name: str) -> bool:
        return is_app_excluded(process_name, self.privacy.excluded_apps)


def get_voiceprompt_appdata_dir() -> Path:
    """Return `%APPDATA%\\VoicePrompt` on Windows or `~/.config/VoicePrompt` elsewhere."""
    return get_app_appdata_dir("VoicePrompt")


def get_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundled_resource_dir() -> Path:
    """Return PyInstaller `_MEIPASS` extraction dir when frozen, or project root in dev."""
    return _get_bundled_resource_dir(get_project_root())


def get_user_config_dir() -> Path:
    """Return the writable directory for `config.yaml` and `vocabulary.txt` (cached)."""
    return resolve_user_config_dir(get_project_root(), "VoicePrompt", _DEFAULT_USER_FILES)


def _fail_closed_settings(settings: AppSettings) -> None:
    settings.privacy.allow_cloud_text = False
    settings.stt.allow_cloud_audio = False


def load_app_settings(
    config_path: Path | str | None = None,
    state_path: Path | str | None = None,
    on_error: Callable[[str], None] | None = None,
    *,
    fallback: AppSettings | None = None,
) -> AppSettings:
    """
    Load `AppSettings` by merging:
      1. Built-in defaults
      2. Read-only user `config.yaml`
      3. Persisted tray/wizard UI toggles in `state.json`
    On YAML/validation error: keeps `fallback` if provided (manual reload), or fails closed
    with both cloud audio and cloud text disabled on cold startup.
    """
    cfg_file = Path(config_path) if config_path else (get_user_config_dir() / "config.yaml")
    return load_merged_settings(
        AppSettings,
        cfg_file,
        state_path=state_path,
        on_error=on_error,
        fallback=fallback,
        fail_closed=_fail_closed_settings,
    )


def save_state_field(
    state_path: Path | str | None,
    section: str,
    key: str,
    value: Any,
) -> bool:
    """Atomically persist a single UI toggle (`section.key = value`) to `state.json`."""
    st_file = Path(state_path) if state_path else (get_user_config_dir() / "state.json")
    return _shared_save_state_field(st_file, section, key, value)


__all__ = [
    "AppSettings",
    "HotkeysConfig",
    "LocalDeviceName",
    "LocalWhisperModelName",
    "PasteConfig",
    "RecordingConfig",
    "STTConfig",
    "STTProfileName",
    "UIConfig",
    "get_bundled_resource_dir",
    "get_project_root",
    "get_user_config_dir",
    "get_voiceprompt_appdata_dir",
    "load_app_settings",
    "save_state_field",
]
