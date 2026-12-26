"""
Non-activating floating recording & status pill (`tkinter` + Win32 `WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`)
per Task 5.3.
- Never steals keyboard focus from the target application.
- Displays a live microphone level meter while recording, plus delayed (> 150 ms) processing
  states ("Transcribing (Groq)…", "Cleaning…", "Improving…", "Structuring JSON…") and brief toasts.
- Uses Win32 `MonitorFromPoint` / `GetMonitorInfoW` for multi-monitor bottom-center placement.
- Provides `run_on_ui_thread()` so tray dialogs use the single Tkinter UI thread.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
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

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]


def get_monitor_work_area(point: tuple[int, int] | None = None) -> tuple[int, int, int, int] | None:
    """
    Return `(left, top, right, bottom)` work area of the active monitor containing the cursor.
    """
    if not IS_WINDOWS:
        return None
    try:
        user32 = ctypes.windll.user32
        if point is not None:
            pt = wintypes.POINT(point[0], point[1])
        else:
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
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


def _render_level_bar(level: float, slots: int = 8) -> str:
    """Format a compact 8-bar unicode audio level meter for the recording pill."""
    clamped = max(0.0, min(1.0, level))
    filled = int(round(clamped * slots))
    return "▮" * filled + "▯" * (slots - filled)


@dataclass
class _OverlayCommand:
    kind: str  # "show_recording" | "update_level" | "show_progress" | "show_toast" | "hide" | "run_callback" | "quit"
    text: str = ""
    level: float = 0.0
    delay_ms: int = 0
    duration_ms: int = 1200
    accent_color: str = "#f59e0b"
    callback: Callable[[Any], None] | None = None


class StatusOverlay:
    """
    Thread-safe controller for the non-activating recording/status pill and shared Tkinter UI thread.
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._cmd_queue: queue.Queue[_OverlayCommand] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._ui_loop, daemon=True, name="voice-status-overlay")
        self._thread.start()

    def stop(self) -> None:
        self._cmd_queue.put(_OverlayCommand(kind="quit"))

    def run_on_ui_thread(self, callback: Callable[[Any], None]) -> bool:
        """Schedule `callback(tk_root)` on the single Tkinter thread."""
        if self._thread is not None and self._thread.is_alive():
            self._cmd_queue.put(_OverlayCommand(kind="run_callback", callback=callback))
            return True
        return False

    def show_recording(self, mode_label: str = "Listening…") -> None:
        """Show the red recording pill with a live microphone level meter immediately."""
        if not self.enabled:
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
        if not self.enabled:
            return
        self._cmd_queue.put(_OverlayCommand(kind="update_level", level=level))

    def show_progress(self, text: str, delay_ms: int = 150) -> None:
        """Show an in-progress pill only if `hide()` hasn't been called within `delay_ms` (Task 5.3)."""
        if not self.enabled:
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
        if not self.enabled:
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
        if not self.enabled:
            return
        self._cmd_queue.put(_OverlayCommand(kind="hide"))

    def hide_progress(self) -> None:
        """Hide recording/progress pills without cancelling active status or error toasts."""
        if not self.enabled:
            return
        self._cmd_queue.put(_OverlayCommand(kind="hide_progress"))

    def _ui_loop(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:
            logger.debug("Tkinter unavailable for overlay: %s", exc)
            return

        try:
            root = tk.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.attributes("-alpha", 0.92)
            root.configure(bg="#18181b")

            frame = tk.Frame(
                root,
                bg="#18181b",
                padx=12,
                pady=6,
                highlightthickness=1,
                highlightbackground="#3f3f46",
            )
            frame.pack(fill="both", expand=True)

            dot_label = tk.Label(frame, text="●", fg="#f59e0b", bg="#18181b", font=("Segoe UI", 9, "bold"))
            dot_label.pack(side="left", padx=(0, 6))

            msg_label = tk.Label(frame, text="", fg="#f4f4f5", bg="#18181b", font=("Segoe UI", 9))
            msg_label.pack(side="left")

            root.update_idletasks()
            hwnd = int(root.winfo_id())

            if IS_WINDOWS and hwnd:
                user32 = ctypes.windll.user32
                parent_hwnd = user32.GetParent(hwnd) or hwnd
                ex_style = user32.GetWindowLongW(parent_hwnd, GWL_EXSTYLE)
                new_style = (
                    ex_style
                    | WS_EX_NOACTIVATE
                    | WS_EX_TRANSPARENT
                    | WS_EX_TOOLWINDOW
                    | WS_EX_TOPMOST
                    | WS_EX_LAYERED
                )
                user32.SetWindowLongW(parent_hwnd, GWL_EXSTYLE, new_style)
            else:
                parent_hwnd = hwnd

            pending_after_id: str | None = None
            recording_base_text: str = ""
            is_showing_recording: bool = False
            is_showing_toast: bool = False

            def _cancel_pending() -> None:
                nonlocal pending_after_id
                if pending_after_id is not None:
                    try:
                        root.after_cancel(pending_after_id)
                    except Exception:
                        pass
                    pending_after_id = None

            def _hide_window() -> None:
                nonlocal is_showing_recording, is_showing_toast
                is_showing_recording = False
                is_showing_toast = False
                _cancel_pending()
                if IS_WINDOWS and parent_hwnd:
                    ctypes.windll.user32.ShowWindow(parent_hwnd, SW_HIDE)
                else:
                    root.withdraw()

            def _display_now(text: str, accent: str, auto_hide_ms: int | None = None) -> None:
                nonlocal pending_after_id
                dot_label.configure(fg=accent)
                msg_label.configure(text=text)
                root.update_idletasks()
                w = root.winfo_reqwidth()
                h = root.winfo_reqheight()

                mon_rect = get_monitor_work_area()
                if mon_rect is not None:
                    m_left, _m_top, m_right, m_bottom = mon_rect
                else:
                    m_left = 0
                    m_right = root.winfo_screenwidth()
                    m_bottom = root.winfo_screenheight()

                x = m_left + (m_right - m_left - w) // 2
                y = m_bottom - h - 72

                root.geometry(f"{w}x{h}+{x}+{y}")
                if IS_WINDOWS and parent_hwnd:
                    ctypes.windll.user32.ShowWindow(parent_hwnd, SW_SHOWNOACTIVATE)
                else:
                    root.deiconify()

                if auto_hide_ms is not None:
                    pending_after_id = root.after(auto_hide_ms, _hide_window)

            def _poll_queue() -> None:
                nonlocal pending_after_id, recording_base_text, is_showing_recording, is_showing_toast
                try:
                    while True:
                        cmd = self._cmd_queue.get_nowait()
                        if cmd.kind == "quit":
                            root.destroy()
                            return
                        if cmd.kind == "hide":
                            _hide_window()
                        elif cmd.kind == "hide_progress":
                            if not is_showing_toast:
                                _hide_window()
                        elif cmd.kind == "show_recording":
                            _cancel_pending()
                            is_showing_recording = True
                            is_showing_toast = False
                            recording_base_text = cmd.text or "Listening"
                            bar = _render_level_bar(cmd.level)
                            _display_now(f"{recording_base_text}  {bar}", cmd.accent_color, auto_hide_ms=None)
                        elif cmd.kind == "update_level":
                            if is_showing_recording:
                                bar = _render_level_bar(cmd.level)
                                msg_label.configure(text=f"{recording_base_text}  {bar}")
                        elif cmd.kind == "show_progress":
                            is_showing_recording = False
                            is_showing_toast = False
                            _cancel_pending()
                            if cmd.delay_ms > 0:
                                pending_after_id = root.after(
                                    cmd.delay_ms,
                                    lambda t=cmd.text, c=cmd.accent_color: _display_now(t, c, auto_hide_ms=8000),
                                )
                            else:
                                _display_now(cmd.text, cmd.accent_color, auto_hide_ms=8000)
                        elif cmd.kind == "show_toast":
                            is_showing_recording = False
                            is_showing_toast = True
                            _cancel_pending()
                            _display_now(cmd.text, cmd.accent_color, auto_hide_ms=cmd.duration_ms)
                        elif cmd.kind == "run_callback" and cmd.callback is not None:
                            try:
                                cmd.callback(root)
                            except Exception as cb_exc:
                                logger.warning("UI thread callback failed: %s", cb_exc)
                except queue.Empty:
                    pass
                root.after(25, _poll_queue)

            root.after(25, _poll_queue)
            root.mainloop()
        except Exception as exc:
            logger.debug("Overlay UI loop exited: %s", exc)
