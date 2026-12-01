"""
Push-to-Talk (`Ctrl+Win` hold / `right_ctrl` / `mouse_x1`) and global mode shortcuts
using Win32 `RegisterHotKey` + `pynput` (Task 1.6, Task 3.4).
- Push-to-Talk starts recording after the combo is held for 120 ms with no extra key.
- Pressing any other key (e.g. `Ctrl+Win+D` or `Ctrl+Win+Left`) cancels recording so
  Windows shortcuts continue working normally.
- Holding `Shift` while pressing PTT sets `one_shot_mode="structured_json"` for that utterance.
- Releasing `Ctrl+Win` sends a neutral mask key (`0xE8`) so the Start menu never opens.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from voiceprompt.config import HotkeysConfig
from voiceprompt.keys import (
    NAMED_VK_MAP,
    VK_CONTROL,
    VK_LCONTROL,
    VK_LSHIFT,
    VK_LWIN,
    VK_MENU,
    VK_RCONTROL,
    VK_RSHIFT,
    VK_RWIN,
    VK_SHIFT,
    is_key_pressed,
    parse_shortcut_vks,
    send_start_menu_mask_key,
)

logger = logging.getLogger(__name__)

IS_WINDOWS: Final[bool] = sys.platform == "win32"

MOD_ALT: Final[int] = 0x0001
MOD_CONTROL: Final[int] = 0x0002
MOD_SHIFT: Final[int] = 0x0004
MOD_WIN: Final[int] = 0x0008
MOD_NOREPEAT: Final[int] = 0x4000

WM_HOTKEY: Final[int] = 0x0312
WM_QUIT: Final[int] = 0x0012

PTT_HOLD_DELAY_S: Final[float] = 0.120  # 120 ms hold before recording starts (Task 1.6)


@dataclass(frozen=True)
class HotkeyEvent:
    action: str          # "ptt_start" | "ptt_stop" | "ptt_cancel" | "toggle" | "mode_1" | "mode_2" | "mode_3" | "cycle_mode" | "rerun_last"
    mode: str | None     # "clean_only" | "clean_plus_improved" | "structured_json" | None
    timestamp: float


def shortcut_to_win32_modifiers_and_vk(shortcut: str) -> tuple[int, int]:
    """Convert `'ctrl+alt+shift+1'` into `(MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, ord('1'))`."""
    mod_vks, primary_vk = parse_shortcut_vks(shortcut)
    win_mods = MOD_NOREPEAT
    for m_vk in mod_vks:
        if m_vk == VK_CONTROL:
            win_mods |= MOD_CONTROL
        elif m_vk == VK_MENU:
            win_mods |= MOD_ALT
        elif m_vk == VK_SHIFT:
            win_mods |= MOD_SHIFT
        elif m_vk == VK_LWIN:
            win_mods |= MOD_WIN
    return win_mods, primary_vk


def shortcut_to_pynput_format(shortcut: str) -> str:
    """Convert `'ctrl+alt+shift+space'` into `'<ctrl>+<alt>+<shift>+<space>'` for pynput fallback."""
    parts = [p.strip().lower() for p in shortcut.split("+") if p.strip()]
    formatted: list[str] = []
    for p in parts:
        if len(p) == 1 and ("a" <= p <= "z" or "0" <= p <= "9"):
            formatted.append(p)
        elif p in NAMED_VK_MAP:
            canon = "ctrl" if p == "control" else ("cmd" if p in ("win", "super") else p)
            formatted.append(f"<{canon}>")
        else:
            formatted.append(p)
    return "+".join(formatted)


def check_altgr_conflicts(hotkeys_cfg: HotkeysConfig) -> list[str]:
    """Detect if any configured shortcut collides with an `AltGr` binding on the active layout."""
    if not IS_WINDOWS:
        return []
    conflicts: list[str] = []
    try:
        user32 = ctypes.windll.user32
        hkl = user32.GetKeyboardLayout(0)
        altgr_vks: set[int] = set()
        for ch_code in range(0x21, 0x100):
            res = int(user32.VkKeyScanExW(ctypes.c_wchar(chr(ch_code)), hkl))
            if res == -1:
                continue
            vk = res & 0xFF
            shift_state = (res >> 8) & 0xFF
            if (shift_state & 6) == 6:
                altgr_vks.add(vk)

        if not altgr_vks:
            return []

        for shortcut_str in (
            hotkeys_cfg.toggle,
            hotkeys_cfg.mode_1,
            hotkeys_cfg.mode_2,
            hotkeys_cfg.mode_3,
            hotkeys_cfg.cycle_mode,
            hotkeys_cfg.rerun_last,
        ):
            try:
                win_mods, vk = shortcut_to_win32_modifiers_and_vk(shortcut_str)
                # Only warn when Ctrl+Alt is used WITHOUT Shift
                if (win_mods & (MOD_CONTROL | MOD_ALT | MOD_SHIFT)) == (MOD_CONTROL | MOD_ALT) and vk in altgr_vks:
                    conflicts.append(shortcut_str)
            except Exception:
                continue
    except Exception:
        return []
    return conflicts


class VoiceHotkeyManager:
    """
    Manages Push-to-Talk (`ctrl+win`, `right_ctrl`, or `mouse_x1`) and discrete mode/toggle
    shortcuts (`RegisterHotKey` with `pynput` fallback).
    """

    def __init__(
        self,
        hotkeys_cfg: HotkeysConfig,
        on_trigger: Callable[[HotkeyEvent], None],
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.hotkeys_cfg = hotkeys_cfg
        self.on_trigger = on_trigger
        self.on_warning = on_warning

        self._paused = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._pynput_hotkeys: Any = None
        self._ptt_kb_listener: Any = None
        self._ptt_mouse_listener: Any = None
        self._lock = threading.Lock()

        # PTT state machine
        self._ptt_combo_down = False
        self._ptt_recording_started = False
        self._ptt_cancelled_by_extra_key = False
        self._ptt_one_shot_mode: str | None = None
        self._ptt_timer: threading.Timer | None = None

    @property
    def paused(self) -> bool:
        return self._paused

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        logger.info("Global hotkeys %s.", "paused" if paused else "resumed")

    def _action_table(self) -> list[tuple[int, str, str | None, str]]:
        return [
            (1, "toggle", None, self.hotkeys_cfg.toggle),
            (2, "mode_1", "clean_only", self.hotkeys_cfg.mode_1),
            (3, "mode_2", "clean_plus_improved", self.hotkeys_cfg.mode_2),
            (4, "mode_3", "structured_json", self.hotkeys_cfg.mode_3),
            (5, "cycle_mode", None, self.hotkeys_cfg.cycle_mode),
            (6, "rerun_last", None, self.hotkeys_cfg.rerun_last),
        ]

    def _dispatch(self, action: str, mode: str | None) -> None:
        if self._paused:
            return
        event = HotkeyEvent(action=action, mode=mode, timestamp=time.perf_counter())
        try:
            self.on_trigger(event)
        except Exception as exc:
            logger.error("Error in hotkey trigger callback: %s", exc)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._start_ptt_listener()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="win32-voice-hotkey-loop",
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._ptt_timer is not None:
            self._ptt_timer.cancel()
            self._ptt_timer = None
        if IS_WINDOWS and self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        for listener in (self._pynput_hotkeys, self._ptt_kb_listener, self._ptt_mouse_listener):
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    pass
        self._pynput_hotkeys = None
        self._ptt_kb_listener = None
        self._ptt_mouse_listener = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def reload(self, new_cfg: HotkeysConfig) -> None:
        """Re-register shortcuts when `config.yaml` is hot-reloaded."""
        self.stop()
        self.hotkeys_cfg = new_cfg
        self.start()

    def _is_shift_held(self) -> bool:
        return is_key_pressed(VK_SHIFT) or is_key_pressed(VK_LSHIFT) or is_key_pressed(VK_RSHIFT)

    def _on_ptt_hold_confirmed(self) -> None:
        with self._lock:
            if not self._ptt_combo_down or self._ptt_cancelled_by_extra_key or self._ptt_recording_started:
                return
            self._ptt_recording_started = True
            mode = self._ptt_one_shot_mode
        self._dispatch("ptt_start", mode)

    def handle_ptt_combo_state(self, combo_active: bool, extra_key_pressed: bool = False, shift_held: bool = False) -> None:
        """
        Core Push-to-Talk state machine (Task 1.6):
          - When `combo_active` transitions True: starts a 120 ms timer before `ptt_start`.
          - If `extra_key_pressed` is True while `combo_active` is True (e.g. `Ctrl+Win+D`):
            cancels the timer or dispatches `ptt_cancel` so Windows shortcuts work normally.
          - When `combo_active` transitions False after recording started: sends the Start-menu
            mask key (`0xE8`) and dispatches `ptt_stop`.
        """
        if self._paused:
            return

        dispatch_action: str | None = None
        dispatch_mode: str | None = None
        should_mask_win = False

        with self._lock:
            if extra_key_pressed and self._ptt_combo_down:
                self._ptt_cancelled_by_extra_key = True
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                    self._ptt_timer = None
                if self._ptt_recording_started:
                    self._ptt_recording_started = False
                    dispatch_action = "ptt_cancel"
            elif combo_active and not self._ptt_combo_down:
                self._ptt_combo_down = True
                self._ptt_cancelled_by_extra_key = False
                self._ptt_recording_started = False
                one_shot_mod = self.hotkeys_cfg.one_shot_json_modifier.strip().lower()
                self._ptt_one_shot_mode = "structured_json" if (one_shot_mod == "shift" and shift_held) else None
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                t = threading.Timer(PTT_HOLD_DELAY_S, self._on_ptt_hold_confirmed)
                t.daemon = True
                t.start()
                self._ptt_timer = t
            elif not combo_active and self._ptt_combo_down:
                self._ptt_combo_down = False
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                    self._ptt_timer = None
                if self._ptt_recording_started and not self._ptt_cancelled_by_extra_key:
                    self._ptt_recording_started = False
                    dispatch_action = "ptt_stop"
                    dispatch_mode = self._ptt_one_shot_mode
                    if "win" in self.hotkeys_cfg.push_to_talk.lower():
                        should_mask_win = True
                self._ptt_one_shot_mode = None
                self._ptt_cancelled_by_extra_key = False

        if should_mask_win:
            send_start_menu_mask_key()
        if dispatch_action is not None:
            self._dispatch(dispatch_action, dispatch_mode)

    def _start_ptt_listener(self) -> None:
        ptt_mode = self.hotkeys_cfg.push_to_talk.strip().lower()
        try:
            if ptt_mode == "mouse_x1":
                from pynput import mouse

                def _on_click(_x: int, _y: int, button: Any, pressed: bool) -> None:
                    if getattr(button, "name", "") in ("x1", "button8"):
                        self.handle_ptt_combo_state(
                            combo_active=pressed,
                            extra_key_pressed=False,
                            shift_held=self._is_shift_held(),
                        )

                self._ptt_mouse_listener = mouse.Listener(on_click=_on_click)
                self._ptt_mouse_listener.daemon = True
                self._ptt_mouse_listener.start()
                return

            from pynput import keyboard

            pressed_names: set[str] = set()

            def _key_id(k: Any) -> str:
                name = getattr(k, "name", None)
                if name:
                    return str(name).lower()
                ch = getattr(k, "char", None)
                if ch:
                    return str(ch).lower()
                vk = getattr(k, "vk", None)
                return f"vk_{vk}" if vk is not None else str(k).lower()

            def _evaluate_kb_ptt(new_key_id: str | None, is_down: bool) -> None:
                has_ctrl = any(k in pressed_names for k in ("ctrl", "ctrl_l", "ctrl_r"))
                has_rctrl = "ctrl_r" in pressed_names
                has_win = any(k in pressed_names for k in ("cmd", "cmd_l", "cmd_r"))
                has_shift = any(k in pressed_names for k in ("shift", "shift_l", "shift_r"))

                allowed_keys = {"ctrl", "ctrl_l", "ctrl_r", "cmd", "cmd_l", "cmd_r", "shift", "shift_l", "shift_r"}
                extra_pressed = is_down and (new_key_id is not None) and (new_key_id not in allowed_keys)

                if ptt_mode in ("right_ctrl", "rctrl"):
                    combo_now = has_rctrl
                else:
                    combo_now = has_ctrl and has_win

                self.handle_ptt_combo_state(
                    combo_active=combo_now,
                    extra_key_pressed=extra_pressed,
                    shift_held=has_shift,
                )

            def _on_press(k: Any) -> None:
                kid = _key_id(k)
                pressed_names.add(kid)
                _evaluate_kb_ptt(kid, is_down=True)

            def _on_release(k: Any) -> None:
                kid = _key_id(k)
                pressed_names.discard(kid)
                _evaluate_kb_ptt(kid, is_down=False)

            self._ptt_kb_listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
            self._ptt_kb_listener.daemon = True
            self._ptt_kb_listener.start()
        except Exception as exc:
            logger.warning("Failed to start Push-to-Talk listener (%s): %s", ptt_mode, exc)

    def _run_loop(self) -> None:
        if not IS_WINDOWS:
            self._start_pynput_fallback(self._action_table())
            return

        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        registered_ids: dict[int, tuple[str, str | None]] = {}
        failed_entries: list[tuple[int, str, str | None, str]] = []

        for hk_id, action, mode, shortcut_str in self._action_table():
            try:
                win_mods, vk = shortcut_to_win32_modifiers_and_vk(shortcut_str)
                ok = bool(user32.RegisterHotKey(None, hk_id, win_mods, vk))
                if ok:
                    registered_ids[hk_id] = (action, mode)
                    logger.debug("Registered Win32 hotkey #%d (%s -> %s)", hk_id, shortcut_str, action)
                else:
                    failed_entries.append((hk_id, action, mode, shortcut_str))
            except Exception as exc:
                logger.warning("Invalid shortcut %r for %s: %s", shortcut_str, action, exc)

        if failed_entries:
            failed_names = ", ".join(f"{s} ({a})" for _, a, _, s in failed_entries)
            warn_msg = f"Shortcut conflict on {failed_names}; using fallback listener"
            logger.warning(warn_msg)
            if self.on_warning:
                try:
                    self.on_warning(warn_msg)
                except Exception:
                    pass
            self._start_pynput_fallback(failed_entries)

        altgr_conflicts = check_altgr_conflicts(self.hotkeys_cfg)
        if altgr_conflicts:
            logger.warning("AltGr conflict detected on shortcuts: %s", altgr_conflicts)
            if self.on_warning:
                try:
                    self.on_warning("AltGr layout detected — check hotkeys in config.yaml")
                except Exception:
                    pass

        msg = wintypes.MSG()
        try:
            while not self._stop_event.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0 or msg.message == WM_QUIT:
                    break
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    target = registered_ids.get(hk_id)
                    if target is not None:
                        self._dispatch(target[0], target[1])
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            for hk_id in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass

    def _start_pynput_fallback(self, entries: list[tuple[int, str, str | None, str]]) -> None:
        try:
            from pynput import keyboard

            mapping: dict[str, Callable[[], None]] = {}
            for _, action, mode, shortcut_str in entries:
                pynput_str = shortcut_to_pynput_format(shortcut_str)
                mapping[pynput_str] = lambda a=action, m=mode: self._dispatch(a, m)

            if mapping:
                self._pynput_hotkeys = keyboard.GlobalHotKeys(mapping)
                self._pynput_hotkeys.daemon = True
                self._pynput_hotkeys.start()
        except Exception as exc:
            logger.error("Failed to start pynput fallback listener: %s", exc)
