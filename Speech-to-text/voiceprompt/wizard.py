"""
Task 6.3 — First-run setup wizard and "Start with Windows" registry helper for VoicePrompt AI.
Pre-populates existing profile/PTT settings from `config.yaml`, verifies keys and tests
microphone asynchronously without blocking the Tkinter UI thread or saving keys prior to Save.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import numpy as np
from promptcore.desktop.dialogs import (
    IS_WINDOWS,
    RUN_REG_PATH,
    verify_api_keys_in_background,
)
from promptcore.desktop.dialogs import is_start_with_windows_enabled as _shared_is_startup_enabled
from promptcore.desktop.dialogs import set_start_with_windows as _shared_set_startup
from promptcore.secrets import get as get_secret
from promptcore.secrets import list_configured_providers, set_key

from voiceprompt.config import get_user_config_dir, load_app_settings, save_config_field

logger = logging.getLogger(__name__)

APP_REG_NAME: Final[str] = "VoicePromptAI"

PROVIDER_SIGNUP_URLS: Final[dict[str, tuple[str, str]]] = {
    "groq": ("Groq (Whisper Turbo STT + Llama 3.3 — Free)", "https://console.groq.com/keys"),
    "gemini": ("Google AI Studio (Backup STT + Mode 3 JSON — Free)", "https://aistudio.google.com/apikey"),
    "cerebras": ("Cerebras (Fast LLM Fallback — Free)", "https://cloud.cerebras.ai/"),
    "openrouter": ("OpenRouter (:free LLM models — Free)", "https://openrouter.ai/keys"),
}


def is_start_with_windows_enabled() -> bool:
    return _shared_is_startup_enabled(APP_REG_NAME)


def set_start_with_windows(enabled: bool, executable_cmd: str | None = None) -> bool:
    """Add or remove VoicePrompt AI in `HKCU\\Software\\Microsoft\\CurrentVersion\\Run`."""
    return _shared_set_startup(APP_REG_NAME, "voiceprompt.main", enabled, executable_cmd=executable_cmd)


def run_first_run_wizard_if_needed(
    force: bool = False,
    parent_root: Any = None,
    config_path: Path | None = None,
    on_saved: Callable[[], None] | None = None,
    before_config_write: Callable[[], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    wait: bool = True,
) -> bool:
    """
    If no API keys are configured in `PromptCore` (or `force=True`), display the
    first-run onboarding wizard (Task 6.3). When `ui_runner` is supplied (e.g.
    `StatusOverlay.run_on_ui_thread`), runs as a `Toplevel` on the single shared Tk thread.
    """
    configured = list_configured_providers()
    if configured and not force:
        return True

    reload_threads: list[threading.Thread] = []

    if parent_root is None and ui_runner is not None:
        done = threading.Event()
        opened: list[bool] = [False]

        def _launch_on_ui(root: Any) -> None:
            try:
                opened[0] = _show_wizard_window(
                    parent_root=root,
                    config_path=config_path,
                    on_saved=on_saved,
                    before_config_write=before_config_write,
                    on_close=done.set,
                    reload_threads=reload_threads,
                )
                if not opened[0]:
                    done.set()
            except Exception as exc:
                logger.warning("VoicePrompt first-run wizard failed on UI thread: %s", exc)
                done.set()

        if not ui_runner(_launch_on_ui):
            return False
        if wait:
            done.wait()
            for t in reload_threads:
                t.join(timeout=5.0)
        return opened[0] or not wait

    opened_direct = _show_wizard_window(
        parent_root=parent_root,
        config_path=config_path,
        on_saved=on_saved,
        before_config_write=before_config_write,
        reload_threads=reload_threads,
    )
    if wait:
        for t in reload_threads:
            t.join(timeout=5.0)
    return opened_direct


def _show_wizard_window(
    *,
    parent_root: Any = None,
    config_path: Path | None = None,
    on_saved: Callable[[], None] | None = None,
    before_config_write: Callable[[], None] | None = None,
    on_close: Callable[[], None] | None = None,
    reload_threads: list[threading.Thread] | None = None,
) -> bool:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception:
        return False

    cfg_file = config_path or (get_user_config_dir() / "config.yaml")
    current_settings = load_app_settings(cfg_file)
    owns_root = parent_root is None
    win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
    win.title("Welcome to VoicePrompt AI (Cloud Free-Tier Edition)")
    win.geometry("610x580")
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
        text="VoicePrompt AI — First-Run Setup",
        font=("Segoe UI", 13, "bold"),
        anchor="w",
    )
    header.pack(fill="x", padx=18, pady=(14, 4))

    privacy_note = (
        "• Cost: $0. Uses Groq Whisper Turbo (cloud STT) + free-tier LLMs + local Silero VAD & deterministic rules.\n"
        "• Privacy Disclosure: In Cloud STT mode, trimmed speech audio is sent to Groq/Gemini. Switch to 'stt_local_light'\n"
        "  or disable 'Allow Cloud Audio' in the tray menu to keep audio 100% on your PC.\n"
        "• Shared Keys: Keys live in Windows Credential Manager ('PromptCore') and are shared with TextPrompt AI."
    )
    tk.Label(win, text=privacy_note, justify="left", fg="#3f3f46", wraplength=565).pack(
        fill="x", padx=18, pady=(0, 8)
    )

    entries: dict[str, tk.StringVar] = {}
    form = tk.Frame(win)
    form.pack(fill="x", padx=18)

    for prov_id, (label_text, url) in PROVIDER_SIGNUP_URLS.items():
        row = tk.Frame(form)
        row.pack(fill="x", pady=2)
        lbl = tk.Label(row, text=label_text, width=40, anchor="w")
        lbl.pack(side="left")
        from functools import partial

        link_btn = ttk.Button(row, text="Get Free Key ↗", width=15, command=partial(webbrowser.open, url))
        link_btn.pack(side="right")

        var = tk.StringVar(value=get_secret(prov_id) or "")
        ent = ttk.Entry(form, textvariable=var, show="*")
        ent.pack(fill="x", pady=(0, 5))
        entries[prov_id] = var

    opts_frame = tk.Frame(win)
    opts_frame.pack(fill="x", padx=18, pady=(6, 4))

    tk.Label(opts_frame, text="Speech-to-Text Profile:", width=22, anchor="w").grid(row=0, column=0, pady=4, sticky="w")
    profile_var = tk.StringVar(value=current_settings.stt.profile)
    ttk.Combobox(
        opts_frame,
        textvariable=profile_var,
        values=["stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"],
        state="readonly",
        width=24,
    ).grid(row=0, column=1, pady=4, sticky="w")

    tk.Label(opts_frame, text="Push-to-Talk Key (Hold):", width=22, anchor="w").grid(row=1, column=0, pady=4, sticky="w")
    ptt_choices = ["ctrl+win", "right_ctrl", "mouse_x1"]
    cur_ptt = current_settings.hotkeys.push_to_talk
    if cur_ptt not in ptt_choices:
        ptt_choices.append(cur_ptt)
    ptt_var = tk.StringVar(value=cur_ptt)
    ttk.Combobox(
        opts_frame,
        textvariable=ptt_var,
        values=ptt_choices,
        state="readonly",
        width=24,
    ).grid(row=1, column=1, pady=4, sticky="w")

    mic_status_var = tk.StringVar(value="Mic not tested yet")
    mic_btn: Any = None

    def _test_mic() -> None:
        mic_status_var.set("Testing mic (0.5s)…")
        if mic_btn is not None:
            mic_btn.configure(state="disabled")

        def _worker() -> None:
            try:
                import sounddevice as sd

                dev = (
                    None
                    if current_settings.recording.device in ("default", "", None)
                    else current_settings.recording.device
                )
                rec = sd.rec(
                    int(0.5 * 16000),
                    samplerate=16000,
                    channels=1,
                    dtype="float32",
                    device=dev,
                )
                sd.wait()
                rms = float(np.sqrt(np.mean(np.square(rec)) + 1e-12))
                msg = f"✓ Mic OK (RMS={rms:.4f})"
            except Exception as exc:
                msg = f"✗ Mic Error: {exc}"

            def _finish() -> None:
                if not win.winfo_exists():
                    return
                mic_status_var.set(msg)
                if mic_btn is not None:
                    mic_btn.configure(state="normal")

            with contextlib.suppress(Exception):
                win.after(0, _finish)

        threading.Thread(target=_worker, daemon=True, name="wizard-mic-test").start()

    mic_btn = ttk.Button(opts_frame, text="Test Microphone (0.5s)", command=_test_mic)
    mic_btn.grid(row=0, column=2, padx=(12, 0))
    tk.Label(opts_frame, textvariable=mic_status_var, fg="#10b981").grid(row=1, column=2, padx=(12, 0), sticky="w")

    startup_var = tk.BooleanVar(value=is_start_with_windows_enabled())
    ttk.Checkbutton(
        win,
        text="Start VoicePrompt AI automatically when I sign in to Windows",
        variable=startup_var,
    ).pack(anchor="w", padx=18, pady=(6, 6))

    btn_bar = tk.Frame(win)
    btn_bar.pack(fill="x", padx=18, pady=10)

    def _save_and_continue() -> None:
        saved_any = False
        for prov_id, var in entries.items():
            val = var.get().strip()
            if val and set_key(prov_id, val):
                saved_any = True
        selected_profile = profile_var.get()
        if before_config_write is not None:
            before_config_write()
        save_config_field(cfg_file, "stt", "profile", selected_profile)
        save_config_field(
            cfg_file,
            "stt",
            "allow_cloud_audio",
            selected_profile in ("stt_cloud", "stt_cloud_only"),
        )
        save_config_field(cfg_file, "hotkeys", "push_to_talk", ptt_var.get())
        set_start_with_windows(startup_var.get())
        if on_saved is not None:
            def _run_reload() -> None:
                try:
                    on_saved()
                except Exception as exc:
                    logger.warning("Post-wizard reload callback failed: %s", exc)

            t = threading.Thread(target=_run_reload, daemon=True, name="wizard-post-reload")
            if reload_threads is not None:
                reload_threads.append(t)
            t.start()
        if saved_any:
            messagebox.showinfo(
                "Setup Complete",
                "Settings & API keys saved to Windows Credential Manager (PromptCore).\n"
                f"Hold {ptt_var.get()} to speak and release to paste!",
                parent=win,
            )
        _close_win()

    ttk.Button(btn_bar, text="Save & Start VoicePrompt", command=_save_and_continue).pack(side="right", padx=(8, 0))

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
    ttk.Button(btn_bar, text="Skip / Local Mode", command=_close_win).pack(side="right")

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
