"""
Selection capture and multi-format clipboard backup (Task 1.2, Task 6.1).
Uses `GetClipboardSequenceNumber()` polling every 5 ms after `SendInput(Ctrl+C)`
so copy detection takes 10-40 ms instead of a fixed sleep.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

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
)
from promptcore.desktop.win32_process import is_process_elevated as _is_process_elevated
from promptcore.desktop.win32_process import open_clipboard_with_retry as _open_clipboard_with_retry
from promptcore.desktop.win32_process import query_process_name_win32 as _query_process_name_win32
from textprompt.config import AppSettings

logger = logging.getLogger(__name__)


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
        backup = backup_clipboard(mode=settings.capture.backup_formats)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            is_elevated=True,
            empty=True,
            capture_ms=elapsed,
        )

    pending_backup = cancel_pending_clipboard_restore()
    if (
        pending_backup is not None
        and pending_backup.backup_ok
        and pending_backup.seq_after_paste is not None
        and get_clipboard_sequence_number() == pending_backup.seq_after_paste
        and not (settings.capture.backup_formats == "all" and pending_backup.text_only)
    ):
        pending_backup.seq_after_paste = None
        backup = pending_backup
    else:
        backup = backup_clipboard(mode=settings.capture.backup_formats)

    seq0 = get_clipboard_sequence_number()
    release_modifiers(
        wait_for_release=settings.capture.wait_for_release,
        timeout_ms=settings.capture.copy_timeout_ms,
    )

    if settings.capture.auto_select_all:
        send_shortcut("ctrl+a")
        time.sleep(0.015)

    copy_shortcut = settings.capture.get_copy_shortcut(proc_name)
    send_shortcut(copy_shortcut)

    # Poll GetClipboardSequenceNumber every 5 ms up to copy_timeout_ms (Task 1.2)
    timeout_s = settings.capture.copy_timeout_ms / 1000.0
    deadline = time.perf_counter() + timeout_s
    copied = False
    while time.perf_counter() < deadline:
        if get_clipboard_sequence_number() != seq0:
            copied = True
            break
        time.sleep(0.005)

    if not copied:
        restore_clipboard(backup)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            empty=True,
            capture_ms=elapsed,
        )

    raw_text = read_clipboard_unicode_text()
    if not raw_text or not raw_text.strip():
        restore_clipboard(backup)
        elapsed = (time.perf_counter() - t0) * 1000.0
        return CaptureResult(
            text="",
            backup=backup,
            hwnd=hwnd,
            process_name=proc_name,
            local_only=local_only,
            empty=True,
            capture_ms=elapsed,
        )

    # Normalize Windows \r\n line endings to \n internally while remembering a trailing
    # line-break from full-line selections so pasting doesn't merge the following line.
    normalized_raw = raw_text.replace("\r\n", "\n")
    had_trailing_newline = normalized_raw.endswith("\n")
    normalized = normalized_raw[:-1] if had_trailing_newline else normalized_raw
    original_length = len(normalized)
    truncated = False
    if len(normalized) > settings.capture.max_chars:
        normalized = normalized[: settings.capture.max_chars]
        truncated = True

    elapsed = (time.perf_counter() - t0) * 1000.0
    return CaptureResult(
        text=normalized,
        backup=backup,
        hwnd=hwnd,
        process_name=proc_name,
        local_only=local_only,
        truncated=truncated,
        original_length=original_length,
        empty=False,
        capture_ms=elapsed,
        had_trailing_newline=had_trailing_newline,
    )


__all__ = [
    "CF_UNICODETEXT",
    "IS_WINDOWS",
    "_SKIP_RAW_FORMATS",
    "CaptureResult",
    "ClipboardBackup",
    "_is_process_elevated",
    "_open_clipboard_with_retry",
    "_query_process_name_win32",
    "backup_clipboard",
    "capture_selection",
    "get_clipboard_sequence_number",
    "get_foreground_window_info",
    "is_current_process_elevated",
    "read_clipboard_unicode_text",
    "restore_clipboard",
]