"""
Shared runtime helpers: key-redacting log formatter, windowed-safe logging setup,
and 64-bit safe Win32 single-instance mutex locking.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

from promptcore.secrets import _redact_patterns, redact_key

IS_WINDOWS: Final[bool] = sys.platform == "win32"
ERROR_ALREADY_EXISTS: Final[int] = 183


class KeyRedactingFormatter(logging.Formatter):
    """Ensures no API key is ever written to disk logs (Task 6.2)."""

    _guard = threading.local()

    def format(self, record: logging.LogRecord) -> str:
        raw = super().format(record)
        if getattr(self._guard, "active", False):
            # Still scrub raw Bearer/provider-prefix tokens without re-entering keyring lookups
            return _redact_patterns(raw)
        self._guard.active = True
        try:
            return redact_key(raw)
        finally:
            self._guard.active = False


def setup_logging(
    appdata_dir: Path,
    log_filename: str,
    *,
    level: int = logging.INFO,
) -> Path:
    """
    Configure rotating file logging (and stdout console logging when a console is attached).
    Idempotent across repeated calls and safe under `pythonw.exe` / PyInstaller `console=False`
    where `sys.stdout` is `None`.
    """
    log_dir = appdata_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / log_filename
    resolved_target = str(log_file.resolve())

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    fmt = KeyRedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    has_file_handler = False
    has_console_handler = False
    for existing in root_logger.handlers:
        if isinstance(existing, RotatingFileHandler):
            try:
                if str(Path(existing.baseFilename).resolve()) == resolved_target:
                    has_file_handler = True
            except OSError:
                pass
        elif (
            isinstance(existing, logging.StreamHandler)
            and not isinstance(existing, logging.FileHandler)
            and getattr(existing, "stream", None) is sys.stdout
        ):
            has_console_handler = True

    if not has_file_handler:
        file_handler = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        file_handler.setFormatter(fmt)
        root_logger.addHandler(file_handler)

    if sys.stdout is not None and not has_console_handler:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(fmt)
        root_logger.addHandler(console_handler)

    return log_file


class SingleInstanceLock:
    """Acquires a named Win32 mutex with 64-bit safe ctypes prototypes and `use_last_error=True`."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        if not IS_WINDOWS:
            return True
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, self.name)
        last_err = ctypes.get_last_error()
        if not handle:
            # ERROR_ACCESS_DENIED (5) means an elevated sibling already owns this Global mutex.
            return last_err != 5
        if last_err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if IS_WINDOWS and self._handle:
            from ctypes import wintypes

            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            except OSError:
                pass
            self._handle = None
