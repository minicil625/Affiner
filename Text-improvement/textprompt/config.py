"""
AppSettings schema and live configuration/dictionary hot-reloader (Task 5.1, Task 4.5).
Extends `promptcore.config.CoreSettings` with TextPrompt-specific sections (`hotkeys`,
`capture`, `paste`, `typo`, `ui`) and watches `config.yaml`, `vocabulary.txt`,
`shorthand.txt`, and `%APPDATA%\\PromptCore\\providers.yaml` using `watchdog`.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from promptcore.config import CoreSettings, deep_merge, get_appdata_dir, load_yaml_dict

logger = logging.getLogger(__name__)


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
    appdata = os.environ.get("APPDATA")
    base = (Path(appdata) / "TextPrompt") if appdata else (Path.home() / ".config" / "TextPrompt")
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundled_resource_dir() -> Path:
    """Return PyInstaller `_MEIPASS` extraction dir when frozen, or project root in dev."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return get_project_root()


def get_user_config_dir() -> Path:
    """
    Return the writable directory for `config.yaml`, `vocabulary.txt`, and `shorthand.txt`.
    In source/dev mode (or portable writable directory), uses `get_project_root()`.
    When frozen in a non-writable directory (e.g. `Program Files`), copies bundled default
    files to `%APPDATA%\\TextPrompt` on first run and uses that directory.
    """
    proj = get_project_root()
    if not getattr(sys, "frozen", False):
        return proj

    # If the executable directory already has config.yaml and is writable, support portable mode
    test_file = proj / ".write_test"
    try:
        test_file.touch()
        test_file.unlink()
        if (proj / "config.yaml").exists():
            return proj
    except OSError:
        pass

    user_dir = get_textprompt_appdata_dir()
    bundle_dir = get_bundled_resource_dir()
    for fname in ("config.yaml", "vocabulary.txt", "shorthand.txt"):
        target = user_dir / fname
        if not target.exists():
            for candidate_src in (proj / fname, bundle_dir / fname):
                if candidate_src.exists():
                    try:
                        shutil.copy2(candidate_src, target)
                    except OSError:
                        pass
                    break
    return user_dir


def load_app_settings(
    config_path: Path | str | None = None,
    providers_override_path: Path | str | None = None,
    on_error: Callable[[str], None] | None = None,
) -> AppSettings:
    """
    Load `AppSettings` by merging:
      1. Built-in defaults
      2. `%APPDATA%\\PromptCore\\providers.yaml` (discovered models/limits from check_providers.py)
      3. Project `config.yaml` (explicit user configuration takes precedence)
    Falls back to defaults if YAML syntax or schema validation fails.
    """
    cfg_file = Path(config_path) if config_path else (get_project_root() / "config.yaml")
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
            try:
                on_error("Config error; using defaults")
            except Exception:
                pass
        return AppSettings()


def _format_yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return f'"{value}"' if isinstance(value, str) else yaml.safe_dump(value).strip()


def save_config_field(
    config_path: Path | str | None,
    section: str,
    key: str,
    value: Any,
) -> bool:
    """
    Update a single `section.key` in `config.yaml` while preserving all user comments
    and formatting when the file already exists.
    """
    cfg_file = Path(config_path) if config_path else (get_user_config_dir() / "config.yaml")
    try:
        if cfg_file.exists():
            raw_text = cfg_file.read_text(encoding="utf-8")
            lines = raw_text.splitlines(keepends=True)
            sec_header_re = re.compile(rf"^({re.escape(section)}\s*:\s*(?:#.*)?\r?\n?)$")
            top_level_re = re.compile(r"^[A-Za-z0-9_]+\s*:")
            key_line_re = re.compile(rf"^(\s+{re.escape(key)}\s*:\s*)([^\r\n#]*?)(\s*(?:#.*)?\r?\n?)$")

            in_section = False
            replaced = False
            scalar_str = _format_yaml_scalar(value)
            for idx, line in enumerate(lines):
                if not in_section:
                    if sec_header_re.match(line):
                        in_section = True
                else:
                    if top_level_re.match(line):
                        # Reached next top-level section without finding key; insert before it
                        lines.insert(idx, f"  {key}: {scalar_str}\n")
                        replaced = True
                        break
                    m_key = key_line_re.match(line)
                    if m_key:
                        prefix, _, trailing = m_key.groups()
                        lines[idx] = f"{prefix}{scalar_str}{trailing}"
                        replaced = True
                        break

            if in_section and not replaced:
                if lines and not lines[-1].endswith(("\n", "\r")):
                    lines[-1] += "\n"
                lines.append(f"  {key}: {scalar_str}\n")
                replaced = True

            if replaced:
                cfg_file.write_text("".join(lines), encoding="utf-8")
                return True

        data = load_yaml_dict(cfg_file) if cfg_file.exists() else {}
        sec_dict = data.setdefault(section, {})
        if isinstance(sec_dict, dict):
            sec_dict[key] = value
        cfg_file.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return True
    except Exception as exc:
        logger.warning("Failed to save setting %s.%s to %s: %s", section, key, cfg_file, exc)
        return False


class _DebouncedReloadHandler(FileSystemEventHandler):
    """Watches config and dictionary files and triggers a debounced callback on modification."""

    def __init__(
        self,
        watched_filenames: set[str],
        callback: Callable[[Path], None],
        debounce_s: float = 0.25,
    ) -> None:
        super().__init__()
        self.watched_filenames = {name.lower() for name in watched_filenames}
        self.callback = callback
        self.debounce_s = debounce_s
        self._last_fired: dict[str, float] = {}
        self._suppressed_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def suppress(self, filename: str, duration_s: float = 0.8) -> None:
        """Temporarily ignore watchdog events for `filename` caused by an internal self-save."""
        with self._lock:
            self._suppressed_until[filename.lower()] = time.monotonic() + duration_s

    def on_modified(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            return
        src_path = Path(str(event.src_path))
        fname = src_path.name.lower()
        if fname not in self.watched_filenames:
            return
        now = time.monotonic()
        with self._lock:
            if now < self._suppressed_until.get(fname, 0.0):
                return
            last = self._last_fired.get(fname, 0.0)
            if (now - last) < self.debounce_s:
                return
            self._last_fired[fname] = now
        try:
            self.callback(src_path)
        except Exception as exc:
            logger.warning("Hot-reload callback error for %s: %s", src_path, exc)

    def on_created(self, event: FileSystemEvent) -> None:
        self.on_modified(event)


class ConfigWatcher:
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
        self.project_dir = project_dir or get_user_config_dir()
        self.appdata_dir = appdata_dir or get_appdata_dir()
        self.on_file_changed = on_file_changed
        self._observer: Observer | None = None
        self._handler: _DebouncedReloadHandler | None = None

    def suppress_file(self, filename: str, duration_s: float = 0.8) -> None:
        """Suppress watchdog reload notifications for `filename` during internal writes."""
        if self._handler is not None:
            self._handler.suppress(filename, duration_s=duration_s)

    def start(self) -> None:
        if self._observer is not None or self.on_file_changed is None:
            return
        watched_names = {"config.yaml", "vocabulary.txt", "shorthand.txt", "providers.yaml"}
        handler = _DebouncedReloadHandler(watched_names, self.on_file_changed)
        self._handler = handler
        obs = Observer()
        if self.project_dir.exists():
            obs.schedule(handler, str(self.project_dir), recursive=False)
        if self.appdata_dir.exists() and self.appdata_dir != self.project_dir:
            obs.schedule(handler, str(self.appdata_dir), recursive=False)
        obs.daemon = True
        obs.start()
        self._observer = obs
        logger.debug("Started watchdog ConfigWatcher on %s", self.project_dir)

    def stop(self) -> None:
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=1.5)
            except Exception:
                pass
            self._observer = None