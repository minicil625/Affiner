"""
In-place selection replacement, delayed clipboard restoration, and 1-step Undo (Task 1.3).
Checks that the foreground `HWND` has not changed before pasting; if it changed, leaves
the refined output on the clipboard and notifies the user instead of pasting into the wrong window.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from promptcore.desktop.win32_keys import release_modifiers, send_shortcut
from promptcore.desktop.win32_process import (
    cancel_pending_clipboard_restore,
    schedule_clipboard_restore,
    write_clipboard_unicode_text,
)
from textprompt.config import AppSettings
from textprompt.text_capture import (
    ClipboardBackup,
    get_clipboard_sequence_number,
    get_foreground_window_info,
    restore_clipboard,
)

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"

if IS_WINDOWS:
    import win32gui


@dataclass
class UndoRecord:
    """Stores the original text and target window of the last replacement for `Ctrl+Alt+Z`."""

    original_text: str
    replaced_text: str
    hwnd: int
    process_name: str


class UndoManager:
    """Thread-safe holder for the last replacement so the user can undo with `Ctrl+Alt+Z`."""

    def __init__(self) -> None:
        self._last: UndoRecord | None = None
        self._lock = threading.Lock()

    def record(self, original_text: str, replaced_text: str, hwnd: int, process_name: str) -> None:
        with self._lock:
            self._last = UndoRecord(
                original_text=original_text,
                replaced_text=replaced_text,
                hwnd=hwnd,
                process_name=process_name,
            )

    def peek_last(self) -> UndoRecord | None:
        with self._lock:
            return self._last

    def clear_if_matches(self, record: UndoRecord) -> None:
        with self._lock:
            if self._last is record:
                self._last = None

    def pop_last(self) -> UndoRecord | None:
        with self._lock:
            rec = self._last
            self._last = None
            return rec

    def has_undo(self) -> bool:
        with self._lock:
            return self._last is not None


def replace_selection(
    text: str,
    backup: ClipboardBackup,
    target_hwnd: int,
    process_name: str,
    settings: AppSettings,
    on_notice: Callable[[str], None] | None = None,
    *,
    sync_restore: bool = False,
    local_only: bool = False,
) -> tuple[bool, float]:
    """
    Write `text` to the clipboard, verify `target_hwnd` is still focused, send Paste
    (`Ctrl+V` or `Ctrl+Shift+V`), and schedule clipboard restoration after `restore_delay_ms`.
    When `sync_restore=True` (e.g. CLI `--once`), waits for `restore_delay_ms` and restores
    synchronously so a daemon timer is not killed when the process exits.
    When `local_only=True` and focus changed, restores the backed-up clipboard rather than
    leaving excluded-app text on the clipboard.
    Returns `(pasted_ok, paste_ms)`.
    """
    t0 = time.perf_counter()

    if not write_clipboard_unicode_text(text):
        restore_clipboard(backup)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, elapsed_ms

    # Snapshot clipboard sequence immediately after writing our payload so any concurrent
    # copy during focus check / modifier release / SendInput is detected and never overwritten.
    backup.seq_after_paste = get_clipboard_sequence_number()

    # Verify foreground HWND has not changed while rules/LLM were running (Task 1.3 & 6.1)
    cur_hwnd, _, _ = get_foreground_window_info()
    if target_hwnd and cur_hwnd != target_hwnd:
        if local_only:
            restore_clipboard(backup)
            logger.info(
                "Foreground window changed (%s -> %s) for excluded app; restored clipboard without pasting.",
                target_hwnd,
                cur_hwnd,
            )
            if on_notice:
                on_notice("Window changed — aborted paste for excluded app")
        else:
            backup.seq_after_paste = None
            logger.info(
                "Foreground window changed (%s -> %s); leaving result on clipboard without pasting.",
                target_hwnd,
                cur_hwnd,
            )
            if on_notice:
                on_notice("Window changed — result copied to clipboard")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, elapsed_ms

    # Release any held modifiers and send paste keystroke
    release_modifiers(wait_for_release=settings.capture.wait_for_release)
    paste_shortcut = settings.paste.get_paste_shortcut(process_name)
    send_shortcut(paste_shortcut)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if settings.paste.restore_clipboard:
        delay_s = settings.paste.restore_delay_ms / 1000.0
        if sync_restore:
            cancel_pending_clipboard_restore()
            time.sleep(delay_s)
            restore_clipboard(backup)
        else:
            schedule_clipboard_restore(
                backup,
                delay_s,
                name="clipboard-restore",
                restore_fn=restore_clipboard,
            )

    return True, elapsed_ms


def perform_undo(
    undo_mgr: UndoManager,
    settings: AppSettings,
    on_notice: Callable[[str], None] | None = None,
    *,
    allow_focus_restore: bool = False,
) -> bool:
    """
    Revert the last replacement from `UndoManager`:
      - When `allow_focus_restore=True` (e.g. tray menu click), attempts to refocus `record.hwnd`.
      - If the active window differs from `record.hwnd` (including `cur_hwnd == 0`), copies
        `record.original_text` to the clipboard and notifies the user instead of injecting into the wrong window.
      - For GUI editors (`ctrl+v`), sends native `Ctrl+Z` without touching the clipboard.
      - For terminal emulators (which lack native text undo), copies `record.original_text` to
        the clipboard and notifies the user instead of appending via `Ctrl+Shift+V`.
      - Only clears the stored `UndoRecord` once the undo/clipboard copy succeeds so transient
        clipboard lock failures never lose the user's original text.
    """
    record = undo_mgr.peek_last()
    if record is None:
        if on_notice:
            on_notice("Nothing to undo")
        return False

    cur_hwnd, proc_name, _ = get_foreground_window_info()
    if allow_focus_restore and record.hwnd and cur_hwnd != record.hwnd and IS_WINDOWS:
        try:
            win32gui.SetForegroundWindow(record.hwnd)
            time.sleep(0.025)
            cur_hwnd, proc_name, _ = get_foreground_window_info()
        except Exception as exc:
            logger.debug("Could not refocus undo target window %s: %s", record.hwnd, exc)

    if record.hwnd and cur_hwnd != record.hwnd:
        if not write_clipboard_unicode_text(record.original_text):
            if on_notice:
                on_notice("Clipboard busy — undo preserved; try again")
            return False
        undo_mgr.clear_if_matches(record)
        logger.info(
            "Foreground window (%s) differs from undo target (%s); copied original text to clipboard.",
            cur_hwnd,
            record.hwnd,
        )
        if on_notice:
            on_notice("Window changed — original text copied to clipboard")
        return False

    target_proc = record.process_name or proc_name
    paste_shortcut = settings.paste.get_paste_shortcut(target_proc)
    if paste_shortcut.strip().lower() != "ctrl+v":
        # Terminal emulators do not support native text Ctrl+Z, and pasting would append text
        if not write_clipboard_unicode_text(record.original_text):
            if on_notice:
                on_notice("Clipboard busy — undo preserved; try again")
            return False
        undo_mgr.clear_if_matches(record)
        if on_notice:
            on_notice("Terminal undo — original text copied to clipboard")
        return True

    # Native Ctrl+Z cleanly reverts the synthetic Ctrl+V replacement without touching the clipboard
    release_modifiers(wait_for_release=settings.capture.wait_for_release)
    send_shortcut("ctrl+z")
    undo_mgr.clear_if_matches(record)

    if on_notice:
        on_notice("Undid last replacement")
    return True