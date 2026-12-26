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
            os.startfile(str(path))  # type: ignore[attr-defined]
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
            win.geometry("460x155")
            win.resizable(False, False)
            win.attributes("-topmost", True)

            tk.Label(win, text=prompt_text, justify="left", wraplength=430, anchor="w").pack(
                fill="x", padx=14, pady=(12, 6)
            )
            entry_var = tk.StringVar()
            entry_widget = ttk.Entry(win, textvariable=entry_var)
            entry_widget.pack(fill="x", padx=14, pady=(0, 10))
            entry_widget.focus_set()

            def _submit(_event: Any = None) -> None:
                cleaned = entry_var.get().strip()
                win.destroy()
                if cleaned:
                    if before_write:
                        before_write()
                    with vocab_file.open("a", encoding="utf-8") as f:
                        f.write(f"\n{cleaned}\n")
                    if on_added:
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
            win.geometry("440x235")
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
            status_lbl = tk.Label(win, textvariable=status_var, fg="#10b981", anchor="w")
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
                delete_key(p)
                key_var.set("")
                if on_saved:
                    on_saved(p)
                status_lbl.configure(fg="#3b82f6")
                status_var.set(f"Removed API key for '{p}' from PromptCore keyring.")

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
