"""
Task 6.3 — First-run setup wizard and "Start with Windows" registry helper.
Runs API key verification asynchronously without persisting keys prior to Save or leaking sockets.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from functools import partial
from typing import Any, Final

from promptcore.desktop.dialogs import (
    IS_WINDOWS,
    RUN_REG_PATH,
    bind_wizard_close_lifecycle,
    build_provider_key_entries,
    launch_wizard_with_runner,
    run_post_wizard_reload,
    save_wizard_api_keys,
    wire_verify_keys_button,
)
from promptcore.desktop.dialogs import is_start_with_windows_enabled as _shared_is_startup_enabled
from promptcore.desktop.dialogs import set_start_with_windows as _shared_set_startup
from promptcore.secrets import list_configured_providers

logger = logging.getLogger(__name__)

APP_REG_NAME: Final[str] = "TextPromptAI"

PROVIDER_SIGNUP_URLS: Final[dict[str, tuple[str, str]]] = {
    "groq": ("Groq (Primary Fast/Quality — Free)", "https://console.groq.com/keys"),
    "cerebras": ("Cerebras (Fast Fallback — Free)", "https://cloud.cerebras.ai/"),
    "gemini": ("Google AI Studio (No-Billing Project — Free)", "https://aistudio.google.com/apikey"),
    "openrouter": ("OpenRouter (:free models — Free)", "https://openrouter.ai/keys"),
}

_WIZARD_LOCK = threading.Lock()
_WIZARD_ACTIVE = False


def is_start_with_windows_enabled() -> bool:
    return _shared_is_startup_enabled(APP_REG_NAME)


def set_start_with_windows(enabled: bool, executable_cmd: str | None = None) -> bool:
    """Add or remove TextPrompt AI in `HKCU\\Software\\Microsoft\\CurrentVersion\\Run`."""
    return _shared_set_startup(APP_REG_NAME, "textprompt.main", enabled, executable_cmd=executable_cmd)


def run_first_run_wizard_if_needed(
    force: bool = False,
    parent_root: Any = None,
    on_saved: Callable[[], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    wait: bool = True,
) -> bool:
    """
    If no API keys are configured in `PromptCore` (or `force=True`), display the
    first-run onboarding wizard. When `ui_runner` is supplied (e.g. `StatusOverlay.run_on_ui_thread`),
    the wizard runs as a `Toplevel` on the single shared Tkinter thread to preserve Tcl thread affinity.
    Returns True if at least one key is configured or user chose local-only.
    """
    if list_configured_providers() and not force:
        return True
    return launch_wizard_with_runner(
        partial(_show_wizard_window, on_saved=on_saved),
        parent_root=parent_root,
        ui_runner=ui_runner,
        wait=wait,
        log_prefix="First-run wizard",
    )


def _show_wizard_window(
    *,
    parent_root: Any = None,
    on_saved: Callable[[], None] | None = None,
    on_close: Callable[[], None] | None = None,
    reload_threads: list[threading.Thread] | None = None,
) -> bool:
    global _WIZARD_ACTIVE
    with _WIZARD_LOCK:
        if _WIZARD_ACTIVE:
            return False
        _WIZARD_ACTIVE = True

    try:
        import tkinter as tk
        from tkinter import ttk

        owns_root = parent_root is None
        win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
    except Exception:
        with _WIZARD_LOCK:
            _WIZARD_ACTIVE = False
        return False

    win.title("Welcome to TextPrompt AI (Cloud Free-Tier Edition)")
    win.geometry("590x525")
    win.resizable(False, False)
    win.attributes("-topmost", True)

    def _on_wizard_closed() -> None:
        global _WIZARD_ACTIVE
        with _WIZARD_LOCK:
            _WIZARD_ACTIVE = False
        if on_close is not None:
            on_close()

    close_win, mark_closed = bind_wizard_close_lifecycle(win, _on_wizard_closed)

    tk.Label(
        win,
        text="TextPrompt AI — First-Run Setup",
        font=("Segoe UI", 13, "bold"),
        anchor="w",
    ).pack(fill="x", padx=18, pady=(14, 4))

    privacy_note = (
        "• Cost: $0. Uses free-tier cloud APIs (Groq, Cerebras, Gemini, OpenRouter) + local SymSpell & regex rules.\n"
        "• Speed & Privacy: Simple typo/shorthand fixes run 100% locally in < 10 ms without leaving your PC.\n"
        "• Shared Keys: Keys are stored in Windows Credential Manager ('PromptCore') and shared with VoicePrompt AI."
    )
    tk.Label(win, text=privacy_note, justify="left", fg="#3f3f46", wraplength=540).pack(
        fill="x", padx=18, pady=(0, 10)
    )

    form = tk.Frame(win)
    form.pack(fill="both", expand=True, padx=18)
    entries = build_provider_key_entries(
        tk,
        ttk,
        form,
        PROVIDER_SIGNUP_URLS,
        label_width=36,
        row_pady=4,
        entry_pady=6,
    )

    startup_var = tk.BooleanVar(value=is_start_with_windows_enabled())
    ttk.Checkbutton(
        win,
        text="Start TextPrompt AI automatically when I sign in to Windows",
        variable=startup_var,
    ).pack(anchor="w", padx=18, pady=(6, 4))

    status_var = tk.StringVar(value="")
    status_lbl = tk.Label(win, textvariable=status_var, fg="#10b981", justify="left", wraplength=545, anchor="w")
    status_lbl.pack(fill="x", padx=18, pady=(2, 4))

    btn_bar = tk.Frame(win)
    btn_bar.pack(fill="x", padx=18, pady=10)

    def _save_and_continue() -> None:
        saved_any = save_wizard_api_keys(entries)
        set_start_with_windows(startup_var.get())
        run_post_wizard_reload(on_saved, reload_threads)
        if saved_any:
            status_lbl.configure(fg="#10b981")
            status_var.set("Saved API keys to PromptCore keyring. Select text and press Ctrl+Alt+Space!")
            win.after(700, close_win)
        else:
            close_win()

    ttk.Button(btn_bar, text="Save & Start TextPrompt", command=_save_and_continue).pack(side="right", padx=(8, 0))
    wire_verify_keys_button(
        win=win,
        ttk_mod=ttk,
        btn_bar=btn_bar,
        entries=entries,
        status_lbl=status_lbl,
        status_var=status_var,
    )
    ttk.Button(btn_bar, text="Use Offline Rules Only", command=close_win).pack(side="right")

    if owns_root:
        try:
            win.mainloop()
        finally:
            mark_closed()
    return True


__all__ = [
    "APP_REG_NAME",
    "IS_WINDOWS",
    "PROVIDER_SIGNUP_URLS",
    "RUN_REG_PATH",
    "is_start_with_windows_enabled",
    "run_first_run_wizard_if_needed",
    "set_start_with_windows",
]