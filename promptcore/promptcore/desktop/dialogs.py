"""
Shared desktop utilities: OS file opener, Windows startup registry helpers,
non-blocking Tkinter vocabulary/API-key dialogs, and background API-key verification
(without persisting keys prematurely or leaking HTTP connections).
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

from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.secrets import KNOWN_PROVIDERS, delete_key, set_key
from promptcore.secrets import get as get_secret

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"
RUN_REG_PATH: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Run"


def open_file_in_os(path: Path) -> None:
    """Open a config or log file in the user's default editor."""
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


def verify_api_keys_in_background(
    keys_by_provider: dict[str, str],
    on_complete: Callable[[list[str]], None],
) -> None:
    """
    Verify entered API keys on a background thread using a temporary `ConnectionManager`
    that is always closed afterward, without persisting keys to the OS keyring until Save.
    """
    snapshot = {prov: val.strip() for prov, val in keys_by_provider.items() if val and val.strip()}

    def _worker() -> None:
        if not snapshot:
            on_complete([])
            return
        conn_mgr = ConnectionManager(key_getter=snapshot.get)
        backend = OpenAICompatibleBackend(conn_manager=conn_mgr, key_getter=snapshot.get)
        results: list[str] = []
        try:
            for prov_id in snapshot:
                ok = backend.warmup(prov_id)
                results.append(f"{prov_id}: {'✓ Verified' if ok else '✗ Failed / Invalid key'}")
        finally:
            conn_mgr.close_all()
        on_complete(results)

    threading.Thread(target=_worker, daemon=True, name="verify-api-keys").start()


def append_vocabulary_entry(
    vocab_file: Path,
    raw_entry: str,
    *,
    before_write: Callable[[], None] | None = None,
) -> str | None:
    """
    Sanitize and append a single-line term/alias entry to `vocab_file`.
    Collapses embedded newlines so pasted multi-line input cannot inject extra rules,
    creates missing parent directories, and returns the written entry or `None` if blank.
    """
    cleaned = " ".join(part.strip() for part in raw_entry.splitlines() if part.strip()).strip()
    if not cleaned:
        return None
    vocab_file.parent.mkdir(parents=True, exist_ok=True)
    if before_write:
        before_write()
    with vocab_file.open("a", encoding="utf-8") as f:
        f.write(f"\n{cleaned}\n")
    return cleaned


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


def prompt_add_vocabulary_word(
    vocab_file: Path,
    *,
    title: str,
    prompt_text: str,
    on_added: Callable[[str], None] | None = None,
    before_write: Callable[[], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
) -> None:
    """
    Show a non-blocking Tkinter `Toplevel` dialog to append a new term/alias to `vocabulary.txt`.
    Never uses blocking `simpledialog.askstring` so the shared `StatusOverlay` poll loop stays live.
    """
    def _show_on_root(parent_root: Any = None) -> None:
        try:
            import tkinter as tk
            from tkinter import ttk

            owns_root = parent_root is None
            win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
            win.title(title)
            win.geometry("460x165")
            win.resizable(False, False)
            win.attributes("-topmost", True)

            tk.Label(win, text=prompt_text, justify="left", wraplength=430, anchor="w").pack(
                fill="x", padx=14, pady=(12, 6)
            )
            entry_var = tk.StringVar()
            entry_widget = ttk.Entry(win, textvariable=entry_var)
            entry_widget.pack(fill="x", padx=14, pady=(0, 6))
            entry_widget.focus_set()

            status_var = tk.StringVar(value="")
            tk.Label(win, textvariable=status_var, fg="#ef4444", anchor="w").pack(
                fill="x", padx=14, pady=(0, 4)
            )

            def _submit(_event: Any = None) -> None:
                raw_val = entry_var.get()
                try:
                    cleaned = append_vocabulary_entry(
                        vocab_file,
                        raw_val,
                        before_write=before_write,
                    )
                except OSError as exc:
                    logger.warning("Failed to append vocabulary entry to %s: %s", vocab_file, exc)
                    status_var.set(f"Could not save vocabulary file: {exc}")
                    return
                win.destroy()
                if cleaned and on_added:
                    on_added(cleaned)

            entry_widget.bind("<Return>", _submit)
            win.bind("<Escape>", lambda _e: win.destroy())

            btn_frame = tk.Frame(win)
            btn_frame.pack(fill="x", padx=14, pady=(0, 12))
            ttk.Button(btn_frame, text="Add", command=_submit).pack(side="right", padx=(6, 0))
            ttk.Button(btn_frame, text="Cancel", command=win.destroy).pack(side="right")

            if owns_root:
                win.mainloop()
        except Exception as exc:
            logger.warning("Add vocabulary dialog failed: %s", exc)

    if ui_runner and ui_runner(_show_on_root):
        return
    threading.Thread(target=_show_on_root, daemon=True, name="vocab-dialog").start()


def prompt_manage_api_keys(
    *,
    peer_app_name: str,
    on_saved: Callable[[str], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
) -> None:
    """
    Show a non-blocking dialog allowing the user to set, update, or delete a provider's API key
    in the shared `PromptCore` keyring without blocking the shared `StatusOverlay` Tk loop.
    """
    def _show_on_root(parent_root: Any = None) -> None:
        try:
            import tkinter as tk
            from tkinter import ttk

            owns_root = parent_root is None
            win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
            win.title("Manage Free-Tier API Keys (PromptCore)")
            win.geometry("460x245")
            win.resizable(False, False)
            win.attributes("-topmost", True)

            tk.Label(win, text=f"Provider (shared with {peer_app_name}):").pack(anchor="w", padx=14, pady=6)
            provider_var = tk.StringVar(value="groq")
            combo = ttk.Combobox(win, textvariable=provider_var, values=list(KNOWN_PROVIDERS), state="readonly")
            combo.pack(fill="x", padx=14, pady=4)

            tk.Label(win, text="API Key (stored in Windows Credential Manager):").pack(anchor="w", padx=14, pady=6)
            key_var = tk.StringVar(value=get_secret("groq") or "")
            key_entry = ttk.Entry(win, textvariable=key_var, show="*")
            key_entry.pack(fill="x", padx=14, pady=4)

            status_var = tk.StringVar(value="")
            status_lbl = tk.Label(win, textvariable=status_var, fg="#10b981", anchor="w", wraplength=430, justify="left")
            status_lbl.pack(fill="x", padx=14, pady=(2, 0))

            def _on_provider_select(_: Any = None) -> None:
                p = provider_var.get()
                key_var.set(get_secret(p) or "")
                status_var.set("")

            combo.bind("<<ComboboxSelected>>", _on_provider_select)

            def _save() -> None:
                p = provider_var.get()
                val = key_var.get().strip()
                if not val:
                    status_lbl.configure(fg="#f59e0b")
                    status_var.set("Enter a key above, or click 'Delete Key' to remove it.")
                    return
                if set_key(p, val):
                    if on_saved:
                        on_saved(p)
                    status_lbl.configure(fg="#10b981")
                    status_var.set(f"Saved API key for '{p}' to PromptCore keyring.")
                    win.after(650, lambda: win.destroy() if win.winfo_exists() else None)
                else:
                    status_lbl.configure(fg="#ef4444")
                    status_var.set(f"Failed to save API key for '{p}'.")

            def _delete() -> None:
                p = provider_var.get()
                deleted, color_hex, message = delete_provider_key_status(p)
                key_var.set(get_secret(p) or "")
                if deleted and on_saved:
                    on_saved(p)
                status_lbl.configure(fg=color_hex)
                status_var.set(message)

            btn_frame = tk.Frame(win)
            btn_frame.pack(fill="x", padx=14, pady=10)
            ttk.Button(btn_frame, text="Delete Key", command=_delete).pack(side="left")
            ttk.Button(btn_frame, text="Save Key", command=_save).pack(side="right", padx=(6, 0))
            ttk.Button(btn_frame, text="Close", command=win.destroy).pack(side="right")
            if owns_root:
                win.mainloop()
        except Exception as exc:
            logger.warning("API key dialog failed: %s", exc)

    if ui_runner and ui_runner(_show_on_root):
        return
    threading.Thread(target=_show_on_root, daemon=True, name="apikey-dialog").start()


def launch_wizard_with_runner(
    show_fn: Callable[..., bool],
    *,
    parent_root: Any = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    wait: bool = True,
    log_prefix: str = "First-run wizard",
) -> bool:
    """
    Run `show_fn(parent_root=..., on_close=..., reload_threads=...)` either on the shared Tk
    UI thread via `ui_runner` or directly on the current thread, optionally waiting for close
    and any spawned post-save reload threads.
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
    Attach idempotent close/destroy handlers to a wizard window so `on_mark_closed`
    fires at most once whether closed via button, titlebar X, or parent teardown.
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
    label_width: int = 36,
    row_pady: int = 4,
    entry_pady: int = 6,
) -> dict[str, Any]:
    """Build labeled masked API key entries with 'Get Free Key ↗' buttons pre-filled from keyring."""
    import webbrowser
    from functools import partial

    entries: dict[str, Any] = {}
    for prov_id, (label_text, url) in signup_urls.items():
        row = tk_mod.Frame(parent)
        row.pack(fill="x", pady=row_pady)
        tk_mod.Label(row, text=label_text, width=label_width, anchor="w").pack(side="left")
        ttk_mod.Button(
            row,
            text="Get Free Key ↗",
            width=15,
            command=partial(webbrowser.open, url),
        ).pack(side="right")

        var = tk_mod.StringVar(value=get_secret(prov_id) or "")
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
    """Spawn a background reload thread after saving wizard settings, tracking it in `reload_threads`."""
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


def wire_verify_keys_button(
    *,
    win: Any,
    ttk_mod: Any,
    btn_bar: Any,
    entries: dict[str, Any],
    status_lbl: Any,
    status_var: Any,
) -> Any:
    """Create and pack a 'Verify Keys' button that validates entered keys asynchronously."""
    verify_btn: Any = None

    def _verify_keys() -> None:
        keys_snapshot = {prov_id: str(var.get()).strip() for prov_id, var in entries.items()}
        if not any(keys_snapshot.values()):
            status_lbl.configure(fg="#f59e0b")
            status_var.set("Paste at least one free API key above to verify.")
            return
        status_lbl.configure(fg="#3b82f6")
        status_var.set("Verifying entered API keys…")
        if verify_btn is not None:
            verify_btn.configure(state="disabled", text="Verifying…")

        def _on_done(results: list[str]) -> None:
            def _update_ui() -> None:
                if not win.winfo_exists():
                    return
                if verify_btn is not None:
                    verify_btn.configure(state="normal", text="Verify Keys")
                all_ok = bool(results) and all("✓" in line for line in results)
                status_lbl.configure(fg="#10b981" if all_ok else "#f59e0b")
                status_var.set(" | ".join(results) if results else "No keys verified.")

            with contextlib.suppress(Exception):
                win.after(0, _update_ui)

        verify_api_keys_in_background(keys_snapshot, _on_done)

    verify_btn = ttk_mod.Button(btn_bar, text="Verify Keys", command=_verify_keys)
    verify_btn.pack(side="right", padx=(8, 0))
    return verify_btn

