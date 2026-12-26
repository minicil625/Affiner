"""
Task 6.3 — First-run setup wizard and "Start with Windows" registry helper.
Runs API key verification asynchronously without persisting keys prior to Save or leaking sockets.
"""

from __future__ import annotations

import contextlib
import logging
import webbrowser
from collections.abc import Callable
from typing import Any, Final

from promptcore.desktop.dialogs import (
    IS_WINDOWS,
    RUN_REG_PATH,
    verify_api_keys_in_background,
)
from promptcore.desktop.dialogs import is_start_with_windows_enabled as _shared_is_startup_enabled
from promptcore.desktop.dialogs import set_start_with_windows as _shared_set_startup
from promptcore.secrets import get as get_secret
from promptcore.secrets import list_configured_providers, set_key

logger = logging.getLogger(__name__)

APP_REG_NAME: Final[str] = "TextPromptAI"

PROVIDER_SIGNUP_URLS: Final[dict[str, tuple[str, str]]] = {
    "groq": ("Groq (Primary Fast/Quality — Free)", "https://console.groq.com/keys"),
    "cerebras": ("Cerebras (Fast Fallback — Free)", "https://cloud.cerebras.ai/"),
    "gemini": ("Google AI Studio (No-Billing Project — Free)", "https://aistudio.google.com/apikey"),
    "openrouter": ("OpenRouter (:free models — Free)", "https://openrouter.ai/keys"),
}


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
    configured = list_configured_providers()
    if configured and not force:
        return True

    if parent_root is None and ui_runner is not None:
        import threading

        done = threading.Event()
        opened: list[bool] = [False]

        def _launch_on_ui(root: Any) -> None:
            try:
                opened[0] = _show_wizard_window(
                    parent_root=root,
                    on_saved=on_saved,
                    on_close=done.set,
                )
                if not opened[0]:
                    done.set()
            except Exception as exc:
                logger.warning("First-run wizard failed on UI thread: %s", exc)
                done.set()

        if not ui_runner(_launch_on_ui):
            return False
        if wait:
            done.wait()
        return opened[0] or not wait

    return _show_wizard_window(parent_root=parent_root, on_saved=on_saved)


def _show_wizard_window(
    *,
    parent_root: Any = None,
    on_saved: Callable[[], None] | None = None,
    on_close: Callable[[], None] | None = None,
) -> bool:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception:
        return False

    owns_root = parent_root is None
    win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
    win.title("Welcome to TextPrompt AI (Cloud Free-Tier Edition)")
    win.geometry("590x490")
    win.resizable(False, False)
    win.attributes("-topmost", True)

    closed = False

    def _close_win() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        with contextlib.suppress(Exception):
            if win.winfo_exists():
                win.destroy()
        if on_close is not None:
            on_close()

    win.protocol("WM_DELETE_WINDOW", _close_win)

    header = tk.Label(
        win,
        text="TextPrompt AI — First-Run Setup",
        font=("Segoe UI", 13, "bold"),
        anchor="w",
    )
    header.pack(fill="x", padx=18, pady=(14, 4))

    privacy_note = (
        "• Cost: $0. Uses free-tier cloud APIs (Groq, Cerebras, Gemini, OpenRouter) + local SymSpell & regex rules.\n"
        "• Speed & Privacy: Simple typo/shorthand fixes run 100% locally in < 10 ms without leaving your PC.\n"
        "• Shared Keys: Keys are stored in Windows Credential Manager ('PromptCore') and shared with VoicePrompt AI."
    )
    tk.Label(win, text=privacy_note, justify="left", fg="#3f3f46", wraplength=540).pack(
        fill="x", padx=18, pady=(0, 10)
    )

    entries: dict[str, tk.StringVar] = {}
    form = tk.Frame(win)
    form.pack(fill="both", expand=True, padx=18)

    for prov_id, (label_text, url) in PROVIDER_SIGNUP_URLS.items():
        row = tk.Frame(form)
        row.pack(fill="x", pady=4)
        lbl = tk.Label(row, text=label_text, width=36, anchor="w")
        lbl.pack(side="left")
        from functools import partial

        link_btn = ttk.Button(row, text="Get Free Key ↗", width=15, command=partial(webbrowser.open, url))
        link_btn.pack(side="right")

        var = tk.StringVar(value=get_secret(prov_id) or "")
        ent = ttk.Entry(form, textvariable=var, show="*")
        ent.pack(fill="x", pady=(0, 6))
        entries[prov_id] = var

    startup_var = tk.BooleanVar(value=is_start_with_windows_enabled())
    ttk.Checkbutton(
        win,
        text="Start TextPrompt AI automatically when I sign in to Windows",
        variable=startup_var,
    ).pack(anchor="w", padx=18, pady=(6, 8))

    btn_bar = tk.Frame(win)
    btn_bar.pack(fill="x", padx=18, pady=12)

    def _save_and_continue() -> None:
        saved_any = False
        for prov_id, var in entries.items():
            val = var.get().strip()
            if val and set_key(prov_id, val):
                saved_any = True
        set_start_with_windows(startup_var.get())
        if on_saved is not None:
            try:
                on_saved()
            except Exception as exc:
                logger.warning("Post-wizard reload callback failed: %s", exc)
        if saved_any:
            messagebox.showinfo(
                "Setup Complete",
                "API keys saved to Windows Credential Manager (PromptCore).\n"
                "Select any text and press Ctrl+Alt+Space to refine!",
                parent=win,
            )
        _close_win()

    save_btn = ttk.Button(btn_bar, text="Save & Start TextPrompt", command=_save_and_continue)
    save_btn.pack(side="right", padx=(8, 0))

    verify_btn: Any = None

    def _verify_keys() -> None:
        keys_snapshot = {prov_id: var.get().strip() for prov_id, var in entries.items()}
        if not any(keys_snapshot.values()):
            messagebox.showwarning("No Keys Entered", "Paste at least one free API key above to verify.", parent=win)
            return
        if verify_btn is not None:
            verify_btn.configure(state="disabled", text="Verifying…")

        def _on_done(results: list[str]) -> None:
            def _update_ui() -> None:
                if not win.winfo_exists():
                    return
                if verify_btn is not None:
                    verify_btn.configure(state="normal", text="Verify Keys")
                messagebox.showinfo("Provider Key Check", "\n".join(results), parent=win)

            with contextlib.suppress(Exception):
                win.after(0, _update_ui)

        verify_api_keys_in_background(keys_snapshot, _on_done)

    verify_btn = ttk.Button(btn_bar, text="Verify Keys", command=_verify_keys)
    verify_btn.pack(side="right", padx=(8, 0))
    ttk.Button(btn_bar, text="Use Offline Rules Only", command=_close_win).pack(side="right")

    if owns_root:
        win.mainloop()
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