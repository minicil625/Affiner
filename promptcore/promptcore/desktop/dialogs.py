"""
Shared desktop utilities: OS file opener, Windows startup registry helpers,
and minimal Tkinter setup-dialog building blocks.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from promptcore.secrets import delete_key, set_key
from promptcore.secrets import get as get_secret

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"
RUN_REG_PATH: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Run"


def open_file_in_os(path: Path) -> None:
    """Open a config, vocabulary, or log file in the user's default editor."""
    try:
        if sys.platform == "win32":
            startfile = getattr(os, "startfile", None)
            if startfile is not None:
                startfile(str(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        logger.warning("Could not open %s: %s", path, exc)


def is_start_with_windows_enabled(app_reg_name: str) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, app_reg_name)
            return bool(val)
    except OSError:
        return False


def set_start_with_windows(
    app_reg_name: str,
    module_name: str,
    enabled: bool,
    executable_cmd: str | None = None,
) -> bool:
    """Add or remove an app entry in `HKCU\\Software\\Microsoft\\CurrentVersion\\Run`."""
    if not IS_WINDOWS:
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                if executable_cmd:
                    cmd = executable_cmd
                elif getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}"'
                else:
                    cmd = f'"{sys.executable}" -m {module_name}'
                winreg.SetValueEx(key, app_reg_name, 0, winreg.REG_SZ, cmd)
            else:
                with contextlib.suppress(OSError):
                    winreg.DeleteValue(key, app_reg_name)
        return True
    except OSError as exc:
        logger.warning("Failed to update Windows startup registry key (%s): %s", app_reg_name, exc)
        return False


def delete_provider_key_status(provider: str) -> tuple[bool, str, str]:
    """
    Delete `provider`'s key from the shared PromptCore keyring and return
    `(deleted, color_hex, user_message)` accurately reflecting failures or env-var fallbacks.
    """
    deleted = delete_key(provider)
    remaining = get_secret(provider)
    if deleted and remaining:
        return (
            True,
            "#f59e0b",
            f"Removed '{provider}' from keyring, but an environment variable is still active.",
        )
    if deleted:
        return (
            True,
            "#3b82f6",
            f"Removed API key for '{provider}' from PromptCore keyring.",
        )
    if remaining:
        return (
            False,
            "#f59e0b",
            f"No keyring entry deleted for '{provider}' (key may come from an environment variable).",
        )
    return (
        False,
        "#ef4444",
        f"Could not delete API key for '{provider}' (not stored in keyring or keyring unavailable).",
    )


def launch_wizard_with_runner(
    show_fn: Callable[..., bool],
    *,
    parent_root: Any = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    wait: bool = True,
    log_prefix: str = "Setup dialog",
) -> bool:
    """
    Run `show_fn(parent_root=..., on_close=..., reload_threads=...)` either on the shared Tk
    UI thread via `ui_runner` or directly on the current thread, optionally waiting for close.
    """
    reload_threads: list[threading.Thread] = []

    if parent_root is None and ui_runner is not None:
        done = threading.Event()
        opened: list[bool] = [False]

        def _launch_on_ui(root: Any) -> None:
            try:
                opened[0] = show_fn(
                    parent_root=root,
                    on_close=done.set,
                    reload_threads=reload_threads,
                )
                if not opened[0]:
                    done.set()
            except Exception as exc:
                logger.warning("%s failed on UI thread: %s", log_prefix, exc)
                done.set()

        if not ui_runner(_launch_on_ui):
            return False
        if wait:
            while not done.wait(timeout=0.25):
                pass
            for t in reload_threads:
                t.join(timeout=5.0)
        return opened[0] or not wait

    opened_direct = show_fn(
        parent_root=parent_root,
        reload_threads=reload_threads,
    )
    if wait:
        for t in reload_threads:
            t.join(timeout=5.0)
    return opened_direct


def bind_wizard_close_lifecycle(
    win: Any,
    on_mark_closed: Callable[[], None],
) -> tuple[Callable[[], None], Callable[[], None]]:
    """
    Attach idempotent close/destroy handlers so `on_mark_closed` fires at most once.
    Returns `(close_win, mark_closed)`.
    """
    closed = False

    def _mark_closed() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        on_mark_closed()

    def _close_win() -> None:
        if closed:
            return
        with contextlib.suppress(Exception):
            if win.winfo_exists():
                win.destroy()
        _mark_closed()

    def _on_destroy(event: Any) -> None:
        if getattr(event, "widget", None) is win:
            _mark_closed()

    win.protocol("WM_DELETE_WINDOW", _close_win)
    win.bind("<Destroy>", _on_destroy)
    return _close_win, _mark_closed


def build_provider_key_entries(
    tk_mod: Any,
    ttk_mod: Any,
    parent: Any,
    signup_urls: dict[str, tuple[str, str]],
    *,
    label_width: int = 38,
    row_pady: int = 3,
    entry_pady: int = 6,
    on_status: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Build labeled masked API key entries with 'Get Free Key ↗' and 'Clear' buttons."""
    import webbrowser
    from functools import partial

    entries: dict[str, Any] = {}
    for prov_id, (label_text, url) in signup_urls.items():
        row = tk_mod.Frame(parent)
        row.pack(fill="x", pady=row_pady)
        tk_mod.Label(row, text=label_text, width=label_width, anchor="w").pack(side="left")

        var = tk_mod.StringVar(value=get_secret(prov_id) or "")

        def _clear_key(p: str = prov_id, v: Any = var) -> None:
            _ok, color, msg = delete_provider_key_status(p)
            v.set(get_secret(p) or "")
            if on_status is not None:
                on_status(msg, color)

        ttk_mod.Button(row, text="Clear", width=7, command=_clear_key).pack(side="right", padx=(4, 0))
        ttk_mod.Button(
            row,
            text="Get Free Key ↗",
            width=14,
            command=partial(webbrowser.open, url),
        ).pack(side="right")

        ttk_mod.Entry(parent, textvariable=var, show="*").pack(fill="x", pady=(0, entry_pady))
        entries[prov_id] = var
    return entries


def save_wizard_api_keys(entries: dict[str, Any]) -> bool:
    """Persist any non-empty entered API keys to the shared PromptCore keyring."""
    saved_any = False
    for prov_id, var in entries.items():
        val = str(var.get()).strip()
        if val and set_key(prov_id, val):
            saved_any = True
    return saved_any


def run_post_wizard_reload(
    on_saved: Callable[[], None] | None,
    reload_threads: list[threading.Thread] | None = None,
) -> None:
    """Spawn a background reload thread after saving settings, tracking it in `reload_threads`."""
    if on_saved is None:
        return

    def _run_reload() -> None:
        try:
            on_saved()
        except Exception as exc:
            logger.warning("Post-wizard reload callback failed: %s", exc)

    t = threading.Thread(target=_run_reload, daemon=True, name="wizard-post-reload")
    if reload_threads is not None:
        reload_threads.append(t)
    t.start()
