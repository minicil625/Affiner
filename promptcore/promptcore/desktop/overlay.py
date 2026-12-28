"""
Shared non-activating floating status & recording pill (`tkinter` + Win32
`WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`) with 64-bit safe ctypes prototypes,
multi-monitor negative-coordinate caret support, and toast-preserving `hide_progress()`.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import queue
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"

GWL_EXSTYLE: Final[int] = -20
WS_EX_LAYERED: Final[int] = 0x00080000
WS_EX_TRANSPARENT: Final[int] = 0x00000020
WS_EX_TOOLWINDOW: Final[int] = 0x00000080
WS_EX_TOPMOST: Final[int] = 0x00000008
WS_EX_NOACTIVATE: Final[int] = 0x08000000
SW_SHOWNOACTIVATE: Final[int] = 4
SW_HIDE: Final[int] = 0
MONITOR_DEFAULTTONEAREST: Final[int] = 2


if IS_WINDOWS:
    from ctypes import wintypes

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]


@lru_cache(maxsize=1)
def _get_user32() -> Any:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
    user32.GetGUIThreadInfo.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    return user32


def get_monitor_work_area(point: tuple[int, int] | None = None) -> tuple[int, int, int, int] | None:
    """
    Return `(left, top, right, bottom)` work area of the monitor containing `point`
    (or the current cursor position if `point` is None) using 64-bit safe `HMONITOR` prototypes.
    """
    if not IS_WINDOWS:
        return None
    try:
        user32 = _get_user32()
        if point is not None:
            pt = wintypes.POINT(point[0], point[1])
        else:
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return None
        hmon = user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        r = mi.rcWork
        return int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:
        return None


def get_caret_screen_position() -> tuple[int, int] | None:
    """
    Return `(x, y)` screen coordinates of the active caret via `GetGUIThreadInfo`.
    Preserves negative coordinates for monitors positioned left of or above the primary monitor.
    """
    if not IS_WINDOWS:
        return None
    try:
        user32 = _get_user32()
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(GUITHREADINFO)
        if not user32.GetGUIThreadInfo(0, ctypes.byref(info)):
            return None
        rc = info.rcCaret
        if not info.hwndCaret or (rc.left == 0 and rc.top == 0 and rc.right == 0 and rc.bottom == 0):
            return None
        pt = wintypes.POINT(rc.left, rc.bottom)
        if not user32.ClientToScreen(info.hwndCaret, ctypes.byref(pt)):
            return None
        return int(pt.x), int(pt.y)
    except Exception:
        return None


def _render_level_bar(level: float, slots: int = 8) -> str:
    """Format a compact 8-bar unicode audio level meter for the recording pill."""
    clamped = max(0.0, min(1.0, level))
    filled = round(clamped * slots)
    return "▮" * filled + "▯" * (slots - filled)


def _apply_win32_overlay_styles(hwnd: int) -> tuple[Any, int]:
    """Apply `WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW` and return `(user32, parent_hwnd)`."""
    if not IS_WINDOWS or not hwnd:
        return None, hwnd
    user32 = _get_user32()
    parent_hwnd = int(user32.GetParent(hwnd) or hwnd)
    ex_style = int(user32.GetWindowLongW(parent_hwnd, GWL_EXSTYLE))
    new_style = (
        ex_style
        | WS_EX_NOACTIVATE
        | WS_EX_TRANSPARENT
        | WS_EX_TOOLWINDOW
        | WS_EX_TOPMOST
        | WS_EX_LAYERED
    )
    user32.SetWindowLongW(parent_hwnd, GWL_EXSTYLE, new_style)
    return user32, parent_hwnd


def _compute_pill_geometry(
    width: int,
    height: int,
    screen_width: int,
    screen_height: int,
    *,
    use_caret: bool,
) -> tuple[int, int]:
    """Compute `(x, y)` coordinates for the floating pill within the active monitor work area."""
    caret_pos = get_caret_screen_position() if use_caret else None
    mon_rect = get_monitor_work_area(caret_pos)
    if mon_rect is not None:
        m_left, m_top, m_right, m_bottom = mon_rect
    else:
        m_left, m_top = 0, 0
        m_right, m_bottom = screen_width, screen_height

    if caret_pos is not None:
        x = max(m_left + 16, min(m_right - width - 16, caret_pos[0]))
        y = max(m_top + 16, min(m_bottom - height - 48, caret_pos[1] + 12))
    else:
        x = m_left + (m_right - m_left - width) // 2
        y = m_bottom - height - 72
    return x, y


@dataclass
class _OverlayCommand:
    kind: str  # "show_recording" | "update_level" | "show_progress" | "show_toast" | "hide" | "hide_progress" | "run_callback" | "quit"
    text: str = ""
    level: float = 0.0
    delay_ms: int = 0
    duration_ms: int = 1200
    accent_color: str = "#f59e0b"
    callback: Callable[[Any], None] | None = None


class StatusOverlay:
    """
    Thread-safe controller for the non-activating status/recording pill and shared Tkinter UI thread.
    """

    def __init__(
        self,
        enabled: bool = True,
        *,
        use_caret: bool = False,
        progress_auto_hide_ms: int = 8000,
        thread_name: str = "status-overlay",
    ) -> None:
        self.enabled = enabled
        self.use_caret = use_caret
        self.progress_auto_hide_ms = progress_auto_hide_ms
        self._thread_name = thread_name
        self._cmd_queue: queue.Queue[_OverlayCommand] = queue.Queue()
        self._lifecycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._tk_available: bool = False
        self._stopped: bool = False

    def _can_enqueue(self) -> bool:
        if self._stopped:
            return False
        return not (self._ready.is_set() and not self._tk_available)

    def start(self, *, wait_ready: bool = False, timeout: float = 2.0) -> bool:
        with self._lifecycle_lock:
            self._stopped = False
            if self._thread is None or not self._thread.is_alive():
                self._ready.clear()
                self._tk_available = False
                self._thread = threading.Thread(target=self._ui_loop, daemon=True, name=self._thread_name)
                self._thread.start()
        if wait_ready:
            self._ready.wait(timeout=timeout)
        return self._tk_available

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stopped = True
            should_signal = self._thread is not None and self._thread.is_alive()
        if should_signal:
            self._cmd_queue.put(_OverlayCommand(kind="quit"))

    def run_on_ui_thread(self, callback: Callable[[Any], None]) -> bool:
        """Schedule `callback(tk_root)` on the single Tkinter thread."""
        with self._lifecycle_lock:
            if not self._can_enqueue():
                return False
            if self._thread is not None and self._thread.is_alive():
                self._cmd_queue.put(_OverlayCommand(kind="run_callback", callback=callback))
                return True
        return False

    def show_recording(self, mode_label: str = "Listening…") -> None:
        """Show the red recording pill with a live microphone level meter immediately."""
        if not self.enabled or not self._can_enqueue():
            return
        self._cmd_queue.put(
            _OverlayCommand(
                kind="show_recording",
                text=mode_label,
                level=0.1,
                accent_color="#ef4444",
            )
        )

    def update_level(self, level: float) -> None:
        """Update the live microphone level meter in the recording pill."""
        if not self.enabled or not self._can_enqueue():
            return
        if self._cmd_queue.qsize() >= 64:
            return
        self._cmd_queue.put(_OverlayCommand(kind="update_level", level=level))

    def show_progress(self, text: str, delay_ms: int = 150) -> None:
        """Show an in-progress pill only if `hide()`/`hide_progress()` hasn't been called within `delay_ms`."""
        if not self.enabled or not self._can_enqueue():
            return
        self._cmd_queue.put(
            _OverlayCommand(
                kind="show_progress",
                text=text,
                delay_ms=delay_ms,
                accent_color="#f59e0b",
            )
        )

    def show_toast(self, text: str, duration_ms: int = 1300, color: str = "#10b981") -> None:
        """Show a brief non-activating notification pill."""
        if not self.enabled or not self._can_enqueue():
            return
        self._cmd_queue.put(
            _OverlayCommand(
                kind="show_toast",
                text=text,
                duration_ms=duration_ms,
                accent_color=color,
            )
        )

    def hide(self) -> None:
        if not self._can_enqueue():
            return
        self._cmd_queue.put(_OverlayCommand(kind="hide"))

    def hide_progress(self) -> None:
        """Hide recording/progress pills without cancelling active status or error toasts."""
        if not self._can_enqueue():
            return
        self._cmd_queue.put(_OverlayCommand(kind="hide_progress"))

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            logger.debug("Tkinter unavailable for overlay: %s", exc)
            self._tk_available = False
            self._ready.set()
            return

        try:
            session = _OverlayWindowSession(
                tk_mod=tk,
                cmd_queue=self._cmd_queue,
                use_caret=self.use_caret,
                progress_auto_hide_ms=self.progress_auto_hide_ms,
            )
            self._tk_available = True
            self._ready.set()
            session.run()
        except Exception as exc:
            logger.debug("Overlay UI loop exited: %s", exc)
            if not self._ready.is_set():
                self._tk_available = False
                self._ready.set()


class _OverlayWindowSession:
    """Single-threaded Tkinter pill window controller owned by `StatusOverlay._ui_loop`."""

    def __init__(
        self,
        *,
        tk_mod: Any,
        cmd_queue: queue.Queue[_OverlayCommand],
        use_caret: bool,
        progress_auto_hide_ms: int,
    ) -> None:
        self._cmd_queue = cmd_queue
        self._use_caret = use_caret
        self._progress_auto_hide_ms = progress_auto_hide_ms

        root = tk_mod.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.92)
        root.configure(bg="#18181b")

        frame = tk_mod.Frame(
            root,
            bg="#18181b",
            padx=12,
            pady=6,
            highlightthickness=1,
            highlightbackground="#3f3f46",
        )
        frame.pack(fill="both", expand=True)

        self._dot_label = tk_mod.Label(
            frame, text="●", fg="#f59e0b", bg="#18181b", font=("Segoe UI", 9, "bold")
        )
        self._dot_label.pack(side="left", padx=(0, 6))
        self._msg_label = tk_mod.Label(frame, text="", fg="#f4f4f5", bg="#18181b", font=("Segoe UI", 9))
        self._msg_label.pack(side="left")

        root.update_idletasks()
        self._root = root
        self._user32, self._parent_hwnd = _apply_win32_overlay_styles(int(root.winfo_id()))
        self._pending_after_id: str | None = None
        self._recording_base_text: str = ""
        self._is_showing_recording: bool = False
        self._is_showing_toast: bool = False

    def run(self) -> None:
        self._root.after(25, self._poll_queue)
        self._root.mainloop()

    def _cancel_pending(self) -> None:
        if self._pending_after_id is not None:
            with contextlib.suppress(Exception):
                self._root.after_cancel(self._pending_after_id)
            self._pending_after_id = None

    def _hide_window(self) -> None:
        self._is_showing_recording = False
        self._is_showing_toast = False
        self._cancel_pending()
        if IS_WINDOWS and self._user32 is not None and self._parent_hwnd:
            self._user32.ShowWindow(self._parent_hwnd, SW_HIDE)
        else:
            self._root.withdraw()

    def _display_now(self, text: str, accent: str, auto_hide_ms: int | None = None) -> None:
        self._dot_label.configure(fg=accent)
        self._msg_label.configure(text=text)
        self._root.update_idletasks()
        w = self._root.winfo_reqwidth()
        h = self._root.winfo_reqheight()
        x, y = _compute_pill_geometry(
            w,
            h,
            self._root.winfo_screenwidth(),
            self._root.winfo_screenheight(),
            use_caret=self._use_caret,
        )
        self._root.geometry(f"{w}x{h}+{x}+{y}")
        if IS_WINDOWS and self._user32 is not None and self._parent_hwnd:
            self._user32.ShowWindow(self._parent_hwnd, SW_SHOWNOACTIVATE)
        else:
            self._root.deiconify()
        if auto_hide_ms is not None:
            self._pending_after_id = self._root.after(auto_hide_ms, self._hide_window)

    def _handle_show_recording(self, cmd: _OverlayCommand) -> None:
        self._cancel_pending()
        self._is_showing_recording = True
        self._is_showing_toast = False
        self._recording_base_text = cmd.text or "Listening"
        bar = _render_level_bar(cmd.level)
        self._display_now(f"{self._recording_base_text}  {bar}", cmd.accent_color, auto_hide_ms=None)

    def _handle_update_level(self, cmd: _OverlayCommand) -> None:
        if self._is_showing_recording:
            bar = _render_level_bar(cmd.level)
            self._msg_label.configure(text=f"{self._recording_base_text}  {bar}")

    def _handle_show_progress(self, cmd: _OverlayCommand) -> None:
        from functools import partial

        self._is_showing_recording = False
        self._is_showing_toast = False
        self._cancel_pending()
        if cmd.delay_ms > 0:
            self._pending_after_id = self._root.after(
                cmd.delay_ms,
                partial(
                    self._display_now,
                    cmd.text,
                    cmd.accent_color,
                    auto_hide_ms=self._progress_auto_hide_ms,
                ),
            )
        else:
            self._display_now(cmd.text, cmd.accent_color, auto_hide_ms=self._progress_auto_hide_ms)

    def _handle_show_toast(self, cmd: _OverlayCommand) -> None:
        self._is_showing_recording = False
        self._is_showing_toast = True
        self._cancel_pending()
        self._display_now(cmd.text, cmd.accent_color, auto_hide_ms=cmd.duration_ms)

    def _handle_run_callback(self, cmd: _OverlayCommand) -> None:
        if cmd.callback is None:
            return
        try:
            cmd.callback(self._root)
        except Exception as cb_exc:
            logger.warning("UI thread callback failed: %s", cb_exc)

    def _handle_command(self, cmd: _OverlayCommand) -> bool:
        """Handle one queued overlay command; return True if quitting."""
        if cmd.kind == "quit":
            self._root.destroy()
            return True
        if cmd.kind == "hide":
            self._hide_window()
        elif cmd.kind == "hide_progress":
            if not self._is_showing_toast:
                self._hide_window()
        else:
            handler = {
                "show_recording": self._handle_show_recording,
                "update_level": self._handle_update_level,
                "show_progress": self._handle_show_progress,
                "show_toast": self._handle_show_toast,
                "run_callback": self._handle_run_callback,
            }.get(cmd.kind)
            if handler is not None:
                handler(cmd)
        return False

    def _poll_queue(self) -> None:
        quitting = False
        try:
            while True:
                if self._handle_command(self._cmd_queue.get_nowait()):
                    quitting = True
                    return
        except queue.Empty:
            pass
        except Exception as poll_exc:
            logger.warning("Overlay poll error recovered: %s", poll_exc)
        finally:
            if not quitting:
                with contextlib.suppress(Exception):
                    self._root.after(25, self._poll_queue)
