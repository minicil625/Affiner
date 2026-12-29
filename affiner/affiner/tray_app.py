"""
Unified system tray application for Affiner (selected text + voice dictation).
Icon states ('A' monogram badge, or 'X' on error):
  - grey: idle
  - red: recording voice
  - amber: refining / transcribing
  - green: done flash
  - red X: error
  - blue outline: offline / local-only
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from affiner.wizard import (
    is_start_with_windows_enabled,
    run_setup_dialog_if_needed,
    set_start_with_windows,
)
from promptcore.desktop.tray import BaseTrayApp, draw_badge_icon, format_menu_shortcut_caption

logger = logging.getLogger(__name__)

TrayState = Literal["idle", "recording", "processing", "done", "error", "offline"]

_STATE_COLORS: dict[TrayState, tuple[str, str]] = {
    "idle": ("#71717a", "#a1a1aa"),        # grey fill
    "recording": ("#dc2626", "#f87171"),   # bright red fill (recording mic)
    "processing": ("#f59e0b", "#fbbf24"),  # amber fill (refining / transcribing)
    "done": ("#10b981", "#34d399"),        # green flash on paste
    "error": ("#ef4444", "#fca5a5"),       # red error with white 'X'
    "offline": ("#3f3f46", "#3b82f6"),     # dark fill with blue outline (local/rules only)
}


def create_tray_icon_image(state: TrayState = "idle", size: int = 64) -> Image.Image:
    """Render a crisp 64x64 rounded badge icon with an 'A' monogram (or 'X' on error)."""
    fill_hex, border_hex = _STATE_COLORS.get(state, _STATE_COLORS["idle"])
    return draw_badge_icon(
        fill_hex,
        border_hex,
        monogram="A",
        size=size,
        border_width=5 if state == "offline" else 3,
        x_mark=(state == "error"),
    )


class TrayApp(BaseTrayApp[TrayState]):
    """Unified system tray icon and menu controller for Affiner."""

    def __init__(
        self,
        *,
        get_active_mode: Callable[[], str],
        set_active_mode: Callable[[str], None],
        is_voice_enabled: Callable[[], bool],
        toggle_voice_enabled: Callable[[], None],
        get_stt_profile: Callable[[], str],
        set_stt_profile: Callable[[str], None],
        get_last_telemetry: Callable[[], dict[str, str]],
        get_daily_usage: Callable[[], dict[str, dict[str, Any]]],
        get_privacy_flags: Callable[[], tuple[bool, bool]],
        toggle_allow_cloud_text: Callable[[], None],
        toggle_allow_cloud_audio: Callable[[], None],
        is_paused: Callable[[], bool],
        toggle_pause: Callable[[], None],
        on_undo: Callable[[], None],
        on_rerun_last: Callable[[], None],
        on_reload: Callable[[], None],
        on_quit: Callable[[], None],
        config_path: Path,
        vocab_path: Path,
        log_path: Path,
        ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
        get_idle_state: Callable[[], TrayState] | None = None,
        pause_recorder: Callable[[], None] | None = None,
        resume_recorder: Callable[[], None] | None = None,
        get_hotkeys: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.get_active_mode = get_active_mode
        self.set_active_mode = set_active_mode
        self.is_voice_enabled = is_voice_enabled
        self.toggle_voice_enabled = toggle_voice_enabled
        self.get_stt_profile = get_stt_profile
        self.set_stt_profile = set_stt_profile
        self.get_last_telemetry = get_last_telemetry
        self.get_daily_usage = get_daily_usage
        self.get_privacy_flags = get_privacy_flags
        self.toggle_allow_cloud_text = toggle_allow_cloud_text
        self.toggle_allow_cloud_audio = toggle_allow_cloud_audio
        self.is_paused = is_paused
        self.toggle_pause = toggle_pause
        self.on_undo = on_undo
        self.on_rerun_last = on_rerun_last
        self.on_reload = on_reload
        self.on_quit = on_quit
        self.config_path = config_path
        self.vocab_path = vocab_path
        self.log_path = log_path
        self.pause_recorder = pause_recorder
        self.resume_recorder = resume_recorder
        self.get_hotkeys = get_hotkeys

        idle_fn = get_idle_state or (
            lambda: "offline" if not any(self.get_privacy_flags()) else "idle"
        )
        super().__init__(
            icon_name="Affiner",
            icon_title="Affiner",
            get_idle_state=idle_fn,
            ui_runner=ui_runner,
        )

    def _menu_caption(self, base_label: str, hotkey_key: str, default_shortcut: str) -> str:
        hotkeys = self.get_hotkeys() if self.get_hotkeys is not None else {}
        return format_menu_shortcut_caption(base_label, hotkeys.get(hotkey_key, default_shortcut))

    def _create_icon_image(self, state: TrayState) -> Image.Image:
        return create_tray_icon_image(state)

    def _open_setup_dialog(self) -> None:
        def _launch(root: Any = None) -> None:
            run_setup_dialog_if_needed(
                force=True,
                parent_root=root,
                config_path=self.config_path,
                on_saved=self.on_reload,
                wait=False,
                pause_recorder=self.pause_recorder,
                resume_recorder=self.resume_recorder,
            )

        self._run_on_ui_or_thread(_launch, thread_name="affiner-setup")

    def _build_menu(self) -> Any:
        from pystray import Menu, MenuItem

        def _usage_items() -> list[MenuItem]:
            summary = self.get_daily_usage()
            if not summary:
                return [MenuItem("No cloud calls today (0 tokens)", None, enabled=False)]
            return [
                MenuItem(
                    f"{prov}: {stats.get('requests', 0)} reqs ({stats.get('tokens', 0):,} tok)",
                    None,
                    enabled=False,
                )
                for prov, stats in sorted(summary.items())
            ]

        def _telemetry_items() -> list[MenuItem]:
            tel = self.get_last_telemetry()
            if not tel:
                return [MenuItem("No runs yet in this session", None, enabled=False)]
            return [MenuItem(f"{mode}: {info}", None, enabled=False) for mode, info in tel.items()]

        return Menu(
            MenuItem(
                lambda _: self._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+1"),
                lambda _i, _m: self.set_active_mode("clean_only"),
                checked=lambda _: self.get_active_mode() == "clean_only",
                radio=True,
            ),
            MenuItem(
                lambda _: self._menu_caption("Mode 2: Enhanced Prompt", "mode_2", "ctrl+alt+2"),
                lambda _i, _m: self.set_active_mode("clean_plus_improved"),
                checked=lambda _: self.get_active_mode() == "clean_plus_improved",
                radio=True,
            ),
            MenuItem(
                lambda _: self._menu_caption("Mode 3: Structured JSON", "mode_3", "ctrl+alt+3"),
                lambda _i, _m: self.set_active_mode("structured_json"),
                checked=lambda _: self.get_active_mode() == "structured_json",
                radio=True,
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Voice Dictation",
                Menu(
                    MenuItem(
                        "Enable Voice Dictation (PTT)",
                        lambda _i, _m: self.toggle_voice_enabled(),
                        checked=lambda _: self.is_voice_enabled(),
                    ),
                    Menu.SEPARATOR,
                    MenuItem(
                        "Cloud STT + Local Fallback (stt_cloud)",
                        lambda _i, _m: self.set_stt_profile("stt_cloud"),
                        checked=lambda _: self.get_stt_profile() == "stt_cloud",
                        radio=True,
                    ),
                    MenuItem(
                        "Cloud STT Only (stt_cloud_only)",
                        lambda _i, _m: self.set_stt_profile("stt_cloud_only"),
                        checked=lambda _: self.get_stt_profile() == "stt_cloud_only",
                        radio=True,
                    ),
                    MenuItem(
                        "Local Light STT — base.en (stt_local_light)",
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
            MenuItem(
                "Privacy",
                Menu(
                    MenuItem(
                        "Allow Cloud Text Processing (LLM)",
                        lambda _i, _m: self.toggle_allow_cloud_text(),
                        checked=lambda _: self.get_privacy_flags()[0],
                    ),
                    MenuItem(
                        "Allow Cloud Audio (STT)",
                        lambda _i, _m: self.toggle_allow_cloud_audio(),
                        checked=lambda _: self.get_privacy_flags()[1],
                    ),
                ),
            ),
            MenuItem("Last Provider & Latency", Menu(_telemetry_items)),
            MenuItem("Today's Usage", Menu(_usage_items)),
            Menu.SEPARATOR,
            MenuItem(
                lambda _: self._menu_caption("Undo Last Replace", "undo_last", "ctrl+alt+z"),
                lambda _i, _m: self.on_undo(),
            ),
            MenuItem(
                lambda _: self._menu_caption("Re-run Last Transcript", "rerun_last", "ctrl+alt+r"),
                lambda _i, _m: self.on_rerun_last(),
            ),
            MenuItem("API Keys & Setup…", lambda _i, _m: self._open_setup_dialog()),
            MenuItem("Open vocabulary.txt", lambda _i, _m: self._open_path(self.vocab_path)),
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
            MenuItem("Open config.yaml", lambda _i, _m: self._open_path(self.config_path)),
            MenuItem("Reload Configuration", lambda _i, _m: self.on_reload()),
            MenuItem("View Log", lambda _i, _m: self._open_path(self.log_path)),
            Menu.SEPARATOR,
            MenuItem("Quit Affiner", lambda _i, _m: self.on_quit()),
        )
