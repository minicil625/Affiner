"""
Non-activating floating recording & status pill (`tkinter` + Win32 `WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`)
per Task 5.3. Delegates to `promptcore.desktop.overlay`.
"""

from __future__ import annotations

from promptcore.desktop.overlay import (
    GWL_EXSTYLE,
    IS_WINDOWS,
    MONITOR_DEFAULTTONEAREST,
    SW_HIDE,
    SW_SHOWNOACTIVATE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    _render_level_bar,
    get_monitor_work_area,
)
from promptcore.desktop.overlay import StatusOverlay as _BaseStatusOverlay


class StatusOverlay(_BaseStatusOverlay):
    """VoicePrompt AI bottom-center recording and status pill."""

    def __init__(self, enabled: bool = True) -> None:
        super().__init__(
            enabled=enabled,
            use_caret=False,
            progress_auto_hide_ms=8000,
            thread_name="voice-status-overlay",
        )


__all__ = [
    "GWL_EXSTYLE",
    "IS_WINDOWS",
    "MONITOR_DEFAULTTONEAREST",
    "SW_HIDE",
    "SW_SHOWNOACTIVATE",
    "WS_EX_LAYERED",
    "WS_EX_NOACTIVATE",
    "WS_EX_TOOLWINDOW",
    "WS_EX_TOPMOST",
    "WS_EX_TRANSPARENT",
    "StatusOverlay",
    "_render_level_bar",
    "get_monitor_work_area",
]
