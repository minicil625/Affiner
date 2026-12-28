"""
Shared Win32 `RegisterHotKey` message-loop runner and `pynput` fallback helper
for TextPrompt AI and VoicePrompt AI.
Caches `user32`/`kernel32` DLL handles with configured signatures and guarantees
clean `WM_QUIT` wakeup and `UnregisterHotKey` cleanup.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import threading
from collections.abc import Callable
from functools import lru_cache, partial
from typing import Any

from promptcore.desktop.win32_keys import (
    IS_WINDOWS,
    WM_HOTKEY,
    WM_QUIT,
    shortcut_to_pynput_format,
    shortcut_to_win32_modifiers_and_vk,
)

logger = logging.getLogger(__name__)

HotkeyEntry = tuple[int, str, str | None, str]


@lru_cache(maxsize=1)
def _get_hotkey_dlls() -> tuple[Any, Any]:
    """Return cached `(user32, kernel32)` handles with hotkey/message-loop signatures."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    return user32, kernel32


def post_quit_to_thread(thread_id: int | None) -> bool:
    """Post `WM_QUIT` to a Win32 hotkey message-loop thread to unblock `GetMessageW`."""
    if not IS_WINDOWS or thread_id is None:
        return False
    with contextlib.suppress(Exception):
        user32, _ = _get_hotkey_dlls()
        return bool(user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0))
    return False


def create_pynput_hotkey_listener(
    entries: list[HotkeyEntry],
    on_dispatch: Callable[[str, str | None], None],
) -> Any:
    """Build (without starting) a daemon `pynput.keyboard.GlobalHotKeys` listener for `entries`."""
    from pynput import keyboard

    mapping: dict[str, Callable[[], None]] = {}
    for _, action, mode, shortcut_str in entries:
        pynput_str = shortcut_to_pynput_format(shortcut_str)
        mapping[pynput_str] = partial(on_dispatch, action, mode)

    if not mapping:
        return None
    listener = keyboard.GlobalHotKeys(mapping)
    listener.daemon = True
    return listener


def run_win32_hotkey_loop(
    *,
    entries: list[HotkeyEntry],
    stop_event: threading.Event,
    on_thread_ready: Callable[[int], None],
    on_hotkey: Callable[[str, str | None], None],
    on_conflicts: Callable[[list[HotkeyEntry]], None] | None = None,
    on_after_register: Callable[[], None] | None = None,
) -> None:
    """
    Create a Win32 thread message queue, register `entries` via `RegisterHotKey`,
    pump `WM_HOTKEY` until `WM_QUIT` or `stop_event`, and unregister all IDs on exit.
    """
    from ctypes import wintypes

    user32, kernel32 = _get_hotkey_dlls()
    tid = int(kernel32.GetCurrentThreadId())
    # Force message queue creation before signaling ready so PostThreadMessageW never races startup
    msg = wintypes.MSG()
    user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
    on_thread_ready(tid)

    if stop_event.is_set():
        return

    registered_ids: dict[int, tuple[str, str | None]] = {}
    failed_entries: list[HotkeyEntry] = []

    for hk_id, action, mode, shortcut_str in entries:
        try:
            win_mods, vk = shortcut_to_win32_modifiers_and_vk(shortcut_str)
            if bool(user32.RegisterHotKey(None, hk_id, win_mods, vk)):
                registered_ids[hk_id] = (action, mode)
                logger.debug("Registered Win32 hotkey #%d (%s -> %s)", hk_id, shortcut_str, action)
            else:
                failed_entries.append((hk_id, action, mode, shortcut_str))
        except Exception as exc:
            logger.warning("Invalid shortcut %r for %s: %s", shortcut_str, action, exc)

    if failed_entries and not stop_event.is_set() and on_conflicts is not None:
        on_conflicts(failed_entries)

    if on_after_register is not None:
        on_after_register()

    try:
        while not stop_event.is_set():
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0 or msg.message == WM_QUIT:
                break
            if msg.message == WM_HOTKEY:
                hk_id = int(msg.wParam)
                target = registered_ids.get(hk_id)
                if target is not None:
                    on_hotkey(target[0], target[1])
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        for hk_id in registered_ids:
            with contextlib.suppress(Exception):
                user32.UnregisterHotKey(None, hk_id)


__all__ = [
    "HotkeyEntry",
    "create_pynput_hotkey_listener",
    "post_quit_to_thread",
    "run_win32_hotkey_loop",
]
