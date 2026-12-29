"""
Shared configuration directory resolution, read-only `config.yaml` loading, and atomic
`state.json` persistence for mutable tray/wizard UI toggles (so user comments in
`config.yaml` are never overwritten).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from promptcore.config import deep_merge, load_yaml_dict

logger = logging.getLogger(__name__)

SettingsT = TypeVar("SettingsT", bound=BaseModel)
_STATE_WRITE_LOCK = threading.Lock()


def is_app_excluded(process_name: str, excluded_apps: Iterable[str]) -> bool:
    """Case-insensitive check whether `process_name` matches any entry in `excluded_apps`."""
    if not process_name:
        return False
    low = process_name.strip().lower()
    return any(app.strip().lower() == low for app in excluded_apps)


def _atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically via a same-directory temporary file and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def load_state_dict(state_path: Path | str) -> dict[str, Any]:
    """Load mutable UI state overrides from `state.json`, returning `{}` if absent or unreadable."""
    path = Path(state_path)
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring corrupt or unreadable state file %s: %s", path, exc)
        return {}


def save_state_field(
    state_path: Path | str,
    section: str,
    key: str,
    value: Any,
) -> bool:
    """
    Atomically persist a single UI toggle (`section.key = value`) to `state.json`.
    Leaves `config.yaml` read-only so user formatting and comments are always preserved.
    """
    path = Path(state_path)
    with _STATE_WRITE_LOCK:
        try:
            data = load_state_dict(path)
            sec = data.get(section)
            if not isinstance(sec, dict):
                sec = {}
                data[section] = sec
            sec[key] = value
            _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            return True
        except Exception as exc:
            logger.warning("Failed to save state %s.%s to %s: %s", section, key, path, exc)
            return False


def load_merged_settings(
    settings_cls: type[SettingsT],
    config_path: Path | str,
    state_path: Path | str | None = None,
    *,
    on_error: Callable[[str], None] | None = None,
    fallback: SettingsT | None = None,
    fail_closed: Callable[[SettingsT], None] | None = None,
) -> SettingsT:
    """
    Load a Pydantic desktop settings model by merging:
      1. Built-in defaults (`settings_cls().model_dump()`)
      2. Read-only user `config.yaml` (`config_path`)
      3. Persisted tray/wizard UI state (`state.json`, highest precedence)
    On YAML/validation/IO error: retains `fallback` if provided (manual reload), or
    constructs `settings_cls()` and applies `fail_closed` on cold startup.
    """
    cfg_file = Path(config_path)
    st_file = Path(state_path) if state_path is not None else cfg_file.with_name("state.json")

    try:
        merged: dict[str, Any] = settings_cls().model_dump()
        if cfg_file.exists():
            merged = deep_merge(merged, load_yaml_dict(cfg_file))
        state_data = load_state_dict(st_file)
        if state_data:
            merged = deep_merge(merged, state_data)
        validated: SettingsT = settings_cls.model_validate(merged)
        return validated
    except (yaml.YAMLError, ValidationError, OSError) as exc:
        if fallback is not None:
            logger.error("Invalid config.yaml (%s); retaining previous valid settings.", exc)
            if on_error:
                with contextlib.suppress(Exception):
                    on_error("Config error; keeping previous settings")
            return fallback
        logger.error("Invalid config.yaml (%s); failing closed to local-only defaults.", exc)
        if on_error:
            with contextlib.suppress(Exception):
                on_error("Config error; local-only mode enabled")
        safe_defaults: SettingsT = settings_cls()
        if fail_closed is not None:
            fail_closed(safe_defaults)
        return safe_defaults


def get_app_appdata_dir(app_dir_name: str) -> Path:
    """Return `%APPDATA%\\<app_dir_name>` on Windows or `~/.config/<app_dir_name>` elsewhere."""
    appdata = os.environ.get("APPDATA")
    base = (Path(appdata) / app_dir_name) if appdata else (Path.home() / ".config" / app_dir_name)
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_bundled_resource_dir(project_root: Path) -> Path:
    """Return PyInstaller `_MEIPASS` extraction dir when frozen, or `project_root` in dev."""
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass).resolve()
    return project_root


def _is_dir_writable(path: Path) -> bool:
    """Safely check directory writability using a unique temporary file (race-free)."""
    try:
        with tempfile.NamedTemporaryFile(dir=str(path), prefix=".write_test_", delete=True):
            return True
    except OSError:
        return False


@lru_cache(maxsize=8)
def resolve_user_config_dir(
    project_root: Path,
    app_dir_name: str,
    default_files: tuple[str, ...],
) -> Path:
    """
    Return the writable directory for `config.yaml`, `state.json`, and user dictionaries.
    In source/dev mode (or portable frozen directory with writable `config.yaml`), returns `project_root`.
    When frozen in a non-writable directory (e.g. `Program Files`), copies bundled default
    files to `%APPDATA%\\<app_dir_name>` on first run and returns that directory.
    """
    if not getattr(sys, "frozen", False):
        return project_root

    if (project_root / "config.yaml").exists() and _is_dir_writable(project_root):
        return project_root

    user_dir = get_app_appdata_dir(app_dir_name)
    bundle_dir = get_bundled_resource_dir(project_root)
    for fname in default_files:
        target = user_dir / fname
        if not target.exists():
            for candidate_src in (project_root / fname, bundle_dir / fname):
                if candidate_src.exists():
                    with contextlib.suppress(OSError):
                        shutil.copy2(candidate_src, target)
                    break
    return user_dir


__all__ = [
    "get_app_appdata_dir",
    "get_bundled_resource_dir",
    "is_app_excluded",
    "load_merged_settings",
    "load_state_dict",
    "resolve_user_config_dir",
    "save_state_field",
]
