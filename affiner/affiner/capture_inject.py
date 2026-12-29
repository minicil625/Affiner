"""
Unified selection capture, clipboard paste/restore, and 1-step Undo for Affiner.
Used by both selected-text replacement and voice transcript injection.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from affiner.config import AppSettings
from promptcore.desktop.win32_keys import release_modifiers, send_shortcut
from promptcore.desktop.win32_process import (
    _SKIP_RAW_FORMATS,
    CF_UNICODETEXT,
    IS_WINDOWS,
    ClipboardBackup,
    backup_clipboard,
    cancel_pending_clipboard_restore,
    get_clipboard_sequence_number,
    get_foreground_window_info,
    is_current_process_elevated,
    read_clipboard_unicode_text,
    restore_clipboard,
    schedule_clipboard_restore,
    write_clipboard_unicode_text,
)

logger = logging.getLogger(__name__)

if IS_WINDOWS:
    import win32gui


@dataclass
class CaptureResult:
    """Returned by `capture_selection()`."""

    text: str
    backup: ClipboardBackup
    hwnd: int
    process_name: str
    local_only: bool = False
    is_elevated: bool = False
    truncated: bool = False
    original_length: int = 0
    empty: bool = False
    capture_ms: float = 0.0
    had_trailing_newline: bool = False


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


def _take_or_reuse_backup() -> ClipboardBackup:
    """Reuse an unexpired prior paste backup if the clipboard wasn't touched, else take a fresh backup."""
    pending = cancel_pending_clipboard_restore()
    if (
        pending is not None
        and pending.backup_ok
        and pending.seq_after_paste is not None
        and get_clipboard_sequence_number() == pending.seq_after_paste
    ):
        pending.seq_after_paste = None
        return pending
    return backup_clipboard(mode="all")


def capture_selection(settings: AppSettings) -> CaptureResult:
    """
    Back up clipboard, release held modifiers, simulate Copy (`Ctrl+C` or `Ctrl+Shift+C`),
    poll `GetClipboardSequenceNumber()` every 5 ms up to `copy_timeout_ms`, and read text.
    """
    t0 = time.perf_counter()
    hwnd, proc_name, requires_admin = get_foreground_window_info()
    local_only = settings.is_app_excluded(proc_name)

    if requires_admin:
        # Abort before cancelling any pending clipboard restore timer from a prior trigger
        backup = backup_clipboard(mode="all")
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            is_elevated=True,
            empty=True,
            capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    backup = _take_or_reuse_backup()
    seq0 = get_clipboard_sequence_number()
    release_modifiers(wait_for_release=False, timeout_ms=settings.capture.copy_timeout_ms)
    send_shortcut(settings.capture.get_copy_shortcut(proc_name))

    deadline = time.perf_counter() + (settings.capture.copy_timeout_ms / 1000.0)
    copied = False
    while time.perf_counter() < deadline:
        if get_clipboard_sequence_number() != seq0:
            copied = True
            break
        time.sleep(0.005)

    if not copied:
        restore_clipboard(backup)
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            empty=True,
            capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    raw_text = read_clipboard_unicode_text()
    if not raw_text or not raw_text.strip():
        restore_clipboard(backup)
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            empty=True,
            capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    normalized_raw = raw_text.replace("\r\n", "\n")
    had_trailing_newline = normalized_raw.endswith("\n")
    normalized = normalized_raw[:-1] if had_trailing_newline else normalized_raw
    original_length = len(normalized)
    truncated = False
    if len(normalized) > settings.capture.max_chars:
        normalized = normalized[: settings.capture.max_chars]
        truncated = True

    return CaptureResult(
        text=normalized,
        backup=backup,
        hwnd=hwnd,
        process_name=proc_name,
        local_only=local_only,
        truncated=truncated,
        original_length=original_length,
        empty=False,
        capture_ms=(time.perf_counter() - t0) * 1000.0,
        had_trailing_newline=had_trailing_newline,
    )


def inject_text(
    text: str,
    target_hwnd: int,
    process_name: str,
    settings: AppSettings,
    on_notice: Callable[[str], None] | None = None,
    *,
    backup: ClipboardBackup | None = None,
    sync_restore: bool = False,
    local_only: bool = False,
    allow_focus_restore: bool = False,
) -> tuple[bool, float]:
    """
    Write `text` to the clipboard, verify `target_hwnd` is still focused, send Paste
    (`Ctrl+V` or `Ctrl+Shift+V`), and schedule clipboard restoration after `restore_delay_ms`.
    When `backup` is omitted (voice dictation), backs up the clipboard automatically first.
    Returns `(pasted_ok, paste_ms)`.
    """
    t0 = time.perf_counter()
    active_backup = backup if backup is not None else _take_or_reuse_backup()

    if not write_clipboard_unicode_text(text):
        restore_clipboard(active_backup)
        return False, (time.perf_counter() - t0) * 1000.0

    # Snapshot sequence immediately after writing so a concurrent user copy is never overwritten
    active_backup.seq_after_paste = get_clipboard_sequence_number()

    cur_hwnd, _, _ = get_foreground_window_info()
    if allow_focus_restore and target_hwnd and cur_hwnd != target_hwnd and IS_WINDOWS:
        try:
            win32gui.SetForegroundWindow(target_hwnd)
            time.sleep(0.025)
            cur_hwnd, _, _ = get_foreground_window_info()
        except Exception as exc:
            logger.debug("Could not refocus target window %s: %s", target_hwnd, exc)

    if target_hwnd and cur_hwnd != target_hwnd:
        if local_only:
            restore_clipboard(active_backup)
            logger.info(
                "Foreground window changed (%s -> %s) for excluded app; restored clipboard without pasting.",
                target_hwnd,
                cur_hwnd,
            )
            if on_notice:
                on_notice("Window changed — aborted paste for excluded app")
        else:
            active_backup.seq_after_paste = None
            logger.info(
                "Foreground window changed (%s -> %s); leaving result on clipboard without pasting.",
                target_hwnd,
                cur_hwnd,
            )
            if on_notice:
                on_notice("Window changed — result copied to clipboard")
        return False, (time.perf_counter() - t0) * 1000.0

    release_modifiers(wait_for_release=False)
    send_shortcut(settings.paste.get_paste_shortcut(process_name))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if settings.paste.restore_clipboard:
        delay_s = settings.paste.restore_delay_ms / 1000.0
        if sync_restore:
            cancel_pending_clipboard_restore()
            time.sleep(delay_s)
            restore_clipboard(active_backup)
        else:
            schedule_clipboard_restore(
                active_backup,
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
    Revert the last text replacement from `UndoManager`:
      - For GUI editors (`ctrl+v`), sends native `Ctrl+Z` without touching the clipboard.
      - For terminals or if the window changed, copies `original_text` to the clipboard.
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
        if on_notice:
            on_notice("Window changed — original text copied to clipboard")
        return False

    target_proc = record.process_name or proc_name
    paste_shortcut = settings.paste.get_paste_shortcut(target_proc)
    if paste_shortcut.strip().lower() != "ctrl+v":
        if not write_clipboard_unicode_text(record.original_text):
            if on_notice:
                on_notice("Clipboard busy — undo preserved; try again")
            return False
        undo_mgr.clear_if_matches(record)
        if on_notice:
            on_notice("Terminal undo — original text copied to clipboard")
        return True

    release_modifiers(wait_for_release=False)
    send_shortcut("ctrl+z")
    undo_mgr.clear_if_matches(record)
    if on_notice:
        on_notice("Undid last replacement")
    return True


__all__ = [
    "CF_UNICODETEXT",
    "IS_WINDOWS",
    "_SKIP_RAW_FORMATS",
    "CaptureResult",
    "ClipboardBackup",
    "UndoManager",
    "UndoRecord",
    "backup_clipboard",
    "capture_selection",
    "get_clipboard_sequence_number",
    "get_foreground_window_info",
    "inject_text",
    "is_current_process_elevated",
    "perform_undo",
    "read_clipboard_unicode_text",
    "restore_clipboard",
    "write_clipboard_unicode_text",
]
