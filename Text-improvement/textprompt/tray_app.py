"""
System tray application using `pystray` and `Pillow` (Task 5.2, Task 4.5).
Icon states:
  - grey: idle
  - amber: refining
  - green: flash on replace
  - red: error
  - blue outline: offline / rules-only
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from PIL import Image

from promptcore.desktop.dialogs import prompt_add_vocabulary_word as _shared_prompt_add_vocab
from promptcore.desktop.dialogs import prompt_manage_api_keys as _shared_prompt_manage_keys
from promptcore.desktop.tray import BaseTrayApp, draw_badge_icon, format_menu_shortcut_caption
from textprompt.wizard import (
    is_start_with_windows_enabled,
    run_first_run_wizard_if_needed,
    set_start_with_windows,
)

logger = logging.getLogger(__name__)

TrayState = Literal["idle", "refining", "done", "error", "offline"]

_STATE_COLORS: dict[TrayState, tuple[str, str]] = {
    "idle": ("#71717a", "#a1a1aa"),      # grey fill, light grey border
    "refining": ("#f59e0b", "#fbbf24"),  # amber fill
    "done": ("#10b981", "#34d399"),      # green flash
    "error": ("#ef4444", "#f87171"),     # red error
    "offline": ("#3f3f46", "#3b82f6"),   # dark fill with bright blue outline (rules-only/offline)
}


def create_tray_icon_image(state: TrayState = "idle", size: int = 64) -> Image.Image:
    """Render a crisp 64x64 rounded badge icon with a 'T' monogram and status color."""
    fill_hex, border_hex = _STATE_COLORS.get(state, _STATE_COLORS["idle"])
    return draw_badge_icon(
        fill_hex,
        border_hex,
        monogram="T",
        size=size,
        border_width=5 if state == "offline" else 3,
    )


def prompt_add_vocabulary_word(
    vocab_file: Path,
    on_added: Callable[[str], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    before_write: Callable[[], None] | None = None,
) -> None:
    """Show a non-blocking Tkinter dialog to append a new term/alias to `vocabulary.txt`."""
    _shared_prompt_add_vocab(
        vocab_file,
        title="Add Word to Vocabulary — TextPrompt AI",
        prompt_text="Enter canonical term (e.g. 'FastAPI') or alias mapping (e.g. 'postgres => PostgreSQL'):",
        on_added=on_added,
        before_write=before_write,
        ui_runner=ui_runner,
    )


def prompt_manage_api_keys(
    on_saved: Callable[[str], None] | None = None,
    ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
) -> None:
    """Show a dialog allowing the user to set/update a provider's API key in `PromptCore` keyring."""
    _shared_prompt_manage_keys(
        peer_app_name="VoicePrompt AI",
        on_saved=on_saved,
        ui_runner=ui_runner,
    )


class TrayApp(BaseTrayApp[TrayState]):
    """System tray icon and menu controller (Task 5.2)."""

    def __init__(
        self,
        *,
        get_active_mode: Callable[[], str],
        set_active_mode: Callable[[str], None],
        get_last_telemetry: Callable[[], dict[str, str]],
        get_daily_usage: Callable[[], dict[str, dict[str, Any]]],
        get_privacy_flags: Callable[[], tuple[bool, bool]],
        toggle_allow_cloud: Callable[[], None],
        toggle_exclude_training: Callable[[], None],
        is_paused: Callable[[], bool],
        toggle_pause: Callable[[], None],
        on_undo: Callable[[], None],
        on_reload: Callable[[], None],
        on_quit: Callable[[], None],
        config_path: Path,
        vocab_path: Path,
        log_path: Path,
        ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
        on_vocab_added: Callable[[str], None] | None = None,
        before_vocab_write: Callable[[], None] | None = None,
        get_idle_state: Callable[[], TrayState] | None = None,
        get_hotkeys: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.get_active_mode = get_active_mode
        self.set_active_mode = set_active_mode
        self.get_last_telemetry = get_last_telemetry
        self.get_daily_usage = get_daily_usage
        self.get_privacy_flags = get_privacy_flags
        self.toggle_allow_cloud = toggle_allow_cloud
        self.toggle_exclude_training = toggle_exclude_training
        self.is_paused = is_paused
        self.toggle_pause = toggle_pause
        self.on_undo = on_undo
        self.on_reload = on_reload
        self.on_quit = on_quit
        self.config_path = config_path
        self.vocab_path = vocab_path
        self.log_path = log_path
        self.on_vocab_added = on_vocab_added or (lambda _: self.on_reload())
        self.before_vocab_write = before_vocab_write
        self.get_hotkeys = get_hotkeys

        idle_fn = get_idle_state or (
            lambda: "idle" if self.get_privacy_flags()[0] else "offline"
        )
        super().__init__(
            icon_name="TextPromptAI",
            icon_title="TextPrompt AI (Cloud Free-Tier Edition)",
            get_idle_state=idle_fn,
            ui_runner=ui_runner,
        )

    def _menu_caption(self, base_label: str, hotkey_key: str, default_shortcut: str) -> str:
        hotkeys = self.get_hotkeys() if self.get_hotkeys is not None else {}
        return format_menu_shortcut_caption(base_label, hotkeys.get(hotkey_key, default_shortcut))

    def _create_icon_image(self, state: TrayState) -> Image.Image:
        return create_tray_icon_image(state)

    def _open_setup_wizard(self) -> None:
        def _launch(root: Any = None) -> None:
            run_first_run_wizard_if_needed(
                force=True,
                parent_root=root,
                on_saved=self.on_reload,
                wait=False,
            )

        self._run_on_ui_or_thread(_launch, thread_name="textprompt-wizard")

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
                lambda _: self._menu_caption("Mode 2: Clean + Improved", "mode_2", "ctrl+alt+2"),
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
            MenuItem("Last Provider & Latency", Menu(_telemetry_items)),
            MenuItem("Today's Shared Free Quota", Menu(_usage_items)),
            MenuItem(
                "Privacy",
                Menu(
                    MenuItem(
                        "Allow Cloud Text Processing",
                        lambda _i, _m: self.toggle_allow_cloud(),
                        checked=lambda _: self.get_privacy_flags()[0],
                    ),
                    MenuItem(
                        "Exclude Providers That Train on Free Data",
                        lambda _i, _m: self.toggle_exclude_training(),
                        checked=lambda _: self.get_privacy_flags()[1],
                    ),
                ),
            ),
            Menu.SEPARATOR,
            MenuItem(
                lambda _: self._menu_caption("Undo Last Replace", "undo_last", "ctrl+alt+z"),
                lambda _i, _m: self.on_undo(),
            ),
            MenuItem(
                "Add Word to Vocabulary…",
                lambda _i, _m: prompt_add_vocabulary_word(
                    self.vocab_path,
                    lambda word: self._run_in_background(
                        lambda: self.on_vocab_added(word),
                        thread_name="textprompt-vocab-reload",
                    ),
                    ui_runner=self.ui_runner,
                    before_write=self.before_vocab_write,
                ),
            ),
            MenuItem(
                "Manage API Keys…",
                lambda _i, _m: prompt_manage_api_keys(
                    lambda _: self._run_in_background(self.on_reload, thread_name="textprompt-key-reload"),
                    ui_runner=self.ui_runner,
                ),
            ),
            MenuItem("Run Setup Wizard…", lambda _i, _m: self._open_setup_wizard()),
            Menu.SEPARATOR,
            MenuItem(
                "Pause Shortcuts",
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
            MenuItem("Quit TextPrompt AI", lambda _i, _m: self.on_quit()),
        )
