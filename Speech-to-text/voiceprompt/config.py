"""
AppSettings schema and live configuration/dictionary hot-reloader for VoicePrompt AI (Task 5.1, Task 4.5).
Extends `promptcore.config.CoreSettings` with VoicePrompt-specific sections (`hotkeys`,
`recording`, `stt`, `paste`, `ui`) and delegates config I/O and watching to `promptcore.desktop.config_io`.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from promptcore.config import CoreSettings, deep_merge, get_appdata_dir, load_yaml_dict
from promptcore.desktop.config_io import ConfigWatcher as _SharedConfigWatcher
from promptcore.desktop.config_io import format_yaml_scalar as _format_yaml_scalar
from promptcore.desktop.config_io import (
    get_app_appdata_dir,
    resolve_user_config_dir,
)
from promptcore.desktop.config_io import get_bundled_resource_dir as _get_bundled_resource_dir
from promptcore.desktop.config_io import save_config_field as _shared_save_config_field
from pydantic import BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)

_DEFAULT_USER_FILES = ("config.yaml", "vocabulary.txt")
_WATCHED_FILENAMES = {"config.yaml", "vocabulary.txt", "providers.yaml"}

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
    single_call: bool = False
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
        if not process_name:
            return False
        low = process_name.strip().lower()
        return any(app.strip().lower() == low for app in self.privacy.excluded_apps)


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


def load_app_settings(
    config_path: Path | str | None = None,
    providers_override_path: Path | str | None = None,
    on_error: Callable[[str], None] | None = None,
) -> AppSettings:
    """
    Load `AppSettings` by merging:
      1. Built-in defaults
      2. `%APPDATA%\\PromptCore\\providers.yaml`
      3. User `config.yaml`
    Falls back to defaults if YAML syntax or schema validation fails.
    """
    cfg_file = Path(config_path) if config_path else (get_user_config_dir() / "config.yaml")
    prov_file = (
        Path(providers_override_path)
        if providers_override_path
        else (get_appdata_dir() / "providers.yaml")
    )

    try:
        merged: dict[str, Any] = {}
        if prov_file.exists():
            merged = deep_merge(merged, load_yaml_dict(prov_file))
        if cfg_file.exists():
            merged = deep_merge(merged, load_yaml_dict(cfg_file))
        return AppSettings.model_validate(merged)
    except (yaml.YAMLError, ValidationError, OSError) as exc:
        msg = f"Invalid config.yaml ({exc}); falling back to default settings."
        logger.error(msg)
        if on_error:
            with contextlib.suppress(Exception):
                on_error("Config error; using defaults")
        return AppSettings()


def save_config_field(
    config_path: Path | str | None,
    section: str,
    key: str,
    value: Any,
) -> bool:
    """Atomically update a single `section.key` in `config.yaml` preserving comments."""
    cfg_file = Path(config_path) if config_path else (get_user_config_dir() / "config.yaml")
    return _shared_save_config_field(cfg_file, section, key, value)


class ConfigWatcher(_SharedConfigWatcher):
    """
    Background `watchdog` observer that hot-reloads `config.yaml`, `vocabulary.txt`,
    and `%APPDATA%\\PromptCore\\providers.yaml` without restarting (Task 5.1).
    """

    def __init__(
        self,
        project_dir: Path | None = None,
        appdata_dir: Path | None = None,
        on_file_changed: Callable[[Path], None] | None = None,
    ) -> None:
        super().__init__(
            project_dir=project_dir or get_user_config_dir(),
            watched_filenames=_WATCHED_FILENAMES,
            appdata_dir=appdata_dir or get_appdata_dir(),
            on_file_changed=on_file_changed,
        )


__all__ = [
    "AppSettings",
    "ConfigWatcher",
    "HotkeysConfig",
    "LocalDeviceName",
    "LocalWhisperModelName",
    "PasteConfig",
    "RecordingConfig",
    "STTConfig",
    "STTProfileName",
    "UIConfig",
    "_format_yaml_scalar",
    "get_bundled_resource_dir",
    "get_project_root",
    "get_user_config_dir",
    "get_voiceprompt_appdata_dir",
    "load_app_settings",
    "save_config_field",
]
