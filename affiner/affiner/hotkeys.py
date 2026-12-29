"""
Unified hotkey manager for Affiner:
  - Native Win32 `RegisterHotKey` loop for all discrete text & voice shortcuts (0% idle CPU,
    no `pynput` global-hotkey fallback; warns clearly on shortcut conflict).
  - Optional Push-to-Talk (`ctrl+win`, `right_ctrl`, or `mouse_x1`) listener when voice is enabled,
    with 120 ms hold guard, extra-key cancel, `0xE8` Start-menu mask key, and Shift one-shot JSON.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from affiner.config import HotkeysConfig
from promptcore.desktop.win32_hotkeys import (
    HotkeyEntry,
    post_quit_to_thread,
    run_win32_hotkey_loop,
)
from promptcore.desktop.win32_keys import (
    IS_WINDOWS,
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOD_WIN,
    VK_CONTROL,
    VK_LCONTROL,
    VK_LSHIFT,
    VK_LWIN,
    VK_RCONTROL,
    VK_RSHIFT,
    VK_RWIN,
    VK_SHIFT,
    VK_UNASSIGNED_MASK,
    WM_HOTKEY,
    WM_QUIT,
    is_key_pressed,
    send_start_menu_mask_key,
    shortcut_to_win32_modifiers_and_vk,
)

logger = logging.getLogger(__name__)

PTT_HOLD_DELAY_S: Final[float] = 0.120


@dataclass(frozen=True)
class HotkeyEvent:
    action: str
    mode: str | None
    timestamp: float
    generation: int = 0


class AffinerHotkeyManager:
    """
    Manages all Affiner global shortcuts (`RegisterHotKey`) and optional Push-to-Talk
    voice hold/release (`pynput`) in one lifecycle.
    """

    def __init__(
        self,
        hotkeys_cfg: HotkeysConfig,
        on_trigger: Callable[[HotkeyEvent], None],
        *,
        voice_enabled: bool = True,
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.hotkeys_cfg = hotkeys_cfg
        self.voice_enabled = voice_enabled
        self.on_trigger = on_trigger
        self.on_warning = on_warning

        self._paused = False
        self._desired_running = False
        self._running = False
        self._stop_event = threading.Event()
        self._loop_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ptt_kb_listener: Any = None
        self._ptt_mouse_listener: Any = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()

        # PTT state machine (monotonic generation prevents out-of-order start/stop races)
        self._ptt_combo_down = False
        self._ptt_recording_started = False
        self._ptt_cancelled_by_extra_key = False
        self._ptt_one_shot_mode: str | None = None
        self._ptt_timer: threading.Timer | None = None
        self._ptt_generation: int = 0
        self._active_ptt_gen: int = 0

    @property
    def paused(self) -> bool:
        return self._paused

    def is_ptt_generation_active(self, generation: int) -> bool:
        """Return True only if `generation` is still the active, uncancelled PTT recording."""
        with self._lock:
            return (
                generation > 0
                and self._active_ptt_gen == generation
                and self._ptt_recording_started
                and not self._paused
            )

    def _force_dispatch_ptt_cancel(self, reason: str) -> None:
        event = HotkeyEvent(action="ptt_cancel", mode=None, timestamp=time.perf_counter())
        try:
            self.on_trigger(event)
        except Exception as exc:
            logger.error("Error cancelling PTT on %s: %s", reason, exc)

    def set_paused(self, paused: bool) -> None:
        should_cancel = False
        with self._lifecycle_lock:
            with self._lock:
                if self._paused == paused:
                    return
                self._paused = paused
                should_start = self._desired_running and not paused
                if paused:
                    if self._ptt_timer is not None:
                        self._ptt_timer.cancel()
                        self._ptt_timer = None
                    if self._ptt_recording_started:
                        should_cancel = True
                    self._ptt_combo_down = False
                    self._ptt_recording_started = False
                    self._active_ptt_gen = 0
                    self._ptt_cancelled_by_extra_key = False
                    self._ptt_one_shot_mode = None
            if paused:
                if self._stop_listeners_only():
                    should_cancel = True
            elif should_start:
                self._start_listeners()
        logger.info("Global hotkeys %s.", "paused" if paused else "resumed")
        if should_cancel:
            self._force_dispatch_ptt_cancel("pause")

    def _action_table(self) -> list[HotkeyEntry]:
        entries: list[HotkeyEntry] = [
            (1, "refine_selection", None, self.hotkeys_cfg.refine_selection),
            (2, "mode_1", "clean_only", self.hotkeys_cfg.mode_1),
            (3, "mode_2", "clean_plus_improved", self.hotkeys_cfg.mode_2),
            (4, "mode_3", "structured_json", self.hotkeys_cfg.mode_3),
            (5, "cycle_mode", None, self.hotkeys_cfg.cycle_mode),
            (6, "undo_last", None, self.hotkeys_cfg.undo_last),
        ]
        if self.voice_enabled:
            entries.extend(
                [
                    (7, "toggle_record", None, self.hotkeys_cfg.toggle_record),
                    (8, "rerun_last", None, self.hotkeys_cfg.rerun_last),
                ]
            )
        return entries

    def _dispatch(self, action: str, mode: str | None, generation: int = 0) -> None:
        if self._paused:
            return
        event = HotkeyEvent(
            action=action,
            mode=mode,
            timestamp=time.perf_counter(),
            generation=generation,
        )
        try:
            self.on_trigger(event)
        except Exception as exc:
            logger.error("Error in hotkey trigger callback: %s", exc)

    def _start_listeners(self) -> None:
        with self._lock:
            if self._paused or self._running:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._stop_event.clear()
            self._loop_ready.clear()
            self._thread_id = None
            if self.voice_enabled:
                self._start_ptt_listener()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="win32-hotkey-loop",
            )
            self._thread.start()

    def _stop_listeners_only(self) -> bool:
        with self._lock:
            self._stop_event.set()
            self._running = False
            if self._ptt_timer is not None:
                self._ptt_timer.cancel()
                self._ptt_timer = None
            was_recording = self._ptt_recording_started
            self._ptt_combo_down = False
            self._ptt_recording_started = False
            self._active_ptt_gen = 0
            self._ptt_cancelled_by_extra_key = False
            self._ptt_one_shot_mode = None
            thread = self._thread
            listeners = (self._ptt_kb_listener, self._ptt_mouse_listener)
            self._ptt_kb_listener = None
            self._ptt_mouse_listener = None
        if IS_WINDOWS:
            if thread is not None and thread.is_alive():
                self._loop_ready.wait(timeout=0.5)
            post_quit_to_thread(self._thread_id)
        for listener in listeners:
            if listener is not None:
                with contextlib.suppress(Exception):
                    listener.stop()
        if thread is not None:
            thread.join(timeout=1.5)
        with self._lock:
            if self._thread is thread:
                self._thread = None
                self._thread_id = None
        return was_recording

    def start(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._desired_running = True
            self._start_listeners()

    def stop(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._desired_running = False
            was_recording = self._stop_listeners_only()
        if was_recording:
            self._force_dispatch_ptt_cancel("stop")

    def reload(self, new_cfg: HotkeysConfig, *, voice_enabled: bool | None = None) -> None:
        """Re-register shortcuts when config or voice toggle changes."""
        with self._lifecycle_lock:
            was_recording = self._stop_listeners_only()
            self.hotkeys_cfg = new_cfg
            if voice_enabled is not None:
                self.voice_enabled = voice_enabled
            with self._lock:
                should_start = self._desired_running and not self._paused
            if should_start:
                self._start_listeners()
        if was_recording:
            self._force_dispatch_ptt_cancel("reload")

    def _is_shift_held(self) -> bool:
        return is_key_pressed(VK_SHIFT) or is_key_pressed(VK_LSHIFT) or is_key_pressed(VK_RSHIFT)

    def _on_ptt_hold_confirmed(self, expected_gen: int | None = None) -> None:
        should_mask_win = False
        with self._lock:
            if expected_gen is not None and expected_gen != self._ptt_generation:
                return
            if (
                self._paused
                or not self._ptt_combo_down
                or self._ptt_cancelled_by_extra_key
                or self._ptt_recording_started
            ):
                return
            gen = self._ptt_generation if expected_gen is None else expected_gen
            if gen <= 0:
                self._ptt_generation += 1
                gen = self._ptt_generation
            self._ptt_recording_started = True
            self._active_ptt_gen = gen
            mode = self._ptt_one_shot_mode
            if "win" in self.hotkeys_cfg.push_to_talk.lower():
                should_mask_win = True
        if should_mask_win:
            send_start_menu_mask_key()
        with self._lock:
            if self._active_ptt_gen != gen or not self._ptt_recording_started or self._paused:
                return
        self._dispatch("ptt_start", mode, generation=gen)

    def handle_ptt_combo_state(
        self,
        combo_active: bool,
        extra_key_pressed: bool = False,
        shift_held: bool = False,
    ) -> None:
        """
        Push-to-Talk state machine:
          - `combo_active` True -> 120 ms hold timer before `ptt_start` (plus `0xE8` mask key).
          - `extra_key_pressed` True while held -> cancels timer or emits `ptt_cancel`.
          - `combo_active` False after start -> emits `ptt_stop`.
        """
        dispatch_action: str | None = None
        dispatch_mode: str | None = None
        dispatch_gen: int = 0

        with self._lock:
            if self._paused:
                return
            if extra_key_pressed and self._ptt_combo_down:
                self._ptt_cancelled_by_extra_key = True
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                    self._ptt_timer = None
                if self._ptt_recording_started:
                    dispatch_gen = self._active_ptt_gen
                    self._active_ptt_gen = 0
                    self._ptt_recording_started = False
                    dispatch_action = "ptt_cancel"
            elif combo_active and not self._ptt_combo_down:
                self._ptt_combo_down = True
                self._ptt_cancelled_by_extra_key = False
                self._ptt_recording_started = False
                self._ptt_generation += 1
                gen = self._ptt_generation
                self._active_ptt_gen = 0
                one_shot_mod = self.hotkeys_cfg.one_shot_json_modifier.strip().lower()
                self._ptt_one_shot_mode = "structured_json" if (one_shot_mod == "shift" and shift_held) else None
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                t = threading.Timer(PTT_HOLD_DELAY_S, self._on_ptt_hold_confirmed, args=(gen,))
                t.daemon = True
                t.start()
                self._ptt_timer = t
            elif not combo_active and self._ptt_combo_down:
                self._ptt_combo_down = False
                if self._ptt_timer is not None:
                    self._ptt_timer.cancel()
                    self._ptt_timer = None
                if self._ptt_recording_started and not self._ptt_cancelled_by_extra_key:
                    dispatch_gen = self._active_ptt_gen
                    self._active_ptt_gen = 0
                    self._ptt_recording_started = False
                    dispatch_action = "ptt_stop"
                    dispatch_mode = self._ptt_one_shot_mode
                self._ptt_one_shot_mode = None
                self._ptt_cancelled_by_extra_key = False

        if dispatch_action is not None:
            self._dispatch(dispatch_action, dispatch_mode, generation=dispatch_gen)

    def _start_ptt_listener(self) -> None:
        ptt_mode = self.hotkeys_cfg.push_to_talk.strip().lower()
        if not ptt_mode:
            return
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

            _on_press, _on_release = self._make_kb_ptt_handlers(ptt_mode)
            self._ptt_kb_listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
            self._ptt_kb_listener.daemon = True
            self._ptt_kb_listener.start()
        except Exception as exc:
            logger.warning("Failed to start Push-to-Talk listener (%s): %s", ptt_mode, exc)

    def _make_kb_ptt_handlers(self, ptt_mode: str) -> tuple[Callable[[Any], None], Callable[[Any], None]]:
        """Build `(on_press, on_release)` callbacks for `pynput.keyboard.Listener`."""
        pressed_names: set[str] = set()
        mask_key_id = f"vk_{VK_UNASSIGNED_MASK}"
        allowed_keys = {
            "ctrl", "ctrl_l", "ctrl_r",
            "cmd", "cmd_l", "cmd_r",
            "shift", "shift_l", "shift_r",
            mask_key_id,
        }

        def _key_id(k: Any) -> str:
            name = getattr(k, "name", None)
            if name:
                return str(name).lower()
            ch = getattr(k, "char", None)
            if ch:
                return str(ch).lower()
            vk = getattr(k, "vk", None)
            return f"vk_{vk}" if vk is not None else str(k).lower()

        def _reconcile_win32_modifiers() -> None:
            if not IS_WINDOWS:
                return
            if not (is_key_pressed(VK_CONTROL) or is_key_pressed(VK_LCONTROL) or is_key_pressed(VK_RCONTROL)):
                pressed_names.difference_update(("ctrl", "ctrl_l", "ctrl_r"))
            elif not is_key_pressed(VK_RCONTROL):
                pressed_names.discard("ctrl_r")
            if not (is_key_pressed(VK_LWIN) or is_key_pressed(VK_RWIN)):
                pressed_names.difference_update(("cmd", "cmd_l", "cmd_r"))
            if not self._is_shift_held():
                pressed_names.difference_update(("shift", "shift_l", "shift_r"))

        def _evaluate_kb_ptt(new_key_id: str | None, is_down: bool) -> None:
            _reconcile_win32_modifiers()
            has_ctrl = any(k in pressed_names for k in ("ctrl", "ctrl_l", "ctrl_r"))
            has_rctrl = "ctrl_r" in pressed_names
            has_win = any(k in pressed_names for k in ("cmd", "cmd_l", "cmd_r"))
            has_shift = any(k in pressed_names for k in ("shift", "shift_l", "shift_r"))

            extra_pressed = is_down and (new_key_id is not None) and (new_key_id not in allowed_keys)
            combo_now = has_rctrl if ptt_mode in ("right_ctrl", "rctrl") else (has_ctrl and has_win)

            self.handle_ptt_combo_state(
                combo_active=combo_now,
                extra_key_pressed=extra_pressed,
                shift_held=has_shift,
            )

        def _on_press(k: Any) -> None:
            if getattr(k, "vk", None) == VK_UNASSIGNED_MASK:
                return
            kid = _key_id(k)
            pressed_names.add(kid)
            _evaluate_kb_ptt(kid, is_down=True)

        def _on_release(k: Any) -> None:
            if getattr(k, "vk", None) == VK_UNASSIGNED_MASK:
                return
            kid = _key_id(k)
            pressed_names.discard(kid)
            _evaluate_kb_ptt(kid, is_down=False)

        return _on_press, _on_release

    def _on_registration_conflicts(self, failed_entries: list[HotkeyEntry]) -> None:
        failed_names = ", ".join(f"{s} ({a})" for _, a, _, s in failed_entries)
        warn_msg = f"Shortcut conflict on {failed_names} — change in config.yaml"
        logger.warning(warn_msg)
        if self.on_warning:
            with contextlib.suppress(Exception):
                self.on_warning(warn_msg)

    def _run_loop(self) -> None:
        if not IS_WINDOWS:
            self._loop_ready.set()
            return

        def _on_ready(tid: int) -> None:
            self._thread_id = tid
            self._loop_ready.set()

        run_win32_hotkey_loop(
            entries=self._action_table(),
            stop_event=self._stop_event,
            on_thread_ready=_on_ready,
            on_hotkey=self._dispatch,
            on_conflicts=self._on_registration_conflicts,
        )


__all__ = [
    "IS_WINDOWS",
    "MOD_ALT",
    "MOD_CONTROL",
    "MOD_NOREPEAT",
    "MOD_SHIFT",
    "MOD_WIN",
    "PTT_HOLD_DELAY_S",
    "WM_HOTKEY",
    "WM_QUIT",
    "AffinerHotkeyManager",
    "HotkeyEvent",
    "shortcut_to_win32_modifiers_and_vk",
]
