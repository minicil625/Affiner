"""
Shared system tray primitives (`draw_badge_icon`, `BaseTrayApp`) for TextPrompt AI
and VoicePrompt AI. Encapsulates thread-safe icon lifecycle, flash-back timers,
OS file launching, and background UI callback dispatch.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

from PIL import Image, ImageDraw

from promptcore.desktop.dialogs import open_file_in_os

logger = logging.getLogger(__name__)

StateT = TypeVar("StateT", bound=str)
BadgeMonogram = Literal["A", "T", "V", "X"]

_SHORTCUT_TOKEN_DISPLAY: dict[str, str] = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "cmd": "Win",
    "super": "Win",
    "space": "Space",
    "esc": "Esc",
    "escape": "Esc",
    "enter": "Enter",
    "return": "Enter",
    "tab": "Tab",
    "right_ctrl": "Right Ctrl",
    "rctrl": "Right Ctrl",
    "mouse_x1": "Mouse X1",
}


def format_shortcut_label(shortcut: str) -> str:
    """Format a config shortcut string (e.g. `'ctrl+alt+shift+r'`) as `'Ctrl+Alt+Shift+R'`."""
    raw = shortcut.strip()
    if not raw:
        return ""
    parts: list[str] = []
    for token in raw.split("+"):
        part = token.strip()
        if not part:
            continue
        low = part.lower()
        if low in _SHORTCUT_TOKEN_DISPLAY:
            parts.append(_SHORTCUT_TOKEN_DISPLAY[low])
        elif len(part) == 1 or (low.startswith("f") and low[1:].isdigit()):
            parts.append(part.upper())
        else:
            parts.append(part.replace("_", " ").title())
    return "+".join(parts)


def format_menu_shortcut_caption(base_label: str, shortcut: str) -> str:
    """Append a formatted `(Shortcut)` suffix to `base_label` when `shortcut` is non-empty."""
    formatted = format_shortcut_label(shortcut)
    return f"{base_label} ({formatted})" if formatted else base_label


def draw_badge_icon(
    fill_hex: str,
    border_hex: str,
    *,
    monogram: BadgeMonogram = "A",
    size: int = 64,
    border_width: int = 3,
    x_mark: bool = False,
) -> Image.Image:
    """
    Render a crisp rounded square badge icon with an `'A'`, `'T'`, `'V'`, or `'X'` monogram.
    Setting `x_mark=True` draws an `'X'` mark regardless of `monogram` (used for error states).
    """
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = 4
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=14,
        fill=fill_hex,
        outline=border_hex,
        width=border_width,
    )

    symbol: BadgeMonogram = "X" if x_mark else monogram
    if symbol == "A":
        cx = size // 2
        top_y = int(size * 0.24)
        bot_y = int(size * 0.75)
        left_x = int(size * 0.27)
        right_x = int(size * 0.73)
        bar_y = int(size * 0.57)
        stroke = max(2, round(size * 0.095))
        draw.line([(left_x, bot_y), (cx, top_y)], fill="#ffffff", width=stroke)
        draw.line([(right_x, bot_y), (cx, top_y)], fill="#ffffff", width=stroke)
        draw.line([(int(size * 0.36), bar_y), (int(size * 0.64), bar_y)], fill="#ffffff", width=max(2, stroke - 1))
    elif symbol == "T":
        bar_w = int(size * 0.46)
        bar_h = int(size * 0.11)
        stem_w = int(size * 0.13)
        stem_h = int(size * 0.48)
        cx = size // 2
        top_y = int(size * 0.26)
        draw.rectangle([cx - bar_w // 2, top_y, cx + bar_w // 2, top_y + bar_h], fill="#ffffff")
        draw.rectangle([cx - stem_w // 2, top_y, cx + stem_w // 2, top_y + stem_h], fill="#ffffff")
    elif symbol == "V":
        cx = size // 2
        top_y = int(size * 0.25)
        bot_y = int(size * 0.74)
        left_x = int(size * 0.28)
        right_x = int(size * 0.72)
        stroke = max(2, round(size * 0.095))
        draw.line([(left_x, top_y), (cx, bot_y)], fill="#ffffff", width=stroke)
        draw.line([(right_x, top_y), (cx, bot_y)], fill="#ffffff", width=stroke)
    else:  # "X"
        margin = int(size * 0.28)
        far = size - margin
        stroke = max(2, round(size * 0.095))
        draw.line([(margin, margin), (far, far)], fill="#ffffff", width=stroke)
        draw.line([(far, margin), (margin, far)], fill="#ffffff", width=stroke)

    return img


class BaseTrayApp(ABC, Generic[StateT]):
    """
    Thread-safe base class for `pystray` system tray controllers.
    Manages icon startup/shutdown without `_icon` lock races and coordinates
    cancellable flash-back state timers.
    """

    def __init__(
        self,
        *,
        icon_name: str,
        icon_title: str,
        get_idle_state: Callable[[], StateT],
        ui_runner: Callable[[Callable[[Any], None]], bool] | None = None,
    ) -> None:
        self._icon_name = icon_name
        self._icon_title = icon_title
        self.get_idle_state = get_idle_state
        self.ui_runner = ui_runner

        self._icon: Any = None
        self._state: StateT = self.get_idle_state()
        self._state_lock = threading.Lock()
        self._flash_timer: threading.Timer | None = None
        self._thread: threading.Thread | None = None
        self._stopped: bool = False

    @abstractmethod
    def _create_icon_image(self, state: StateT) -> Image.Image:
        """Return a Pillow RGBA image representing `state`."""

    @abstractmethod
    def _build_menu(self) -> Any:
        """Build and return the `pystray.Menu` instance for this tray app."""

    @staticmethod
    def _open_path(path: Path) -> None:
        open_file_in_os(path)

    def _run_on_ui_or_thread(
        self,
        callback: Callable[[Any], None],
        *,
        thread_name: str = "tray-ui-task",
    ) -> None:
        """Dispatch a Tkinter UI callback onto `ui_runner`, falling back to a daemon thread if unavailable."""
        if self.ui_runner and self.ui_runner(callback):
            return
        threading.Thread(target=callback, daemon=True, name=thread_name).start()

    @staticmethod
    def _run_in_background(fn: Callable[[], None], *, thread_name: str = "tray-bg-task") -> None:
        """Run a potentially blocking callback off the Tkinter UI / tray thread."""
        def _target() -> None:
            try:
                fn()
            except Exception as exc:
                logger.warning("Background tray callback (%s) failed: %s", thread_name, exc)

        threading.Thread(target=_target, daemon=True, name=thread_name).start()

    def set_state(self, state: StateT, flash_back_ms: int | None = None) -> None:
        with self._state_lock:
            if self._flash_timer is not None:
                self._flash_timer.cancel()
                self._flash_timer = None
            self._state = state
            icon = self._icon
            if flash_back_ms is not None and not self._stopped:
                timer_ref: list[threading.Timer | None] = [None]

                def _revert(expected_state: StateT = state) -> None:
                    with self._state_lock:
                        if (
                            self._stopped
                            or self._flash_timer is not timer_ref[0]
                            or self._state != expected_state
                        ):
                            return
                        self._flash_timer = None
                        next_state = self.get_idle_state()
                        self._state = next_state
                        cur_icon = self._icon
                    if cur_icon is not None:
                        with contextlib.suppress(Exception):
                            cur_icon.icon = self._create_icon_image(next_state)

                t = threading.Timer(flash_back_ms / 1000.0, _revert)
                t.daemon = True
                timer_ref[0] = t
                self._flash_timer = t
                t.start()
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.icon = self._create_icon_image(state)

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped = False

        def _run_tray() -> None:
            icon: Any = None
            try:
                import pystray

                with self._state_lock:
                    if self._stopped:
                        return
                    state_snapshot = self._state

                icon = pystray.Icon(
                    self._icon_name,
                    self._create_icon_image(state_snapshot),
                    self._icon_title,
                    menu=self._build_menu(),
                )
                with self._state_lock:
                    if self._stopped:
                        with contextlib.suppress(Exception):
                            icon.stop()
                        return
                    self._icon = icon
                    latest_state = self._state
                if latest_state != state_snapshot:
                    with contextlib.suppress(Exception):
                        icon.icon = self._create_icon_image(latest_state)
                icon.run()
            except Exception as exc:
                logger.warning("System tray exited or unavailable: %s", exc)
            finally:
                with self._state_lock:
                    if self._icon is icon:
                        self._icon = None

        with self._state_lock:
            if self._stopped:
                return
            self._thread = threading.Thread(target=_run_tray, daemon=True, name="pystray-thread")
            self._thread.start()

    def stop(self) -> None:
        with self._state_lock:
            self._stopped = True
            if self._flash_timer is not None:
                self._flash_timer.cancel()
                self._flash_timer = None
            icon = self._icon
            self._icon = None
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.stop()


__all__ = [
    "BadgeMonogram",
    "BaseTrayApp",
    "draw_badge_icon",
    "format_menu_shortcut_caption",
    "format_shortcut_label",
]
