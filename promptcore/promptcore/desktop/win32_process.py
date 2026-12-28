"""
Shared Win32 foreground window inspection, 64-bit safe elevation checks,
and multi-format clipboard backup/restore helpers.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import struct
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Final

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"
CF_BITMAP: Final[int] = 2
CF_DIB: Final[int] = 8
CF_UNICODETEXT: Final[int] = 13
CF_HDROP: Final[int] = 15
CF_DIBV5: Final[int] = 17

MAX_CLIPBOARD_BACKUP_BYTES: Final[int] = 16 * 1024 * 1024  # 16 MB safety cap

# Clipboard formats that cannot or should not be raw-copied via GetClipboardData/SetClipboardData bytes.
# Note: CF_BITMAP (2) is preserved indirectly via Windows' synthesized CF_DIB (8) format, and
# CF_HDROP (15) is serialized/restored explicitly as a Win32 DROPFILES UTF-16LE buffer.
_SKIP_RAW_FORMATS: Final[frozenset[int]] = frozenset(
    {
        CF_BITMAP,  # GDI handle (preserved via synthesized CF_DIB)
        3,          # CF_METAFILEPICT (handle)
        9,          # CF_PALETTE (GDI handle)
        14,         # CF_ENHMETAFILE (handle)
        0x0080,     # CF_OWNERDISPLAY
    }
)


def _is_skippable_clipboard_format(fmt: int) -> bool:
    """Return True for GDI/DSP/private/owner-display handle formats unsafe to raw-copy."""
    if fmt in _SKIP_RAW_FORMATS:
        return True
    # CF_DSPTEXT..CF_DSPENHMETAFILE (0x0081..0x008E), CF_PRIVATE* (0x0200..0x02FF), CF_GDIOBJ* (0x0300..0x03FF)
    return (0x0081 <= fmt <= 0x008E) or (0x0200 <= fmt <= 0x03FF)


_PRIVACY_CLIPBOARD_FORMATS: Final[tuple[tuple[str, bytes], ...]] = (
    ("ExcludeClipboardContentFromMonitorProcessing", b"\x01\x00\x00\x00"),
    ("CanIncludeInClipboardHistory", b"\x00\x00\x00\x00"),
    ("CanUploadToCloudClipboard", b"\x00\x00\x00\x00"),
)


def _mark_clipboard_private() -> None:
    """
    Tag the currently open Windows clipboard so transient refine/paste/restore payloads are
    excluded from Win+V Clipboard History and Microsoft Cloud Clipboard Sync.
    Caller must already hold `OpenClipboard()`.
    """
    if not IS_WINDOWS:
        return
    for fmt_name, payload in _PRIVACY_CLIPBOARD_FORMATS:
        with contextlib.suppress(Exception):
            fmt_id = win32clipboard.RegisterClipboardFormat(fmt_name)
            if fmt_id:
                win32clipboard.SetClipboardData(fmt_id, payload)

if IS_WINDOWS:
    import win32clipboard
    import win32gui
    import win32process


@dataclass
class ClipboardBackup:
    """Stores backed-up clipboard formats so user data is never lost after auto-paste."""

    formats: dict[int, Any] = field(default_factory=dict)
    text_only: bool = False
    seq_at_backup: int | None = None
    seq_after_paste: int | None = None
    backup_ok: bool = True


_restore_timer_lock = threading.Lock()
_pending_restore_timer: threading.Timer | None = None
_pending_restore_backup: ClipboardBackup | None = None


def build_hdrop_bytes(paths: tuple[str, ...] | list[str]) -> bytes:
    """Serialize file paths into a Win32 `DROPFILES` (UTF-16LE) payload for `CF_HDROP`."""
    # struct DROPFILES { DWORD pFiles; POINT pt; BOOL fNC; BOOL fWide; } = 20 bytes
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    body = ("\0".join(str(p) for p in paths) + "\0\0").encode("utf-16-le")
    return header + body


def cancel_pending_clipboard_restore() -> ClipboardBackup | None:
    """
    Cancel any in-flight delayed clipboard-restore timer and return its `ClipboardBackup`
    (if one was still pending) so back-to-back triggers never race or overwrite each other.
    """
    global _pending_restore_timer, _pending_restore_backup
    with _restore_timer_lock:
        timer = _pending_restore_timer
        backup = _pending_restore_backup
        _pending_restore_timer = None
        _pending_restore_backup = None
    if timer is not None:
        timer.cancel()
    return backup


def schedule_clipboard_restore(
    backup: ClipboardBackup,
    delay_s: float,
    *,
    name: str = "clipboard-restore",
    restore_fn: Callable[[ClipboardBackup], bool] | None = None,
) -> threading.Timer:
    """
    Schedule delayed clipboard restoration, cancelling any previously pending restore timer first.
    """
    global _pending_restore_timer, _pending_restore_backup
    fn = restore_fn or restore_clipboard
    timer_ref: list[threading.Timer | None] = [None]

    def _run() -> None:
        global _pending_restore_timer, _pending_restore_backup
        with _restore_timer_lock:
            if _pending_restore_timer is not timer_ref[0]:
                # Superseded or cancelled by a newer trigger
                return
            _pending_restore_timer = None
            _pending_restore_backup = None
        fn(backup)

    timer = threading.Timer(delay_s, _run)
    timer.daemon = True
    timer.name = name
    timer_ref[0] = timer

    with _restore_timer_lock:
        prev = _pending_restore_timer
        _pending_restore_timer = timer
        _pending_restore_backup = backup
    if prev is not None:
        prev.cancel()

    timer.start()
    return timer


@lru_cache(maxsize=1)
def _get_user32() -> Any:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    return user32


@lru_cache(maxsize=1)
def _get_kernel32() -> Any:
    from ctypes import wintypes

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
    return kernel32


@lru_cache(maxsize=1)
def _get_advapi32() -> Any:
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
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
    return advapi32


@lru_cache(maxsize=1)
def _get_shell32() -> Any:
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.IsUserAnAdmin.argtypes = []
    shell32.IsUserAnAdmin.restype = wintypes.BOOL
    return shell32


def get_clipboard_sequence_number() -> int:
    """Return Win32 `GetClipboardSequenceNumber()` (increments on every clipboard change)."""
    if not IS_WINDOWS:
        return 0
    return int(_get_user32().GetClipboardSequenceNumber())


def query_process_name_win32(pid: int) -> str | None:
    """Fallback process-name lookup via `QueryFullProcessImageNameW` when `psutil` raises AccessDenied."""
    if not IS_WINDOWS or pid <= 0:
        return None
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = _get_kernel32()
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


def is_process_elevated(pid: int) -> bool:
    """Return True if target PID is running elevated and we cannot access/inject into it."""
    if not IS_WINDOWS or pid <= 0:
        return False
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TOKEN_ELEVATION = 20
    ERROR_ACCESS_DENIED = 5

    kernel32 = _get_kernel32()
    advapi32 = _get_advapi32()

    ctypes.set_last_error(0)
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        # Only treat ACCESS_DENIED as elevated; exited PIDs return ERROR_INVALID_PARAMETER (87).
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED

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
        return bool(_get_shell32().IsUserAnAdmin())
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
            import psutil

            proc_name = psutil.Process(pid).name()
        except Exception:
            fallback_name = query_process_name_win32(pid)
            if fallback_name:
                proc_name = fallback_name

    try:
        target_elevated = is_process_elevated(pid) and not is_current_process_elevated()
    except Exception:
        target_elevated = False
    return hwnd, proc_name, target_elevated


def open_clipboard_with_retry(retries: int = 10, delay_ms: int = 5) -> bool:
    """Retry `OpenClipboard` up to `retries` times with `delay_ms` sleep."""
    if not IS_WINDOWS:
        return False
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            return True
        except Exception:
            time.sleep(delay_ms / 1000.0)
    return False


def _get_privacy_format_ids() -> set[int]:
    ids: set[int] = set()
    for fmt_name, _ in _PRIVACY_CLIPBOARD_FORMATS:
        with contextlib.suppress(Exception):
            fid = win32clipboard.RegisterClipboardFormat(fmt_name)
            if fid:
                ids.add(int(fid))
    return ids


def _read_clipboard_payload(fmt: int) -> tuple[str | bytes, int] | None:
    """Read one clipboard format payload and return `(payload, byte_size)` or `None` if unsupported."""
    try:
        data = win32clipboard.GetClipboardData(fmt)
    except Exception as exc:
        logger.debug("Skipping unreadable clipboard format %s: %s", fmt, exc)
        return None
    if fmt == CF_HDROP and isinstance(data, (tuple, list)):
        if not data:
            return None
        payload: str | bytes = build_hdrop_bytes(data)
    elif isinstance(data, (str, bytes)):
        payload = data
    else:
        return None
    item_size = len(payload.encode("utf-16-le")) if isinstance(payload, str) else len(payload)
    return payload, item_size


def backup_clipboard(mode: str = "all") -> ClipboardBackup:
    """Back up current clipboard contents before sending copy/paste shortcuts."""
    backup = ClipboardBackup(
        text_only=(mode == "text_only"),
        seq_at_backup=get_clipboard_sequence_number(),
        backup_ok=True,
    )
    if not IS_WINDOWS:
        return backup

    if not open_clipboard_with_retry():
        backup.backup_ok = False
        return backup

    try:
        if mode == "text_only":
            if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
                item = _read_clipboard_payload(CF_UNICODETEXT)
                if item is not None and isinstance(item[0], str) and item[1] <= MAX_CLIPBOARD_BACKUP_BYTES:
                    backup.formats[CF_UNICODETEXT] = item[0]
            return backup

        privacy_fmt_ids = _get_privacy_format_ids()
        fmt = 0
        saw_bitmap = False
        total_bytes = 0
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if fmt == 0:
                break
            if fmt == CF_BITMAP:
                saw_bitmap = True
                continue
            if _is_skippable_clipboard_format(fmt) or fmt in privacy_fmt_ids:
                continue
            item = _read_clipboard_payload(fmt)
            if item is None:
                continue
            payload, item_size = item
            if total_bytes + item_size > MAX_CLIPBOARD_BACKUP_BYTES:
                logger.debug(
                    "Skipping clipboard format %s (%d bytes) to stay within %d-byte backup cap.",
                    fmt,
                    item_size,
                    MAX_CLIPBOARD_BACKUP_BYTES,
                )
                continue
            backup.formats[fmt] = payload
            total_bytes += item_size

        # If only CF_BITMAP was present (no CF_DIB/CF_DIBV5), ask Windows to synthesize
        # portable CF_DIB bytes so screenshots survive a paste without leaking GDI handles.
        if saw_bitmap and CF_DIB not in backup.formats and CF_DIBV5 not in backup.formats:
            dib_item = _read_clipboard_payload(CF_DIB)
            if dib_item is not None and isinstance(dib_item[0], bytes) and dib_item[0]:
                if total_bytes + dib_item[1] <= MAX_CLIPBOARD_BACKUP_BYTES:
                    backup.formats[CF_DIB] = dib_item[0]
                else:
                    logger.debug("Skipping synthesized CF_DIB (%d bytes) due to backup cap.", dib_item[1])
    finally:
        with contextlib.suppress(Exception):
            win32clipboard.CloseClipboard()

    return backup


def restore_clipboard(backup: ClipboardBackup) -> bool:
    """
    Restore backed-up clipboard formats.
    Skips restore if backup itself failed (`backup.backup_ok` is False) so we never wipe
    the user's clipboard with `EmptyClipboard()`, or if the user copied new data since paste.
    Re-verifies the clipboard sequence number after acquiring `OpenClipboard()` to prevent
    a TOCTOU race with concurrent user copies.
    """
    if not backup.backup_ok:
        logger.debug("Skipping clipboard restore because initial clipboard backup failed.")
        return False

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

    if not open_clipboard_with_retry():
        return False

    try:
        # Re-check sequence number while holding the clipboard lock to prevent TOCTOU wipes.
        if backup.seq_after_paste is not None:
            if get_clipboard_sequence_number() != backup.seq_after_paste:
                logger.debug("Skipping clipboard restore after OpenClipboard: sequence changed.")
                return False
        elif (
            backup.seq_at_backup is not None
            and get_clipboard_sequence_number() == backup.seq_at_backup
        ):
            return True

        win32clipboard.EmptyClipboard()
        for fmt, data in backup.formats.items():
            try:
                if fmt == CF_UNICODETEXT and isinstance(data, str):
                    win32clipboard.SetClipboardData(CF_UNICODETEXT, data)
                elif fmt == CF_HDROP and isinstance(data, (tuple, list)):
                    win32clipboard.SetClipboardData(CF_HDROP, build_hdrop_bytes(data))
                elif isinstance(data, (bytes, str)):
                    win32clipboard.SetClipboardData(fmt, data)
            except Exception as exc:
                logger.debug("Could not restore clipboard format %s: %s", fmt, exc)
        _mark_clipboard_private()
        return True
    finally:
        with contextlib.suppress(Exception):
            win32clipboard.CloseClipboard()


def read_clipboard_unicode_text() -> str:
    """Read `CF_UNICODETEXT` from the Windows clipboard."""
    if not IS_WINDOWS:
        return ""
    if not open_clipboard_with_retry():
        return ""
    try:
        if win32clipboard.IsClipboardFormatAvailable(CF_UNICODETEXT):
            data = win32clipboard.GetClipboardData(CF_UNICODETEXT)
            return data if isinstance(data, str) else ""
        return ""
    except Exception:
        return ""
    finally:
        with contextlib.suppress(Exception):
            win32clipboard.CloseClipboard()


def write_clipboard_unicode_text(text: str) -> bool:
    """
    Write `CF_UNICODETEXT` to the clipboard, normalizing `\\n` to `\\r\\n` on Windows,
    and tag the entry to stay out of Windows Clipboard History and Cloud Clipboard Sync.
    """
    if not IS_WINDOWS:
        return True
    win_text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if not open_clipboard_with_retry():
        return False
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(CF_UNICODETEXT, win_text)
        _mark_clipboard_private()
        return True
    except Exception as exc:
        logger.error("Failed to write CF_UNICODETEXT to clipboard: %s", exc)
        return False
    finally:
        with contextlib.suppress(Exception):
            win32clipboard.CloseClipboard()
