"""
Clipboard backup, active-window verification, auto-paste (`Ctrl+V` / `Ctrl+Shift+V`),
and delayed clipboard restoration for VoicePrompt AI (Task 1.5, Task 6.1).
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

import psutil

from voiceprompt.config import AppSettings
from voiceprompt.keys import release_modifiers, send_shortcut

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"
CF_UNICODETEXT: Final[int] = 13

_SKIP_RAW_FORMATS: Final[frozenset[int]] = frozenset(
    {
        2,   # CF_BITMAP (GDI handle)
        3,   # CF_METAFILEPICT (handle)
        9,   # CF_PALETTE (GDI handle)
        14,  # CF_ENHMETAFILE (handle)
    }
)

if IS_WINDOWS:
    import win32clipboard
    import win32gui
    import win32process


@dataclass
class ClipboardBackup:
    """Stores backed-up clipboard formats so user data is never lost after auto-paste."""

    formats: dict[int, Any] = field(default_factory=dict)
    seq_at_backup: int | None = None
    seq_after_paste: int | None = None


def get_clipboard_sequence_number() -> int:
    if not IS_WINDOWS:
        return 0
    return int(ctypes.windll.user32.GetClipboardSequenceNumber())


def _query_process_name_win32(pid: int) -> str | None:
    """Fallback process-name lookup via `QueryFullProcessImageNameW` when `psutil` raises AccessDenied."""
    if not IS_WINDOWS or pid <= 0:
        return None
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return None
    try:
        buf_size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_size.value)
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(buf_size)):
            return buf.value.rsplit("\\", 1)[-1] or None
        return None
    finally:
        kernel32.CloseHandle(h_proc)


def _is_process_elevated(pid: int) -> bool:
    """Return True if target PID is running elevated and we cannot inject keystrokes into it (Task 6.1)."""
    if not IS_WINDOWS or pid <= 0:
        return False
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TOKEN_ELEVATION = 20
    ERROR_ACCESS_DENIED = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return True

    try:
        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_token)):
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            elevation = wintypes.DWORD(0)
            ret_len = wintypes.DWORD(0)
            res = advapi32.GetTokenInformation(
                h_token,
                TOKEN_ELEVATION,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(ret_len),
            )
            if res:
                return bool(elevation.value)
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        finally:
            kernel32.CloseHandle(h_token)
    finally:
        kernel32.CloseHandle(h_proc)


def is_current_process_elevated() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def get_foreground_window_info() -> tuple[int, str, bool]:
    """
    Return `(hwnd, process_name, target_requires_admin)` for the active foreground window.
    Isolates process-name lookup so `psutil.AccessDenied` never bypasses elevation or `excluded_apps`.
    """
    if not IS_WINDOWS:
        return 0, "unknown.exe", False
    try:
        hwnd = int(win32gui.GetForegroundWindow())
        if not hwnd:
            return 0, "unknown.exe", False
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception as exc:
        logger.debug("Could not inspect foreground window: %s", exc)
        return 0, "unknown.exe", False

    proc_name = "unknown.exe"
    if pid > 0:
        try:
            proc_name = psutil.Process(pid).name()
        except Exception:
            fallback_name = _query_process_name_win32(pid)
            if fallback_name:
                proc_name = fallback_name

    try:
        target_elevated = _is_process_elevated(pid) and not is_current_process_elevated()
    except Exception:
        target_elevated = False
    return hwnd, proc_name, target_elevated


def _open_clipboard_with_retry(retries: int = 10, delay_ms: int = 5) -> bool:
    if not IS_WINDOWS:
        return False
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            return True
        except Exception:
            time.sleep(delay_ms / 1000.0)
    return False


def backup_clipboard() -> ClipboardBackup:
    """Back up current clipboard contents before writing transcript output."""
    backup = ClipboardBackup(seq_at_backup=get_clipboard_sequence_number())
    if not IS_WINDOWS:
        return backup

    if not _open_clipboard_with_retry():
        return backup

    try:
        fmt = 0
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if fmt == 0:
                break
            if fmt in _SKIP_RAW_FORMATS:
                continue
            try:
                data = win32clipboard.GetClipboardData(fmt)
                if isinstance(data, (str, bytes)):
                    backup.formats[fmt] = data
            except Exception:
                continue
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass

    return backup


def restore_clipboard(backup: ClipboardBackup) -> bool:
    """
    Restore backed-up clipboard formats unless the user copied something new since paste.
    """
    if not IS_WINDOWS:
        return True

    if backup.seq_after_paste is not None:
        current_seq = get_clipboard_sequence_number()
        if current_seq != backup.seq_after_paste:
            logger.debug("Skipping clipboard restore because user copied new data.")
            return False
    elif backup.seq_at_backup is not None:
        current_seq = get_clipboard_sequence_number()
        if current_seq == backup.seq_at_backup:
            return True

    if not _open_clipboard_with_retry():
        return False

    try:
        win32clipboard.EmptyClipboard()
        for fmt, data in backup.formats.items():
            try:
                if fmt == CF_UNICODETEXT and isinstance(data, str):
                    win32clipboard.SetClipboardData(CF_UNICODETEXT, data)
                elif isinstance(data, (bytes, str)):
                    win32clipboard.SetClipboardData(fmt, data)
            except Exception as exc:
                logger.debug("Could not restore clipboard format %s: %s", fmt, exc)
        return True
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass


def write_clipboard_unicode_text(text: str) -> bool:
    """Write `CF_UNICODETEXT` to the clipboard, normalizing `\\n` to `\\r\\n` on Windows."""
    if not IS_WINDOWS:
        return True
    win_text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if not _open_clipboard_with_retry():
        return False
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(CF_UNICODETEXT, win_text)
        return True
    except Exception as exc:
        logger.error("Failed to write CF_UNICODETEXT to clipboard: %s", exc)
        return False
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass


def inject_text(
    text: str,
    target_hwnd: int,
    process_name: str,
    settings: AppSettings,
    on_notice: Callable[[str], None] | None = None,
) -> tuple[bool, float]:
    """
    Back up clipboard, write `text` (`CF_UNICODETEXT`), verify `target_hwnd` is still focused,
    send Paste (`Ctrl+V` or `Ctrl+Shift+V`), and schedule clipboard restore after `restore_delay_ms` (Task 1.5).
    Returns `(pasted_ok, paste_ms)`.
    """
    t0 = time.perf_counter()
    backup = backup_clipboard()

    if not write_clipboard_unicode_text(text):
        restore_clipboard(backup)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, elapsed_ms

    cur_hwnd, _, _ = get_foreground_window_info()
    if target_hwnd and cur_hwnd and cur_hwnd != target_hwnd:
        logger.info(
            "Foreground window changed (%s -> %s); leaving result on clipboard without pasting.",
            target_hwnd,
            cur_hwnd,
        )
        if on_notice:
            on_notice("Window changed — result copied to clipboard")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return False, elapsed_ms

    release_modifiers(wait_for_release=settings.paste.wait_for_release)
    paste_shortcut = settings.paste.get_paste_shortcut(process_name)
    send_shortcut(paste_shortcut)

    backup.seq_after_paste = get_clipboard_sequence_number()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if settings.paste.restore_clipboard:
        delay_s = settings.paste.restore_delay_ms / 1000.0
        timer = threading.Timer(delay_s, restore_clipboard, args=(backup,))
        timer.daemon = True
        timer.name = "clipboard-restore"
        timer.start()

    return True, elapsed_ms
