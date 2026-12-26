"""
Clipboard backup, active-window verification, auto-paste (`Ctrl+V` / `Ctrl+Shift+V`),
and delayed clipboard restoration for VoicePrompt AI (Task 1.5, Task 6.1).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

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
    restore_clipboard,
    schedule_clipboard_restore,
    write_clipboard_unicode_text,
)
from promptcore.desktop.win32_process import is_process_elevated as _is_process_elevated
from promptcore.desktop.win32_process import open_clipboard_with_retry as _open_clipboard_with_retry
from promptcore.desktop.win32_process import query_process_name_win32 as _query_process_name_win32

from voiceprompt.config import AppSettings
from voiceprompt.keys import release_modifiers, send_shortcut

logger = logging.getLogger(__name__)


def inject_text(
    text: str,
    target_hwnd: int,
    process_name: str,
    settings: AppSettings,
    on_notice: Callable[[str], None] | None = None,
) -> tuple[bool, float]:
    """
    Back up current clipboard, write `text`, verify `target_hwnd` is still focused,
    send `Ctrl+V` or `Ctrl+Shift+V` (per `paste.rules`), and schedule clipboard restoration
    after `paste.restore_delay_ms`.
    If the active window changed while STT/LLM ran, leaves `text` on the clipboard and
    notifies the user instead of pasting into the wrong window (Task 1.5).
    Returns `(pasted_ok, paste_ms)`.
    """
    t0 = time.perf_counter()
    pending_backup = cancel_pending_clipboard_restore()
    if (
        pending_backup is not None
        and pending_backup.backup_ok
        and pending_backup.seq_after_paste is not None
        and get_clipboard_sequence_number() == pending_backup.seq_after_paste
    ):
        pending_backup.seq_after_paste = None
        backup = pending_backup
    else:
        backup = backup_clipboard()

    if not write_clipboard_unicode_text(text):
        restore_clipboard(backup)
        return False, (time.perf_counter() - t0) * 1000.0

    cur_hwnd, _, _ = get_foreground_window_info()
    if target_hwnd and cur_hwnd != target_hwnd:
        logger.info(
            "Foreground window changed (%s -> %s); leaving transcript on clipboard without pasting.",
            target_hwnd,
            cur_hwnd,
        )
        if on_notice:
            on_notice("Window changed — transcript copied to clipboard")
        return False, (time.perf_counter() - t0) * 1000.0

    release_modifiers(wait_for_release=settings.paste.wait_for_release)
    paste_shortcut = settings.paste.get_paste_shortcut(process_name)
    send_shortcut(paste_shortcut)

    backup.seq_after_paste = get_clipboard_sequence_number()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if settings.paste.restore_clipboard:
        delay_s = settings.paste.restore_delay_ms / 1000.0
        schedule_clipboard_restore(
            backup,
            delay_s,
            name="voice-clipboard-restore",
            restore_fn=restore_clipboard,
        )

    return True, elapsed_ms


__all__ = [
    "CF_UNICODETEXT",
    "IS_WINDOWS",
    "_SKIP_RAW_FORMATS",
    "ClipboardBackup",
    "_is_process_elevated",
    "_open_clipboard_with_retry",
    "_query_process_name_win32",
    "backup_clipboard",
    "get_clipboard_sequence_number",
    "get_foreground_window_info",
    "inject_text",
    "is_current_process_elevated",
    "restore_clipboard",
    "write_clipboard_unicode_text",
]
