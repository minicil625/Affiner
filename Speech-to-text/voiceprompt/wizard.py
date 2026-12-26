"""
Task 6.3 — First-run setup wizard and "Start with Windows" registry helper for VoicePrompt AI.
1. Explains the privacy trade-off (Cloud STT + Cloud LLM vs. Local STT + offline rules).
2. Detects existing `PromptCore` keys in Windows Credential Manager (shared with TextPrompt AI)
   or opens provider sign-up links.
3. Validates keys live.
4. Lets the user choose an STT profile (`stt_cloud`, `stt_cloud_only`, `stt_local_light`, `stt_local_accurate`),
   test their microphone, and choose a Push-to-Talk key (`ctrl+win`, `right_ctrl`, `mouse_x1`).
5. Optional "Start with Windows".
"""

from __future__ import annotations

import logging
import sys
import webbrowser
from pathlib import Path
from typing import Any, Final

import numpy as np

from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.secrets import get as get_secret, list_configured_providers, set_key
from voiceprompt.config import get_user_config_dir, save_config_field

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"
RUN_REG_PATH: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REG_NAME: Final[str] = "VoicePromptAI"

PROVIDER_SIGNUP_URLS: Final[dict[str, tuple[str, str]]] = {
    "groq": ("Groq (Whisper Turbo STT + Llama 3.3 — Free)", "https://console.groq.com/keys"),
    "gemini": ("Google AI Studio (Backup STT + Mode 3 JSON — Free)", "https://aistudio.google.com/apikey"),
    "cerebras": ("Cerebras (Fast LLM Fallback — Free)", "https://cloud.cerebras.ai/"),
    "openrouter": ("OpenRouter (:free LLM models — Free)", "https://openrouter.ai/keys"),
}


def is_start_with_windows_enabled() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_REG_NAME)
            return bool(val)
    except OSError:
        return False


def set_start_with_windows(enabled: bool, executable_cmd: str | None = None) -> bool:
    """Add or remove VoicePrompt AI in `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`."""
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
                    cmd = f'"{sys.executable}" -m voiceprompt.main'
                winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, APP_REG_NAME)
                except OSError:
                    pass
        return True
    except OSError as exc:
        logger.warning("Failed to update Windows startup registry key: %s", exc)
        return False


def run_first_run_wizard_if_needed(
    force: bool = False,
    parent_root: Any = None,
    config_path: Path | None = None,
) -> bool:
    """
    If no API keys are configured in `PromptCore` (or `force=True`), display the
    first-run onboarding wizard (Task 6.3).
    """
    configured = list_configured_providers()
    if configured and not force:
        return True

    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception:
        return False

    cfg_file = config_path or (get_user_config_dir() / "config.yaml")
    owns_root = parent_root is None
    win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
    win.title("Welcome to VoicePrompt AI (Cloud Free-Tier Edition)")
    win.geometry("610x580")
    win.resizable(False, False)
    win.attributes("-topmost", True)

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
        link_btn = ttk.Button(row, text="Get Free Key ↗", width=15, command=lambda u=url: webbrowser.open(u))
        link_btn.pack(side="right")

        var = tk.StringVar(value=get_secret(prov_id) or "")
        ent = ttk.Entry(form, textvariable=var, show="*")
        ent.pack(fill="x", pady=(0, 5))
        entries[prov_id] = var

    opts_frame = tk.Frame(win)
    opts_frame.pack(fill="x", padx=18, pady=(6, 4))

    tk.Label(opts_frame, text="Speech-to-Text Profile:", width=22, anchor="w").grid(row=0, column=0, pady=4, sticky="w")
    profile_var = tk.StringVar(value="stt_cloud")
    ttk.Combobox(
        opts_frame,
        textvariable=profile_var,
        values=["stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"],
        state="readonly",
        width=24,
    ).grid(row=0, column=1, pady=4, sticky="w")

    tk.Label(opts_frame, text="Push-to-Talk Key (Hold):", width=22, anchor="w").grid(row=1, column=0, pady=4, sticky="w")
    ptt_var = tk.StringVar(value="ctrl+win")
    ttk.Combobox(
        opts_frame,
        textvariable=ptt_var,
        values=["ctrl+win", "right_ctrl", "mouse_x1"],
        state="readonly",
        width=24,
    ).grid(row=1, column=1, pady=4, sticky="w")

    mic_status_var = tk.StringVar(value="Mic not tested yet")

    def _test_mic() -> None:
        try:
            import sounddevice as sd

            rec = sd.rec(int(0.5 * 16000), samplerate=16000, channels=1, dtype="float32")
            sd.wait()
            rms = float(np.sqrt(np.mean(np.square(rec)) + 1e-12))
            mic_status_var.set(f"✓ Mic OK (RMS={rms:.4f})")
        except Exception as exc:
            mic_status_var.set(f"✗ Mic Error: {exc}")

    ttk.Button(opts_frame, text="Test Microphone (0.5s)", command=_test_mic).grid(row=0, column=2, padx=(12, 0))
    tk.Label(opts_frame, textvariable=mic_status_var, fg="#10b981").grid(row=1, column=2, padx=(12, 0), sticky="w")

    startup_var = tk.BooleanVar(value=is_start_with_windows_enabled())
    ttk.Checkbutton(
        win,
        text="Start VoicePrompt AI automatically when I sign in to Windows",
        variable=startup_var,
    ).pack(anchor="w", padx=18, pady=(6, 6))

    def _verify_keys() -> None:
        backend = OpenAICompatibleBackend()
        results: list[str] = []
        for prov_id, var in entries.items():
            val = var.get().strip()
            if not val:
                continue
            set_key(prov_id, val)
            ok = backend.warmup(prov_id)
            results.append(f"{prov_id}: {'✓ Verified' if ok else '✗ Failed / Invalid key'}")
        if not results:
            messagebox.showwarning("No Keys Entered", "Paste at least one free API key above to verify.", parent=win)
        else:
            messagebox.showinfo("Provider Key Check", "\n".join(results), parent=win)

    def _save_and_continue() -> None:
        saved_any = False
        for prov_id, var in entries.items():
            val = var.get().strip()
            if val and set_key(prov_id, val):
                saved_any = True
        selected_profile = profile_var.get()
        save_config_field(cfg_file, "stt", "profile", selected_profile)
        if selected_profile in ("stt_local_light", "stt_local_accurate"):
            save_config_field(cfg_file, "stt", "allow_cloud_audio", False)
        save_config_field(cfg_file, "hotkeys", "push_to_talk", ptt_var.get())
        set_start_with_windows(startup_var.get())
        if saved_any:
            messagebox.showinfo(
                "Setup Complete",
                "Settings & API keys saved to Windows Credential Manager (PromptCore).\n"
                f"Hold {ptt_var.get()} to speak and release to paste!",
                parent=win,
            )
        win.destroy()

    btn_bar = tk.Frame(win)
    btn_bar.pack(fill="x", padx=18, pady=10)
    ttk.Button(btn_bar, text="Save & Start VoicePrompt", command=_save_and_continue).pack(side="right", padx=(8, 0))
    ttk.Button(btn_bar, text="Verify Keys", command=_verify_keys).pack(side="right", padx=(8, 0))
    ttk.Button(btn_bar, text="Skip / Local Mode", command=win.destroy).pack(side="right")

    if owns_root:
        win.mainloop()
    return True
