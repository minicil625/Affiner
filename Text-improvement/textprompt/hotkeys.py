"""
Native Win32 `RegisterHotKey` message loop on a dedicated background thread,
with `pynput.keyboard.GlobalHotKeys` fallback (Task 1.1).
Consumes the shortcut at the OS level with 0% idle CPU.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from promptcore.desktop.win32_hotkeys import (
    HotkeyEntry,
    create_pynput_hotkey_listener,
    post_quit_to_thread,
    run_win32_hotkey_loop,
)
from promptcore.desktop.win32_keys import (
    IS_WINDOWS,
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOD_WIN,
    WM_HOTKEY,
    WM_QUIT,
    shortcut_to_pynput_format,
    shortcut_to_win32_modifiers_and_vk,
)
from promptcore.desktop.win32_keys import check_altgr_conflicts as _shared_check_altgr_conflicts
from textprompt.config import HotkeysConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HotkeyEvent:
    action: str          # "run_active" | "mode_1" | "mode_2" | "mode_3" | "cycle_mode" | "undo_last" | "undo_tray"
    mode: str | None     # "clean_only" | "clean_plus_improved" | "structured_json" | None
    timestamp: float


def check_altgr_conflicts(hotkeys_cfg: HotkeysConfig) -> list[str]:
    """
    Detect if any configured `Ctrl+Alt+<key>` shortcut collides with an `AltGr` character
    binding on the active Windows keyboard layout via `ToUnicodeEx`.
    """
    return _shared_check_altgr_conflicts(
        (
            hotkeys_cfg.run_active,
            hotkeys_cfg.mode_1,
            hotkeys_cfg.mode_2,
            hotkeys_cfg.mode_3,
            hotkeys_cfg.cycle_mode,
            hotkeys_cfg.undo_last,
        ),
        ignore_when_shift=True,
    )


class HotkeyManager:
    """
    Manages global shortcuts using Win32 `RegisterHotKey` on a dedicated message-loop thread,
    falling back to `pynput` for any shortcut that fails Win32 registration.
    """

    def __init__(
        self,
        hotkeys_cfg: HotkeysConfig,
        on_trigger: Callable[[HotkeyEvent], None],
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.hotkeys_cfg = hotkeys_cfg
        self.on_trigger = on_trigger
        self.on_warning = on_warning

        self._paused = False
        self._desired_running = False
        self._running = False
        self._stop_event = threading.Event()
        self._loop_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._pynput_listener: Any = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()

    @property
    def paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        with self._lifecycle_lock:
            with self._lock:
                if self._paused == paused:
                    return
                self._paused = paused
                should_start = self._desired_running and not paused
            if paused:
                # Unregister OS hotkeys so foreground applications receive the keystrokes while paused
                self._stop_listener_only()
            elif should_start:
                self._start_listener()
        logger.info("Global hotkeys %s.", "paused" if paused else "resumed")

    def _action_table(self) -> list[HotkeyEntry]:
        return [
            (1, "run_active", None, self.hotkeys_cfg.run_active),
            (2, "mode_1", "clean_only", self.hotkeys_cfg.mode_1),
            (3, "mode_2", "clean_plus_improved", self.hotkeys_cfg.mode_2),
            (4, "mode_3", "structured_json", self.hotkeys_cfg.mode_3),
            (5, "cycle_mode", None, self.hotkeys_cfg.cycle_mode),
            (6, "undo_last", None, self.hotkeys_cfg.undo_last),
        ]

    def _dispatch(self, action: str, mode: str | None) -> None:
        if self._paused:
            return
        event = HotkeyEvent(action=action, mode=mode, timestamp=time.perf_counter())
        try:
            self.on_trigger(event)
        except Exception as exc:
            logger.error("Error in hotkey trigger callback: %s", exc)

    def _start_listener(self) -> None:
        with self._lock:
            if self._paused or self._running:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._stop_event.clear()
            self._loop_ready.clear()
            self._thread_id = None
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="win32-hotkey-loop",
            )
            self._thread.start()

    def _stop_listener_only(self) -> None:
        with self._lock:
            self._stop_event.set()
            self._running = False
            thread = self._thread
            pynput_listener = self._pynput_listener
            self._pynput_listener = None
        if IS_WINDOWS:
            # Wait briefly for message queue initialization so PostThreadMessageW never races startup
            if thread is not None and thread.is_alive():
                self._loop_ready.wait(timeout=0.5)
            post_quit_to_thread(self._thread_id)
        if pynput_listener is not None:
            with contextlib.suppress(Exception):
                pynput_listener.stop()
        if thread is not None:
            thread.join(timeout=1.5)
        with self._lock:
            late_listener = self._pynput_listener
            self._pynput_listener = None
            if self._thread is thread:
                self._thread = None
                self._thread_id = None
        if late_listener is not None:
            with contextlib.suppress(Exception):
                late_listener.stop()

    def start(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._desired_running = True
            self._start_listener()

    def stop(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._desired_running = False
            self._stop_listener_only()

    def reload(self, new_cfg: HotkeysConfig) -> None:
        """Re-register shortcuts when `config.yaml` is hot-reloaded."""
        with self._lifecycle_lock:
            self._stop_listener_only()
            self.hotkeys_cfg = new_cfg
            with self._lock:
                should_start = self._desired_running and not self._paused
            if should_start:
                self._start_listener()

    def _on_registration_conflicts(self, failed_entries: list[HotkeyEntry]) -> None:
        failed_names = ", ".join(f"{s} ({a})" for _, a, _, s in failed_entries)
        warn_msg = f"Shortcut conflict on {failed_names}; using fallback listener"
        logger.warning(warn_msg)
        if self.on_warning:
            with contextlib.suppress(Exception):
                self.on_warning(warn_msg)
        self._start_pynput_fallback(failed_entries)

    def _warn_altgr_if_needed(self) -> None:
        altgr_conflicts = check_altgr_conflicts(self.hotkeys_cfg)
        if altgr_conflicts:
            altgr_msg = (
                f"Keyboard layout uses AltGr for {', '.join(altgr_conflicts)}; "
                "consider changing hotkeys in config.yaml if typing special characters is affected."
            )
            logger.warning(altgr_msg)
            if self.on_warning:
                with contextlib.suppress(Exception):
                    self.on_warning("AltGr layout detected — check hotkeys in config.yaml")

    def _run_loop(self) -> None:
        if not IS_WINDOWS:
            self._loop_ready.set()
            if not self._stop_event.is_set():
                self._start_pynput_fallback(self._action_table())
            return

        def _on_ready(tid: int) -> None:
            self._thread_id = tid
            self._loop_ready.set()

        run_win32_hotkey_loop(
            entries=self._action_table(),
            stop_event=self._stop_event,
            on_thread_ready=_on_ready,
            on_hotkey=self._dispatch,
            on_conflicts=self._on_registration_conflicts,
            on_after_register=self._warn_altgr_if_needed,
        )

    def _start_pynput_fallback(self, entries: list[HotkeyEntry]) -> None:
        try:
            listener = create_pynput_hotkey_listener(entries, self._dispatch)
            if listener is None:
                return
            prev_listener: Any = None
            with self._lock:
                if self._stop_event.is_set() or self._paused or not self._running:
                    return
                prev_listener = self._pynput_listener
                self._pynput_listener = listener
                listener.start()
            if prev_listener is not None:
                with contextlib.suppress(Exception):
                    prev_listener.stop()
        except Exception as exc:
            logger.error("Failed to start pynput fallback listener: %s", exc)


__all__ = [
    "IS_WINDOWS",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_NOREPEAT",
    "MOD_SHIFT",
    "MOD_WIN",
    "WM_HOTKEY",
    "WM_QUIT",
    "HotkeyEvent",
    "HotkeyManager",
    "check_altgr_conflicts",
    "shortcut_to_pynput_format",
    "shortcut_to_win32_modifiers_and_vk",
]