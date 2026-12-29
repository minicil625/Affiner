"""
AppSettings schema and live configuration/dictionary hot-reloader (Task 5.1, Task 4.5).
Extends `promptcore.config.CoreSettings` with TextPrompt-specific sections (`hotkeys`,
`capture`, `paste`, `typo`, `ui`) and delegates config I/O and watching to `promptcore.desktop.config_io`.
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


class HotkeysConfig(BaseModel):
    run_active: str = "ctrl+alt+space"
    mode_1: str = "ctrl+alt+1"
    mode_2: str = "ctrl+alt+2"
    mode_3: str = "ctrl+alt+3"
    cycle_mode: str = "ctrl+alt+m"
    undo_last: str = "ctrl+alt+z"


class CaptureConfig(BaseModel):
    auto_select_all: bool = False
    copy_timeout_ms: int = Field(default=300, ge=50, le=3000)
    backup_formats: Literal["all", "text_only"] = "all"
    max_chars: int = Field(default=6000, ge=100, le=50000)
    wait_for_release: bool = False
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
    busy_behavior: Literal["ignore", "queue"] = "ignore"


class AppSettings(CoreSettings):
    """Combined shared CoreSettings + TextPrompt desktop settings."""

    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    paste: PasteConfig = Field(default_factory=PasteConfig)
    typo: TypoConfig = Field(default_factory=TypoConfig)
    ui: UIConfig = Field(default_factory=UIConfig)

    def is_app_excluded(self, process_name: str) -> bool:
        return is_app_excluded(process_name, self.privacy.excluded_apps)


def get_textprompt_appdata_dir() -> Path:
    """Return `%APPDATA%\\TextPrompt` on Windows or `~/.config/TextPrompt` elsewhere."""
    return get_app_appdata_dir("TextPrompt")


def get_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundled_resource_dir() -> Path:
    """Return PyInstaller `_MEIPASS` extraction dir when frozen, or project root in dev."""
    return _get_bundled_resource_dir(get_project_root())


def get_user_config_dir() -> Path:
    """
    Return the writable directory for `config.yaml`, `vocabulary.txt`, and `shorthand.txt`.
    Cached to avoid repeated filesystem write probes.
    """
    return resolve_user_config_dir(get_project_root(), "TextPrompt", _DEFAULT_USER_FILES)


def _fail_closed_settings(settings: AppSettings) -> None:
    settings.privacy.allow_cloud_text = False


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
      3. Persisted tray UI toggles in `state.json`
    On YAML/validation error: keeps `fallback` if provided (manual reload), or fails closed
    with `privacy.allow_cloud_text = False` on cold startup.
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
    "PasteConfig",
    "TypoConfig",
    "UIConfig",
    "get_bundled_resource_dir",
    "get_project_root",
    "get_textprompt_appdata_dir",
    "get_user_config_dir",
    "load_app_settings",
    "save_state_field",
]