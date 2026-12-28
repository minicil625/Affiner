"""
Shared configuration directory resolution, comment-preserving atomic YAML field saves,
and debounced `watchdog` hot-reloading (including `on_moved` for atomic-save editors).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from promptcore.config import deep_merge, get_appdata_dir, load_yaml_dict

logger = logging.getLogger(__name__)

SettingsT = TypeVar("SettingsT", bound=BaseModel)


def is_app_excluded(process_name: str, excluded_apps: Iterable[str]) -> bool:
    """Case-insensitive check whether `process_name` matches any entry in `excluded_apps`."""
    if not process_name:
        return False
    low = process_name.strip().lower()
    return any(app.strip().lower() == low for app in excluded_apps)


def load_merged_settings(
    settings_cls: type[SettingsT],
    config_path: Path | str,
    providers_override_path: Path | str | None = None,
    *,
    on_error: Callable[[str], None] | None = None,
    fallback: SettingsT | None = None,
    fail_closed: Callable[[SettingsT], None] | None = None,
) -> SettingsT:
    """
    Load a Pydantic desktop settings model by merging:
      1. Built-in defaults (`settings_cls().model_dump()`)
      2. `%APPDATA%\\PromptCore\\providers.yaml` (or `providers_override_path`)
      3. User `config.yaml` (`config_path`, highest precedence)
    On YAML/validation/IO error: retains `fallback` if provided (hot-reload), or
    constructs `settings_cls()` and applies `fail_closed` on cold startup.
    """
    cfg_file = Path(config_path)
    prov_file = (
        Path(providers_override_path)
        if providers_override_path
        else (get_appdata_dir() / "providers.yaml")
    )

    try:
        merged: dict[str, Any] = settings_cls().model_dump()
        if prov_file.exists():
            merged = deep_merge(merged, load_yaml_dict(prov_file))
        if cfg_file.exists():
            merged = deep_merge(merged, load_yaml_dict(cfg_file))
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
    Return the writable directory for `config.yaml` and user dictionaries.
    Cached per `(project_root, app_dir_name, default_files)` to avoid repeated disk probes.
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


def format_yaml_scalar(value: Any) -> str:
    """Safely format a scalar value for inline YAML assignment (escapes quotes/newlines)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return str(yaml.safe_dump(value, default_flow_style=True)).strip()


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


_CONFIG_WRITE_LOCK = threading.Lock()
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^[|>](?:[+-]?\d*|\d+[+-]?)$")


def _flow_brace_delta(line: str) -> int:
    """Return net opening minus closing YAML flow brackets/braces (`[`, `{` vs `]`, `}`) outside quotes."""
    in_single = False
    in_double = False
    escaped = False
    delta = 0
    idx = 0
    while idx < len(line):
        ch = line[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if in_double and ch == "\\":
            escaped = True
            idx += 1
            continue
        if in_single:
            if ch == "'":
                if idx + 1 < len(line) and line[idx + 1] == "'":
                    idx += 2
                    continue
                in_single = False
            idx += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            idx += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "#":
            break
        elif ch in ("[", "{"):
            delta += 1
        elif ch in ("]", "}"):
            delta -= 1
        idx += 1
    return delta


def _split_yaml_value_and_comment(rest: str) -> tuple[str, str]:
    """
    Split the remainder of a YAML `key: <rest>` line into `(value_part, trailing_comment_and_eol)`,
    ignoring `#` characters inside single- or double-quoted strings (including YAML `''` escapes).
    Unquoted apostrophes (e.g. `don't # note`) do not start a single-quoted YAML string.
    """
    eol = ""
    if rest.endswith("\r\n"):
        eol = "\r\n"
        body = rest[:-2]
    elif rest.endswith("\n"):
        eol = "\n"
        body = rest[:-1]
    elif rest.endswith("\r"):
        eol = "\r"
        body = rest[:-1]
    else:
        body = rest

    in_single = False
    in_double = False
    escaped = False
    idx = 0
    while idx < len(body):
        ch = body[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if in_double and ch == "\\":
            escaped = True
            idx += 1
            continue
        if in_single:
            if ch == "'":
                if idx + 1 < len(body) and body[idx + 1] == "'":
                    idx += 2
                    continue
                in_single = False
            idx += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            idx += 1
            continue
        # Only enter quoted state when the quote opens a YAML scalar/flow item
        prev_ch = body[idx - 1] if idx > 0 else " "
        if ch == "'" and (idx == 0 or prev_ch in (" ", "\t", "[", "{", ",", ":")):
            in_single = True
        elif ch == '"' and (idx == 0 or prev_ch in (" ", "\t", "[", "{", ",", ":")):
            in_double = True
        elif ch == "#" and (idx == 0 or prev_ch.isspace()):
            # Include leading whitespace before `#` in trailing comment
            ws_start = idx
            while ws_start > 0 and body[ws_start - 1] in (" ", "\t"):
                ws_start -= 1
            return body[:ws_start], body[ws_start:] + eol
        idx += 1

    return body, eol


def _is_block_child_line(line: str) -> bool:
    """Return True if `line` is a deeper-indented YAML block child (4+ spaces or 2+ spaces `- `)."""
    stripped = line.lstrip(" ")
    if not stripped.strip() or stripped.startswith("#"):
        return False
    indent = len(line) - len(stripped)
    return indent >= 4 or (indent >= 2 and stripped.startswith("- "))


def _is_block_scalar_content_line(line: str) -> bool:
    """Return True if `line` is a non-blank indented line belonging to a 2-space key's block scalar."""
    stripped = line.lstrip(" ")
    if not stripped.strip():
        return False
    indent = len(line) - len(stripped)
    return indent >= 3


def save_config_field(
    config_path: Path | str,
    section: str,
    key: str,
    value: Any,
) -> bool:
    """
    Atomically update a single top-level `section.key` (2-space indented) in `config.yaml`
    while preserving all user comments and formatting when the file already exists.
    Validates the resulting YAML before writing and falls back to safe full-dict serialization
    if comment-preserving editing cannot safely represent the change.
    """
    cfg_file = Path(config_path)
    with _CONFIG_WRITE_LOCK:
        try:
            if cfg_file.exists():
                raw_text = cfg_file.read_text(encoding="utf-8")
                lines = raw_text.splitlines(keepends=True)
                sec_header_re = re.compile(rf"^({re.escape(section)}\s*:\s*(?:#.*)?\r?\n?)$")
                top_level_re = re.compile(r"^[A-Za-z0-9_-]+\s*:")
                # Match exact 2-space indentation so nested 4-space keys inside the section are not matched.
                # Use horizontal [ \t]* (never \s*) so a newline after `key:` is not absorbed into prefix!
                key_prefix_re = re.compile(rf"^(  {re.escape(key)}[ \t]*:[ \t]*)(.*)$", re.DOTALL)

                in_section = False
                replaced = False
                scalar_str = format_yaml_scalar(value)
                for idx, line in enumerate(lines):
                    if not in_section:
                        if sec_header_re.match(line):
                            in_section = True
                    else:
                        if top_level_re.match(line):
                            lines.insert(idx, f"  {key}: {scalar_str}\n")
                            replaced = True
                            break
                        m_key = key_prefix_re.match(line)
                        if m_key:
                            prefix, rest = m_key.groups()
                            old_val, trailing = _split_yaml_value_and_comment(rest)
                            if not trailing.endswith(("\n", "\r")):
                                trailing += "\n"
                            sep = "" if prefix.endswith((" ", "\t")) else " "
                            # Ensure whitespace precedes an inline `#` comment when old_val was empty
                            if trailing.startswith("#"):
                                trailing = f"  {trailing}"
                            lines[idx] = f"{prefix}{sep}{scalar_str}{trailing}"

                            old_stripped = old_val.strip()
                            flow_depth = _flow_brace_delta(old_stripped) if old_stripped else 0
                            if not old_stripped:
                                # Block collection: drop deeper-indented `- item` or nested key lines
                                del_idx = idx + 1
                                while del_idx < len(lines):
                                    nxt = lines[del_idx]
                                    if _is_block_child_line(nxt):
                                        lines.pop(del_idx)
                                        continue
                                    stripped_nxt = nxt.lstrip(" ")
                                    indent = len(nxt) - len(stripped_nxt)
                                    if not stripped_nxt.strip() or (stripped_nxt.startswith("#") and indent >= 2):
                                        look = del_idx + 1
                                        has_more_children = False
                                        while look < len(lines):
                                            s_look = lines[look].lstrip(" ")
                                            if not s_look.strip() or (s_look.startswith("#") and (len(lines[look]) - len(s_look)) >= 2):
                                                look += 1
                                                continue
                                            has_more_children = _is_block_child_line(lines[look])
                                            break
                                        if has_more_children:
                                            lines.pop(del_idx)
                                            continue
                                    break
                            elif _BLOCK_SCALAR_HEADER_RE.match(old_stripped):
                                # Block scalar (`|`, `>`, `|-`, `>-`, etc.): drop indented body lines
                                del_idx = idx + 1
                                while del_idx < len(lines):
                                    nxt = lines[del_idx]
                                    if _is_block_scalar_content_line(nxt):
                                        lines.pop(del_idx)
                                        continue
                                    if not nxt.strip():
                                        look = del_idx + 1
                                        while look < len(lines) and not lines[look].strip():
                                            look += 1
                                        if look < len(lines) and _is_block_scalar_content_line(lines[look]):
                                            lines.pop(del_idx)
                                            continue
                                    break
                            elif flow_depth > 0:
                                # Multi-line flow collection (`[` or `{` unclosed on the first line)
                                del_idx = idx + 1
                                while del_idx < len(lines) and flow_depth > 0:
                                    flow_depth += _flow_brace_delta(lines.pop(del_idx))

                            replaced = True
                            break

                if in_section and not replaced:
                    if lines and not lines[-1].endswith(("\n", "\r")):
                        lines[-1] += "\n"
                    lines.append(f"  {key}: {scalar_str}\n")
                    replaced = True

                if replaced:
                    candidate = "".join(lines)
                    try:
                        parsed = yaml.safe_load(candidate)
                        if isinstance(parsed, dict) and isinstance(parsed.get(section), dict) and key in parsed[section]:
                            _atomic_write_text(cfg_file, candidate)
                            return True
                    except yaml.YAMLError:
                        logger.debug(
                            "Comment-preserving YAML edit for %s.%s failed validation; falling back to safe_dump.",
                            section,
                            key,
                        )

            data = load_yaml_dict(cfg_file) if cfg_file.exists() else {}
            sec_dict = data.setdefault(section, {})
            if isinstance(sec_dict, dict):
                sec_dict[key] = value
            _atomic_write_text(cfg_file, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            return True
        except Exception as exc:
            logger.warning("Failed to save setting %s.%s to %s: %s", section, key, cfg_file, exc)
            return False


class ConfigWatcher:
    """
    Background `watchdog` observer that hot-reloads watched config/dictionary files
    without restarting, including atomic rename/replace saves (`on_moved`).
    """

    def __init__(
        self,
        *,
        project_dir: Path,
        watched_filenames: set[str],
        appdata_dir: Path | None = None,
        on_file_changed: Callable[[Path], None] | None = None,
        debounce_s: float = 0.25,
    ) -> None:
        self.project_dir = project_dir
        self.appdata_dir = appdata_dir or get_appdata_dir()
        self.watched_filenames = {name.lower() for name in watched_filenames}
        self.on_file_changed = on_file_changed
        self.debounce_s = debounce_s
        self._observer: Any = None
        self._handler: Any = None

    def suppress_file(self, filename: str, duration_s: float = 0.8) -> None:
        """Suppress watchdog reload notifications for `filename` during internal writes."""
        if self._handler is not None:
            self._handler.suppress(filename, duration_s=duration_s)

    def start(self) -> None:
        if self._observer is not None or self.on_file_changed is None:
            return
        from watchdog.events import FileSystemEvent, FileSystemEventHandler
        from watchdog.observers import Observer

        watched = self.watched_filenames
        cb = self.on_file_changed
        debounce = self.debounce_s

        class _DebouncedReloadHandler(FileSystemEventHandler):
            def __init__(self) -> None:
                super().__init__()
                self._timers: dict[str, threading.Timer] = {}
                self._suppressed_until: dict[str, float] = {}
                self._stopped = False
                self._lock = threading.Lock()

            def suppress(self, filename: str, duration_s: float = 0.8) -> None:
                fname = filename.lower()
                with self._lock:
                    self._suppressed_until[fname] = time.monotonic() + duration_s
                    pending = self._timers.pop(fname, None)
                    if pending is not None:
                        pending.cancel()

            def cancel_all(self) -> None:
                with self._lock:
                    self._stopped = True
                    for pending in self._timers.values():
                        pending.cancel()
                    self._timers.clear()

            def _fire(self, fname: str, src_path: Path, timer_ref: threading.Timer) -> None:
                with self._lock:
                    if self._stopped:
                        return
                    if self._timers.get(fname) is timer_ref:
                        self._timers.pop(fname, None)
                    if time.monotonic() < self._suppressed_until.get(fname, 0.0):
                        return
                try:
                    cb(src_path)
                except Exception as exc:
                    logger.warning("Hot-reload callback error for %s: %s", src_path, exc)

            def _handle_path(self, raw_path: Any) -> None:
                src_path = Path(str(raw_path))
                fname = src_path.name.lower()
                if fname not in watched:
                    return
                now = time.monotonic()
                with self._lock:
                    if self._stopped or now < self._suppressed_until.get(fname, 0.0):
                        return
                    existing = self._timers.pop(fname, None)
                    if existing is not None:
                        existing.cancel()
                    timer: threading.Timer
                    timer = threading.Timer(debounce, lambda: self._fire(fname, src_path, timer))
                    timer.daemon = True
                    timer.name = f"config-debounce-{fname}"
                    self._timers[fname] = timer
                    timer.start()

            def on_modified(self, event: FileSystemEvent) -> None:
                if not event.is_directory:
                    self._handle_path(event.src_path)

            def on_created(self, event: FileSystemEvent) -> None:
                if not event.is_directory:
                    self._handle_path(event.src_path)

            def on_moved(self, event: FileSystemEvent) -> None:
                if not event.is_directory:
                    dest = getattr(event, "dest_path", None)
                    if dest:
                        self._handle_path(dest)

        handler = _DebouncedReloadHandler()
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
        if self._handler is not None:
            with contextlib.suppress(Exception):
                self._handler.cancel_all()
        if self._observer is not None:
            with contextlib.suppress(Exception):
                self._observer.stop()
                self._observer.join(timeout=1.5)
            self._observer = None
