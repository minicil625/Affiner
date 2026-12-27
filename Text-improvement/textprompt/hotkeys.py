"""
Native Win32 `RegisterHotKey` message loop on a dedicated background thread,
with `pynput.keyboard.GlobalHotKeys` fallback (Task 1.1).
Consumes the shortcut at the OS level with 0% idle CPU.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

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

    def _action_table(self) -> list[tuple[int, str, str | None, str]]:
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
            if self._paused:
                return
            if self._thread is not None and self._thread.is_alive():
                return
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
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if IS_WINDOWS:
            # Wait briefly for message queue initialization so PostThreadMessageW never races startup
            if thread is not None and thread.is_alive():
                self._loop_ready.wait(timeout=0.5)
            tid = self._thread_id
            if tid is not None:
                with contextlib.suppress(Exception):
                    from ctypes import wintypes

                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    user32.PostThreadMessageW.argtypes = [
                        wintypes.DWORD,
                        wintypes.UINT,
                        wintypes.WPARAM,
                        wintypes.LPARAM,
                    ]
                    user32.PostThreadMessageW.restype = wintypes.BOOL
                    user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if self._pynput_listener is not None:
            with contextlib.suppress(Exception):
                self._pynput_listener.stop()
            self._pynput_listener = None
        if thread is not None:
            thread.join(timeout=1.5)
        with self._lock:
            if self._thread is thread:
                self._thread = None
                self._thread_id = None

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

    def _run_loop(self) -> None:
        if not IS_WINDOWS:
            self._loop_ready.set()
            self._start_pynput_fallback(self._action_table())
            return

        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self._thread_id = int(kernel32.GetCurrentThreadId())
        # Force message queue creation before signaling `_loop_ready` so PostThreadMessageW always succeeds
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._loop_ready.set()

        if self._stop_event.is_set():
            return

        registered_ids: dict[int, tuple[str, str | None]] = {}
        failed_entries: list[tuple[int, str, str | None, str]] = []

        for hk_id, action, mode, shortcut_str in self._action_table():
            try:
                win_mods, vk = shortcut_to_win32_modifiers_and_vk(shortcut_str)
                ok = bool(user32.RegisterHotKey(None, hk_id, win_mods, vk))
                if ok:
                    registered_ids[hk_id] = (action, mode)
                    logger.debug("Registered Win32 hotkey #%d (%s -> %s)", hk_id, shortcut_str, action)
                else:
                    failed_entries.append((hk_id, action, mode, shortcut_str))
            except Exception as exc:
                logger.warning("Invalid shortcut %r for %s: %s", shortcut_str, action, exc)

        if failed_entries:
            failed_names = ", ".join(f"{s} ({a})" for _, a, _, s in failed_entries)
            warn_msg = f"Shortcut conflict on {failed_names}; using fallback listener"
            logger.warning(warn_msg)
            if self.on_warning:
                with contextlib.suppress(Exception):
                    self.on_warning(warn_msg)
            self._start_pynput_fallback(failed_entries)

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

        try:
            while not self._stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0 or msg.message == WM_QUIT:
                    break
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    target = registered_ids.get(hk_id)
                    if target is not None:
                        self._dispatch(target[0], target[1])
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hk_id in registered_ids:
                with contextlib.suppress(Exception):
                    user32.UnregisterHotKey(None, hk_id)

    def _start_pynput_fallback(self, entries: list[tuple[int, str, str | None, str]]) -> None:
        try:
            from functools import partial

            from pynput import keyboard

            mapping: dict[str, Callable[[], None]] = {}
            for _, action, mode, shortcut_str in entries:
                pynput_str = shortcut_to_pynput_format(shortcut_str)
                mapping[pynput_str] = partial(self._dispatch, action, mode)

            if mapping:
                self._pynput_listener = keyboard.GlobalHotKeys(mapping)
                self._pynput_listener.daemon = True
                self._pynput_listener.start()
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