"""
Unified `AppSettings` schema for Affiner (selected text + voice dictation).
Extends `promptcore.config.CoreSettings` and delegates read-only `config.yaml` +
atomic `state.json` persistence to `promptcore.desktop.config_io`.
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

_DEFAULT_USER_FILES = ("config.yaml", "vocabulary.txt", "shorthand.txt")

STTProfileName = Literal["stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"]
LocalWhisperModelName = Literal["base.en", "small.en"]
LocalDeviceName = Literal["cpu", "cuda"]


class HotkeysConfig(BaseModel):
    # Text shortcuts
    refine_selection: str = "ctrl+alt+space"
    mode_1: str = "ctrl+alt+1"
    mode_2: str = "ctrl+alt+2"
    mode_3: str = "ctrl+alt+3"
    cycle_mode: str = "ctrl+alt+m"
    undo_last: str = "ctrl+alt+z"

    # Voice shortcuts
    push_to_talk: str = "ctrl+win"
    toggle_record: str = "ctrl+alt+shift+space"
    rerun_last: str = "ctrl+alt+r"
    one_shot_json_modifier: str = "shift"


class VoiceConfig(BaseModel):
    enabled: bool = True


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
        """Resolve active STT provider order according to `profile` unless `chain` was customized."""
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


class CaptureConfig(BaseModel):
    copy_timeout_ms: int = Field(default=300, ge=50, le=3000)
    max_chars: int = Field(default=6000, ge=100, le=50000)
    copy_rules: dict[str, str] = Field(
        default_factory=lambda: {
            "WindowsTerminal.exe": "ctrl+shift+c",
            "cmd.exe": "ctrl+shift+c",
            "powershell.exe": "ctrl+shift+c",
            "pwsh.exe": "ctrl+shift+c",
            "alacritty.exe": "ctrl+shift+c",
            "wezterm-gui.exe": "ctrl+shift+c",
        }
    )

    def get_copy_shortcut(self, process_name: str) -> str:
        low = process_name.lower()
        for app_exe, shortcut in self.copy_rules.items():
            if app_exe.lower() == low:
                return shortcut
        return "ctrl+c"


class PasteConfig(BaseModel):
    restore_clipboard: bool = True
    restore_delay_ms: int = Field(default=400, ge=50, le=5000)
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


class TypoConfig(BaseModel):
    enabled: bool = True
    extra_dictionaries: list[str] = Field(default_factory=list)


class UIConfig(BaseModel):
    overlay: bool = True
    sounds: bool = True
    done_sound: bool = False


class AppSettings(CoreSettings):
    """Unified CoreSettings + Text & Voice desktop settings for Affiner."""

    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    paste: PasteConfig = Field(default_factory=PasteConfig)
    typo: TypoConfig = Field(default_factory=TypoConfig)
    ui: UIConfig = Field(default_factory=UIConfig)

    def is_app_excluded(self, process_name: str) -> bool:
        return is_app_excluded(process_name, self.privacy.excluded_apps)


def get_affiner_appdata_dir() -> Path:
    """Return `%APPDATA%\\Affiner` on Windows or `~/.config/Affiner` elsewhere."""
    return get_app_appdata_dir("Affiner")


def get_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundled_resource_dir() -> Path:
    """Return PyInstaller `_MEIPASS` extraction dir when frozen, or project root in dev."""
    return _get_bundled_resource_dir(get_project_root())


def get_user_config_dir() -> Path:
    """Return the writable directory for `config.yaml`, `vocabulary.txt`, and `shorthand.txt`."""
    return resolve_user_config_dir(get_project_root(), "Affiner", _DEFAULT_USER_FILES)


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
    Load `AppSettings` by merging built-in defaults, read-only `config.yaml`,
    and persisted tray/wizard toggles in `state.json`.
    Fails closed (`allow_cloud_text=False`, `allow_cloud_audio=False`) on cold-start YAML errors.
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
    "CaptureConfig",
    "HotkeysConfig",
    "LocalDeviceName",
    "LocalWhisperModelName",
    "PasteConfig",
    "RecordingConfig",
    "STTConfig",
    "STTProfileName",
    "TypoConfig",
    "UIConfig",
    "VoiceConfig",
    "get_affiner_appdata_dir",
    "get_bundled_resource_dir",
    "get_project_root",
    "get_user_config_dir",
    "load_app_settings",
    "save_state_field",
]
