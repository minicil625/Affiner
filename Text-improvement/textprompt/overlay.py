"""
Non-activating floating status pill (`tkinter` + Win32 `WS_EX_NOACTIVATE | WS_EX_TRANSPARENT`)
per Task 5.3. Delegates to `promptcore.desktop.overlay` with caret placement enabled.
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
    get_caret_screen_position,
    get_monitor_work_area,
)
from promptcore.desktop.overlay import StatusOverlay as _BaseStatusOverlay


class StatusOverlay(_BaseStatusOverlay):
    """TextPrompt AI status pill positioned near the active caret or monitor bottom-center."""

    def __init__(self, enabled: bool = True) -> None:
        super().__init__(
            enabled=enabled,
            use_caret=True,
            progress_auto_hide_ms=6000,
            thread_name="status-overlay",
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
    "get_caret_screen_position",
    "get_monitor_work_area",
]