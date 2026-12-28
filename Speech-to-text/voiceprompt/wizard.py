"""
Task 6.3 — First-run setup wizard and "Start with Windows" registry helper for VoicePrompt AI.
Pre-populates existing profile/PTT settings from `config.yaml`, verifies keys and tests
microphone asynchronously without blocking the Tkinter UI thread or saving keys prior to Save.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, Final

import numpy as np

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
from voiceprompt.config import get_user_config_dir, load_app_settings, save_config_field

logger = logging.getLogger(__name__)

APP_REG_NAME: Final[str] = "VoicePromptAI"

PROVIDER_SIGNUP_URLS: Final[dict[str, tuple[str, str]]] = {
    "groq": ("Groq (Whisper Turbo STT + Llama 3.3 — Free)", "https://console.groq.com/keys"),
    "gemini": ("Google AI Studio (Backup STT + Mode 3 JSON — Free)", "https://aistudio.google.com/apikey"),
    "cerebras": ("Cerebras (Fast LLM Fallback — Free)", "https://cloud.cerebras.ai/"),
    "openrouter": ("OpenRouter (:free LLM models — Free)", "https://openrouter.ai/keys"),
}

_WIZARD_LOCK = threading.Lock()
_WIZARD_ACTIVE = False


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
    pause_recorder: Callable[[], None] | None = None,
    resume_recorder: Callable[[], None] | None = None,
) -> bool:
    """
    If no API keys are configured in `PromptCore` (or `force=True`), display the
    first-run onboarding wizard (Task 6.3). When `ui_runner` is supplied (e.g.
    `StatusOverlay.run_on_ui_thread`), runs as a `Toplevel` on the single shared Tk thread.
    """
    if list_configured_providers() and not force:
        return True
    return launch_wizard_with_runner(
        partial(
            _show_wizard_window,
            config_path=config_path,
            on_saved=on_saved,
            before_config_write=before_config_write,
            pause_recorder=pause_recorder,
            resume_recorder=resume_recorder,
        ),
        parent_root=parent_root,
        ui_runner=ui_runner,
        wait=wait,
        log_prefix="VoicePrompt first-run wizard",
    )


def _wire_mic_test_controls(
    *,
    win: Any,
    tk_mod: Any,
    ttk_mod: Any,
    opts_frame: Any,
    device: str | int | None,
    pause_recorder: Callable[[], None] | None,
    resume_recorder: Callable[[], None] | None,
) -> None:
    """Add the 'Test Microphone (0.5s)' button and async RMS level status indicator."""
    mic_status_var = tk_mod.StringVar(value="Mic not tested yet")
    mic_btn: Any = None
    mic_status_lbl: Any = None

    def _test_mic() -> None:
        mic_status_var.set("Testing mic (0.5s)…")
        if mic_status_lbl is not None:
            mic_status_lbl.configure(fg="#3b82f6")
        if mic_btn is not None:
            mic_btn.configure(state="disabled")

        def _worker() -> None:
            ok = False
            if pause_recorder is not None:
                with contextlib.suppress(Exception):
                    pause_recorder()
            try:
                import sounddevice as sd

                dev = None if device in ("default", "", None) else device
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
                ok = True
            except Exception as exc:
                msg = f"✗ Mic Error: {exc}"
            finally:
                if resume_recorder is not None:
                    with contextlib.suppress(Exception):
                        resume_recorder()

            def _finish() -> None:
                if not win.winfo_exists():
                    return
                mic_status_var.set(msg)
                if mic_status_lbl is not None:
                    mic_status_lbl.configure(fg="#10b981" if ok else "#ef4444")
                if mic_btn is not None:
                    mic_btn.configure(state="normal")

            with contextlib.suppress(Exception):
                win.after(0, _finish)

        threading.Thread(target=_worker, daemon=True, name="wizard-mic-test").start()

    mic_btn = ttk_mod.Button(opts_frame, text="Test Microphone (0.5s)", command=_test_mic)
    mic_btn.grid(row=0, column=2, padx=(12, 0))
    mic_status_lbl = tk_mod.Label(opts_frame, textvariable=mic_status_var, fg="#10b981")
    mic_status_lbl.grid(row=1, column=2, padx=(12, 0), sticky="w")


def _show_wizard_window(
    *,
    parent_root: Any = None,
    config_path: Path | None = None,
    on_saved: Callable[[], None] | None = None,
    before_config_write: Callable[[], None] | None = None,
    on_close: Callable[[], None] | None = None,
    reload_threads: list[threading.Thread] | None = None,
    pause_recorder: Callable[[], None] | None = None,
    resume_recorder: Callable[[], None] | None = None,
) -> bool:
    global _WIZARD_ACTIVE
    with _WIZARD_LOCK:
        if _WIZARD_ACTIVE:
            return False
        _WIZARD_ACTIVE = True

    try:
        import tkinter as tk
        from tkinter import ttk

        cfg_file = config_path or (get_user_config_dir() / "config.yaml")
        current_settings = load_app_settings(cfg_file)
        owns_root = parent_root is None
        win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
    except Exception:
        with _WIZARD_LOCK:
            _WIZARD_ACTIVE = False
        return False

    win.title("Welcome to VoicePrompt AI (Cloud Free-Tier Edition)")
    win.geometry("610x615")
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
        text="VoicePrompt AI — First-Run Setup",
        font=("Segoe UI", 13, "bold"),
        anchor="w",
    ).pack(fill="x", padx=18, pady=(14, 4))

    privacy_note = (
        "• Cost: $0. Uses Groq Whisper Turbo (cloud STT) + free-tier LLMs + local Silero VAD & deterministic rules.\n"
        "• Privacy Disclosure: In Cloud STT mode, trimmed speech audio is sent to Groq/Gemini. Switch to 'stt_local_light'\n"
        "  or disable 'Allow Cloud Audio' in the tray menu to keep audio 100% on your PC.\n"
        "• Shared Keys: Keys live in Windows Credential Manager ('PromptCore') and are shared with TextPrompt AI."
    )
    tk.Label(win, text=privacy_note, justify="left", fg="#3f3f46", wraplength=565).pack(
        fill="x", padx=18, pady=(0, 8)
    )

    form = tk.Frame(win)
    form.pack(fill="x", padx=18)
    entries = build_provider_key_entries(
        tk,
        ttk,
        form,
        PROVIDER_SIGNUP_URLS,
        label_width=40,
        row_pady=2,
        entry_pady=5,
    )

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

    _wire_mic_test_controls(
        win=win,
        tk_mod=tk,
        ttk_mod=ttk,
        opts_frame=opts_frame,
        device=current_settings.recording.device,
        pause_recorder=pause_recorder,
        resume_recorder=resume_recorder,
    )

    startup_var = tk.BooleanVar(value=is_start_with_windows_enabled())
    ttk.Checkbutton(
        win,
        text="Start VoicePrompt AI automatically when I sign in to Windows",
        variable=startup_var,
    ).pack(anchor="w", padx=18, pady=(6, 4))

    status_var = tk.StringVar(value="")
    status_lbl = tk.Label(win, textvariable=status_var, fg="#10b981", justify="left", wraplength=565, anchor="w")
    status_lbl.pack(fill="x", padx=18, pady=(2, 4))

    btn_bar = tk.Frame(win)
    btn_bar.pack(fill="x", padx=18, pady=10)

    def _save_and_continue() -> None:
        saved_any = save_wizard_api_keys(entries)
        selected_profile = profile_var.get()
        if before_config_write is not None:
            before_config_write()
        save_config_field(cfg_file, "stt", "profile", selected_profile)
        if selected_profile != current_settings.stt.profile:
            save_config_field(
                cfg_file,
                "stt",
                "allow_cloud_audio",
                selected_profile in ("stt_cloud", "stt_cloud_only"),
            )
        save_config_field(cfg_file, "hotkeys", "push_to_talk", ptt_var.get())
        set_start_with_windows(startup_var.get())
        run_post_wizard_reload(on_saved, reload_threads)
        if saved_any:
            status_lbl.configure(fg="#10b981")
            status_var.set(f"Saved settings & API keys. Hold {ptt_var.get()} to speak and release to paste!")
            win.after(700, close_win)
        else:
            close_win()

    ttk.Button(btn_bar, text="Save & Start VoicePrompt", command=_save_and_continue).pack(side="right", padx=(8, 0))
    wire_verify_keys_button(
        win=win,
        ttk_mod=ttk,
        btn_bar=btn_bar,
        entries=entries,
        status_lbl=status_lbl,
        status_var=status_var,
    )
    ttk.Button(btn_bar, text="Skip / Local Mode", command=close_win).pack(side="right")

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
