"""
System tray application using `pystray` and `Pillow` for VoicePrompt AI (Task 5.2, Task 4.5).
Icon states:
  - grey: idle
  - red: recording
  - amber: processing (STT / LLM)
  - green: flash on paste
  - red X: error
  - blue outline: offline / local-only
Includes menus for Mode switching, STT Profile switching, Provider status & shared free-tier usage,
Privacy toggles (`allow_cloud_audio`, `allow_cloud_text`, `exclude_training_providers`),
Re-run last transcript, Add word to vocabulary, Manage API keys, Setup wizard, Open/Reload config,
View log, Pause hotkeys, Start with Windows, and Quit.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw

from promptcore.secrets import KNOWN_PROVIDERS, get as get_secret, set_key
from voiceprompt.wizard import (
    is_start_with_windows_enabled,
    run_first_run_wizard_if_needed,
    set_start_with_windows,
)

logger = logging.getLogger(__name__)

TrayState = Literal["idle", "recording", "processing", "done", "error", "offline"]

_STATE_COLORS: dict[TrayState, tuple[str, str]] = {
    "idle": ("#71717a", "#a1a1aa"),        # grey fill
    "recording": ("#dc2626", "#f87171"),   # bright red fill (recording mic)
    "processing": ("#f59e0b", "#fbbf24"),  # amber fill (transcribing / refining)
    "done": ("#10b981", "#34d399"),        # green flash on paste
    "error": ("#ef4444", "#fca5a5"),       # red error
    "offline": ("#3f3f46", "#3b82f6"),     # dark fill with bright blue outline (local/rules only)
}


def create_tray_icon_image(state: TrayState = "idle", size: int = 64) -> Image.Image:
    """Render a crisp 64x64 rounded badge icon with a 'V' monogram and status color."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fill_hex, border_hex = _STATE_COLORS.get(state, _STATE_COLORS["idle"])

    pad = 4
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=14,
        fill=fill_hex,
        outline=border_hex,
        width=5 if state == "offline" else 3,
    )
    # Draw crisp white 'V' / mic emblem
    cx = size // 2
    top_y = int(size * 0.25)
    bot_y = int(size * 0.74)
    left_x = int(size * 0.28)
    right_x = int(size * 0.72)
    draw.line([(left_x, top_y), (cx, bot_y)], fill="#ffffff", width=6)
    draw.line([(right_x, top_y), (cx, bot_y)], fill="#ffffff", width=6)
    return img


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


def prompt_add_vocabulary_word(
    vocab_file: Path,
    on_added: Callable[[str], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
) -> None:
    """
    Show a Tkinter dialog to append a new term/alias to `vocabulary.txt` (Task 4.5).
    Dispatches onto the shared Tkinter UI thread via `ui_runner` when available.
    """
    def _show_on_root(parent_root: Any = None) -> None:
        try:
            import tkinter as tk
            from tkinter import simpledialog

            owns_root = parent_root is None
            dlg_parent = tk.Tk() if owns_root else parent_root
            if owns_root:
                dlg_parent.withdraw()
                dlg_parent.attributes("-topmost", True)
            entry = simpledialog.askstring(
                "Add Word to Vocabulary — VoicePrompt AI",
                "Enter canonical term (e.g. 'FastAPI') or spoken alias (e.g. 'cube control => kubectl'):",
                parent=dlg_parent,
            )
            if owns_root:
                dlg_parent.destroy()
            if entry and entry.strip():
                cleaned = entry.strip()
                with vocab_file.open("a", encoding="utf-8") as f:
                    f.write(f"\n{cleaned}\n")
                if on_added:
                    on_added(cleaned)
        except Exception as exc:
            logger.warning("Add vocabulary dialog failed: %s", exc)

    if ui_runner and ui_runner(_show_on_root):
        return
    threading.Thread(target=_show_on_root, daemon=True, name="vocab-dialog").start()


def prompt_manage_api_keys(
    on_saved: Callable[[str], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
) -> None:
    """Show a dialog allowing the user to set/update a provider's API key in `PromptCore` keyring."""
    def _show_on_root(parent_root: Any = None) -> None:
        try:
            import tkinter as tk
            from tkinter import messagebox, ttk

            owns_root = parent_root is None
            win = tk.Tk() if owns_root else tk.Toplevel(parent_root)
            win.title("Manage Free-Tier API Keys (PromptCore)")
            win.geometry("420x210")
            win.resizable(False, False)
            win.attributes("-topmost", True)

            pad = {"padx": 14, "pady": 6}
            tk.Label(win, text="Provider (shared with TextPrompt AI):").pack(anchor="w", **pad)
            provider_var = tk.StringVar(value="groq")
            combo = ttk.Combobox(win, textvariable=provider_var, values=list(KNOWN_PROVIDERS), state="readonly")
            combo.pack(fill="x", **pad)

            tk.Label(win, text="API Key (stored in Windows Credential Manager):").pack(anchor="w", **pad)
            key_var = tk.StringVar(value=get_secret("groq") or "")
            key_entry = ttk.Entry(win, textvariable=key_var, show="*")
            key_entry.pack(fill="x", **pad)

            def _on_provider_select(_: Any = None) -> None:
                p = provider_var.get()
                key_var.set(get_secret(p) or "")

            combo.bind("<<ComboboxSelected>>", _on_provider_select)

            def _save() -> None:
                p = provider_var.get()
                val = key_var.get().strip()
                if val and set_key(p, val):
                    if on_saved:
                        on_saved(p)
                    messagebox.showinfo("Saved", f"API key for '{p}' saved to PromptCore keyring.", parent=win)
                    win.destroy()

            btn_frame = tk.Frame(win)
            btn_frame.pack(fill="x", padx=14, pady=12)
            ttk.Button(btn_frame, text="Save Key", command=_save).pack(side="right", padx=(6, 0))
            ttk.Button(btn_frame, text="Cancel", command=win.destroy).pack(side="right")
            if owns_root:
                win.mainloop()
        except Exception as exc:
            logger.warning("API key dialog failed: %s", exc)

    if ui_runner and ui_runner(_show_on_root):
        return
    threading.Thread(target=_show_on_root, daemon=True, name="apikey-dialog").start()


class TrayApp:
    """System tray icon and menu controller for VoicePrompt AI (Task 5.2)."""

    def __init__(
        self,
        *,
        get_active_mode: Callable[[], str],
        set_active_mode: Callable[[str], None],
        get_stt_profile: Callable[[], str],
        set_stt_profile: Callable[[str], None],
        get_last_telemetry: Callable[[], dict[str, str]],
        get_daily_usage: Callable[[], dict[str, dict[str, Any]]],
        get_privacy_flags: Callable[[], tuple[bool, bool, bool]],
        toggle_allow_cloud_audio: Callable[[], None],
        toggle_allow_cloud_text: Callable[[], None],
        toggle_exclude_training: Callable[[], None],
        is_paused: Callable[[], bool],
        toggle_pause: Callable[[], None],
        on_rerun_last: Callable[[], None],
        on_reload: Callable[[], None],
        on_quit: Callable[[], None],
        config_path: Path,
        vocab_path: Path,
        log_path: Path,
        ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
        on_vocab_added: Callable[[str], None] | None = None,
    ) -> None:
        self.get_active_mode = get_active_mode
        self.set_active_mode = set_active_mode
        self.get_stt_profile = get_stt_profile
        self.set_stt_profile = set_stt_profile
        self.get_last_telemetry = get_last_telemetry
        self.get_daily_usage = get_daily_usage
        self.get_privacy_flags = get_privacy_flags
        self.toggle_allow_cloud_audio = toggle_allow_cloud_audio
        self.toggle_allow_cloud_text = toggle_allow_cloud_text
        self.toggle_exclude_training = toggle_exclude_training
        self.is_paused = is_paused
        self.toggle_pause = toggle_pause
        self.on_rerun_last = on_rerun_last
        self.on_reload = on_reload
        self.on_quit = on_quit
        self.config_path = config_path
        self.vocab_path = vocab_path
        self.log_path = log_path
        self.ui_runner = ui_runner
        self.on_vocab_added = on_vocab_added or (lambda _: self.on_reload())

        self._icon: Any = None
        self._state: TrayState = "idle"
        self._thread: threading.Thread | None = None

    def set_state(self, state: TrayState, flash_back_ms: int | None = None) -> None:
        self._state = state
        if self._icon is not None:
            try:
                self._icon.icon = create_tray_icon_image(state)
            except Exception:
                pass
        if flash_back_ms is not None:
            t = threading.Timer(flash_back_ms / 1000.0, lambda: self.set_state("idle"))
            t.daemon = True
            t.start()

    def _build_menu(self) -> Any:
        from pystray import Menu, MenuItem

        def _usage_items() -> list[MenuItem]:
            summary = self.get_daily_usage()
            if not summary:
                return [MenuItem("No cloud calls today (0 tokens)", None, enabled=False)]
            items: list[MenuItem] = []
            for prov, stats in sorted(summary.items()):
                reqs = stats.get("requests", 0)
                toks = stats.get("tokens", 0)
                items.append(MenuItem(f"{prov}: {reqs} reqs ({toks:,} tok)", None, enabled=False))
            return items

        def _telemetry_items() -> list[MenuItem]:
            tel = self.get_last_telemetry()
            if not tel:
                return [MenuItem("No utterances yet in this session", None, enabled=False)]
            return [MenuItem(f"{mode}: {info}", None, enabled=False) for mode, info in tel.items()]

        return Menu(
            MenuItem(
                "Mode 1: Clean Only (Ctrl+Alt+Shift+1)",
                lambda _i, _m: self.set_active_mode("clean_only"),
                checked=lambda _: self.get_active_mode() == "clean_only",
                radio=True,
            ),
            MenuItem(
                "Mode 2: Clean + Improved (Ctrl+Alt+Shift+2)",
                lambda _i, _m: self.set_active_mode("clean_plus_improved"),
                checked=lambda _: self.get_active_mode() == "clean_plus_improved",
                radio=True,
            ),
            MenuItem(
                "Mode 3: Structured JSON (Ctrl+Alt+Shift+3)",
                lambda _i, _m: self.set_active_mode("structured_json"),
                checked=lambda _: self.get_active_mode() == "structured_json",
                radio=True,
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Speech-to-Text Profile",
                Menu(
                    MenuItem(
                        "Cloud STT + Local Fallback (stt_cloud)",
                        lambda _i, _m: self.set_stt_profile("stt_cloud"),
                        checked=lambda _: self.get_stt_profile() == "stt_cloud",
                        radio=True,
                    ),
                    MenuItem(
                        "Cloud STT Only — Zero Local Models (stt_cloud_only)",
                        lambda _i, _m: self.set_stt_profile("stt_cloud_only"),
                        checked=lambda _: self.get_stt_profile() == "stt_cloud_only",
                        radio=True,
                    ),
                    MenuItem(
                        "Local Light STT — base.en int8 (stt_local_light)",
                        lambda _i, _m: self.set_stt_profile("stt_local_light"),
                        checked=lambda _: self.get_stt_profile() == "stt_local_light",
                        radio=True,
                    ),
                    MenuItem(
                        "Local Accurate STT — small.en (stt_local_accurate)",
                        lambda _i, _m: self.set_stt_profile("stt_local_accurate"),
                        checked=lambda _: self.get_stt_profile() == "stt_local_accurate",
                        radio=True,
                    ),
                ),
            ),
            MenuItem("Last Provider & Latency", Menu(_telemetry_items)),
            MenuItem("Today's Shared Free Quota", Menu(_usage_items)),
            MenuItem(
                "Privacy",
                Menu(
                    MenuItem(
                        "Allow Cloud Audio (STT)",
                        lambda _i, _m: self.toggle_allow_cloud_audio(),
                        checked=lambda _: self.get_privacy_flags()[0],
                    ),
                    MenuItem(
                        "Allow Cloud Text Processing (LLM)",
                        lambda _i, _m: self.toggle_allow_cloud_text(),
                        checked=lambda _: self.get_privacy_flags()[1],
                    ),
                    MenuItem(
                        "Exclude Providers That Train on Free Data",
                        lambda _i, _m: self.toggle_exclude_training(),
                        checked=lambda _: self.get_privacy_flags()[2],
                    ),
                ),
            ),
            Menu.SEPARATOR,
            MenuItem("Re-run Last Transcript (Ctrl+Alt+Shift+R)", lambda _i, _m: self.on_rerun_last()),
            MenuItem(
                "Add Word to Vocabulary…",
                lambda _i, _m: prompt_add_vocabulary_word(
                    self.vocab_path,
                    self.on_vocab_added,
                    ui_runner=self.ui_runner,
                ),
            ),
            MenuItem(
                "Manage API Keys…",
                lambda _i, _m: prompt_manage_api_keys(
                    lambda _: self.on_reload(),
                    ui_runner=self.ui_runner,
                ),
            ),
            MenuItem(
                "Run Setup Wizard…",
                lambda _i, _m: (
                    self.ui_runner(
                        lambda root: run_first_run_wizard_if_needed(
                            force=True, parent_root=root, config_path=self.config_path
                        )
                    )
                    if self.ui_runner
                    else threading.Thread(
                        target=lambda: run_first_run_wizard_if_needed(force=True, config_path=self.config_path),
                        daemon=True,
                    ).start()
                ),
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Pause Hotkeys",
                lambda _i, _m: self.toggle_pause(),
                checked=lambda _: self.is_paused(),
            ),
            MenuItem(
                "Start with Windows",
                lambda _i, _m: set_start_with_windows(not is_start_with_windows_enabled()),
                checked=lambda _: is_start_with_windows_enabled(),
            ),
            MenuItem("Open config.yaml", lambda _i, _m: open_file_in_os(self.config_path)),
            MenuItem("Reload Configuration", lambda _i, _m: self.on_reload()),
            MenuItem("View Log", lambda _i, _m: open_file_in_os(self.log_path)),
            Menu.SEPARATOR,
            MenuItem("Quit VoicePrompt AI", lambda _i, _m: self.on_quit()),
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        def _run_tray() -> None:
            try:
                import pystray

                self._icon = pystray.Icon(
                    "VoicePromptAI",
                    create_tray_icon_image(self._state),
                    "VoicePrompt AI (Cloud Free-Tier Edition)",
                    menu=self._build_menu(),
                )
                self._icon.run()
            except Exception as exc:
                logger.warning("System tray exited or unavailable: %s", exc)

        self._thread = threading.Thread(target=_run_tray, daemon=True, name="pystray-thread")
        self._thread.start()

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
