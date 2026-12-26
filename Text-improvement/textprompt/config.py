"""
AppSettings schema and live configuration/dictionary hot-reloader (Task 5.1, Task 4.5).
Extends `promptcore.config.CoreSettings` with TextPrompt-specific sections (`hotkeys`,
`capture`, `paste`, `typo`, `ui`) and delegates config I/O and watching to `promptcore.desktop.config_io`.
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

_DEFAULT_USER_FILES = ("config.yaml", "vocabulary.txt", "shorthand.txt")
_WATCHED_FILENAMES = {"config.yaml", "vocabulary.txt", "shorthand.txt", "providers.yaml"}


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
        if not process_name:
            return False
        low = process_name.strip().lower()
        return any(app.strip().lower() == low for app in self.privacy.excluded_apps)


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


def load_app_settings(
    config_path: Path | str | None = None,
    providers_override_path: Path | str | None = None,
    on_error: Callable[[str], None] | None = None,
) -> AppSettings:
    """
    Load `AppSettings` by merging:
      1. Built-in defaults
      2. `%APPDATA%\\PromptCore\\providers.yaml` (discovered models/limits from check_providers.py)
      3. User `config.yaml` (explicit user configuration takes precedence)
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
    `shorthand.txt`, and `%APPDATA%\\PromptCore\\providers.yaml` without restarting (Task 5.1).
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
    "CaptureConfig",
    "ConfigWatcher",
    "HotkeysConfig",
    "PasteConfig",
    "TypoConfig",
    "UIConfig",
    "_format_yaml_scalar",
    "get_bundled_resource_dir",
    "get_project_root",
    "get_textprompt_appdata_dir",
    "get_user_config_dir",
    "load_app_settings",
    "save_config_field",
]