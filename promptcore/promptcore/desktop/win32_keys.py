"""
Shared Win32 `SendInput` keystroke simulation, modifier release, Start-menu mask key,
shortcut parsing, and Unicode-safe `ToUnicodeEx` AltGr conflict detection.
"""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Iterable
from functools import lru_cache
from typing import Any, Final

IS_WINDOWS: Final[bool] = sys.platform == "win32"

# Virtual-Key Codes
VK_SHIFT: Final[int] = 0x10
VK_CONTROL: Final[int] = 0x11
VK_MENU: Final[int] = 0x12      # Alt
VK_LWIN: Final[int] = 0x5B
VK_RWIN: Final[int] = 0x5C
VK_LSHIFT: Final[int] = 0xA0
VK_RSHIFT: Final[int] = 0xA1
VK_LCONTROL: Final[int] = 0xA2
VK_RCONTROL: Final[int] = 0xA3
VK_LMENU: Final[int] = 0xA4
VK_RMENU: Final[int] = 0xA5

VK_SPACE: Final[int] = 0x20
VK_RETURN: Final[int] = 0x0D
VK_TAB: Final[int] = 0x09
VK_BACK: Final[int] = 0x08
VK_ESCAPE: Final[int] = 0x1B
VK_INSERT: Final[int] = 0x2D
VK_DELETE: Final[int] = 0x2E

# Unassigned VK code used as a neutral "mask" key before releasing Win so the Windows Start menu never opens
VK_UNASSIGNED_MASK: Final[int] = 0xE8

INPUT_KEYBOARD: Final[int] = 1
KEYEVENTF_EXTENDEDKEY: Final[int] = 0x0001
KEYEVENTF_KEYUP: Final[int] = 0x0002

MOD_ALT: Final[int] = 0x0001
MOD_CONTROL: Final[int] = 0x0002
MOD_SHIFT: Final[int] = 0x0004
MOD_WIN: Final[int] = 0x0008
MOD_NOREPEAT: Final[int] = 0x4000

WM_HOTKEY: Final[int] = 0x0312
WM_QUIT: Final[int] = 0x0012

EXTENDED_VKS: Final[frozenset[int]] = frozenset(
    {
        VK_RCONTROL,
        VK_RMENU,
        VK_LWIN,
        VK_RWIN,
        VK_INSERT,
        VK_DELETE,
    }
)

# Release Alt and Win BEFORE Ctrl so releasing Ctrl+Alt never leaves a lone Alt key-up
# that activates the target window's menu bar.
MODIFIER_VKS: Final[tuple[int, ...]] = (
    VK_MENU,
    VK_LMENU,
    VK_RMENU,
    VK_LWIN,
    VK_RWIN,
    VK_CONTROL,
    VK_LCONTROL,
    VK_RCONTROL,
    VK_SHIFT,
    VK_LSHIFT,
    VK_RSHIFT,
)

NAMED_VK_MAP: Final[dict[str, int]] = {
    "ctrl": VK_CONTROL,
    "control": VK_CONTROL,
    "right_ctrl": VK_RCONTROL,
    "rctrl": VK_RCONTROL,
    "alt": VK_MENU,
    "shift": VK_SHIFT,
    "win": VK_LWIN,
    "super": VK_LWIN,
    "space": VK_SPACE,
    "enter": VK_RETURN,
    "return": VK_RETURN,
    "tab": VK_TAB,
    "backspace": VK_BACK,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
    "ins": VK_INSERT,
    "insert": VK_INSERT,
    "del": VK_DELETE,
    "delete": VK_DELETE,
}

for _f_idx in range(1, 13):
    NAMED_VK_MAP[f"f{_f_idx}"] = 0x6F + _f_idx


if IS_WINDOWS:
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", ctypes.c_ulong),
            ("wParamL", ctypes.c_short),
            ("wParamH", ctypes.c_short),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("ki", KEYBDINPUT),
            ("mi", MOUSEINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", ctypes.c_ulong),
            ("union", _INPUT_UNION),
        ]


def parse_shortcut_vks(shortcut: str) -> tuple[list[int], int]:
    """
    Parse a shortcut string like `'ctrl+shift+c'` or `'ctrl+alt+1'` into
    `(modifier_vks, primary_vk)`.
    """
    parts = [p.strip().lower() for p in shortcut.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty shortcut string: {shortcut!r}")

    mod_vks: list[int] = []
    primary_vk: int | None = None

    for part in parts:
        if part in ("ctrl", "control", "right_ctrl", "rctrl", "alt", "shift", "win", "super"):
            vk = NAMED_VK_MAP[part]
            if vk not in mod_vks:
                mod_vks.append(vk)
        elif part in NAMED_VK_MAP:
            if primary_vk is not None:
                raise ValueError(f"Shortcut {shortcut!r} specifies multiple primary keys")
            primary_vk = NAMED_VK_MAP[part]
        elif len(part) == 1 and ("a" <= part <= "z" or "0" <= part <= "9"):
            if primary_vk is not None:
                raise ValueError(f"Shortcut {shortcut!r} specifies multiple primary keys")
            primary_vk = ord(part.upper())
        else:
            raise ValueError(f"Unrecognized key token {part!r} in shortcut {shortcut!r}")

    if primary_vk is None:
        raise ValueError(f"Shortcut {shortcut!r} is missing a primary non-modifier key")

    return mod_vks, primary_vk


@lru_cache(maxsize=1)
def _get_user32() -> Any:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.c_void_p, ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
    user32.GetKeyboardLayout.restype = wintypes.HKL
    user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.HKL]
    user32.MapVirtualKeyExW.restype = wintypes.UINT
    user32.ToUnicodeEx.argtypes = [
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_ubyte),
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.UINT,
        wintypes.HKL,
    ]
    user32.ToUnicodeEx.restype = ctypes.c_int
    return user32


def shortcut_to_win32_modifiers_and_vk(shortcut: str) -> tuple[int, int]:
    """Convert `'ctrl+alt+space'` into `(MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE)`."""
    mod_vks, primary_vk = parse_shortcut_vks(shortcut)
    win_mods = MOD_NOREPEAT
    for m_vk in mod_vks:
        if m_vk in (VK_CONTROL, VK_RCONTROL):
            win_mods |= MOD_CONTROL
        elif m_vk == VK_MENU:
            win_mods |= MOD_ALT
        elif m_vk == VK_SHIFT:
            win_mods |= MOD_SHIFT
        elif m_vk == VK_LWIN:
            win_mods |= MOD_WIN
    return win_mods, primary_vk


def shortcut_to_pynput_format(shortcut: str) -> str:
    """Convert `'ctrl+alt+space'` into `'<ctrl>+<alt>+<space>'` for pynput fallback."""
    parts = [p.strip().lower() for p in shortcut.split("+") if p.strip()]
    formatted: list[str] = []
    for p in parts:
        if len(p) == 1 and ("a" <= p <= "z" or "0" <= p <= "9"):
            formatted.append(p)
        elif p in NAMED_VK_MAP:
            if p == "control":
                canon = "ctrl"
            elif p in ("right_ctrl", "rctrl"):
                canon = "ctrl_r"
            elif p in ("win", "super"):
                canon = "cmd"
            else:
                canon = p
            formatted.append(f"<{canon}>")
        else:
            formatted.append(p)
    return "+".join(formatted)


def _make_key_input(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _send_inputs(inputs: list[INPUT]) -> int:
    if not IS_WINDOWS or not inputs:
        return len(inputs)
    user32 = _get_user32()
    arr = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(INPUT)))


def is_key_pressed(vk: int) -> bool:
    if not IS_WINDOWS:
        return False
    state = _get_user32().GetAsyncKeyState(vk)
    return bool(state & 0x8000)


def send_start_menu_mask_key() -> None:
    """
    Send a neutral unassigned VK (`0xE8`) key event before/as `Win` is released so
    Windows does not interpret `Ctrl+Win` release as a Start-menu trigger.
    """
    if not IS_WINDOWS:
        return
    events = [
        _make_key_input(VK_UNASSIGNED_MASK, key_up=False),
        _make_key_input(VK_UNASSIGNED_MASK, key_up=True),
    ]
    _send_inputs(events)


def release_modifiers(wait_for_release: bool = False, timeout_ms: int = 300) -> None:
    """
    Inspect `GetAsyncKeyState` for Ctrl/Alt/Shift/Win and inject key-up events via `SendInput`
    so held physical modifiers do not interfere with simulated shortcuts.
    Releases Alt/Win before Ctrl with a neutral `VK_UNASSIGNED_MASK` tap so releasing
    `Ctrl+Alt` or `Ctrl+Win` never activates the foreground menu bar or Start menu.
    """
    if not IS_WINDOWS:
        return

    if wait_for_release:
        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        while time.perf_counter() < deadline:
            if not any(is_key_pressed(vk) for vk in MODIFIER_VKS):
                break
            time.sleep(0.005)

    pressed_mods: set[int] = set()
    for vk in MODIFIER_VKS:
        if is_key_pressed(vk):
            pressed_mods.add(vk)

    # Include generic base modifier key-up only when that modifier family was actually pressed,
    # then emit all key-ups in strict MODIFIER_VKS order (Alt/Win before Ctrl before Shift)
    # so VK_MENU is never released after VK_CONTROL (which would activate the menu bar).
    for base_vk, family in (
        (VK_MENU, (VK_MENU, VK_LMENU, VK_RMENU)),
        (VK_CONTROL, (VK_CONTROL, VK_LCONTROL, VK_RCONTROL)),
        (VK_SHIFT, (VK_SHIFT, VK_LSHIFT, VK_RSHIFT)),
    ):
        if any(k in pressed_mods for k in family):
            pressed_mods.add(base_vk)

    up_events: list[INPUT] = []
    if any(vk in pressed_mods for vk in (VK_LWIN, VK_RWIN, VK_MENU, VK_LMENU, VK_RMENU)):
        up_events.append(_make_key_input(VK_UNASSIGNED_MASK, key_up=False))
        up_events.append(_make_key_input(VK_UNASSIGNED_MASK, key_up=True))

    for vk in MODIFIER_VKS:
        if vk in pressed_mods:
            up_events.append(_make_key_input(vk, key_up=True))

    if up_events:
        _send_inputs(up_events)


def send_shortcut(shortcut: str) -> None:
    """
    Send a key combination (e.g. `'ctrl+c'`, `'ctrl+shift+c'`, `'ctrl+v'`, `'ctrl+a'`)
    atomically via Win32 `SendInput`.
    """
    mod_vks, primary_vk = parse_shortcut_vks(shortcut)
    if not IS_WINDOWS:
        return

    events: list[INPUT] = []
    for m_vk in mod_vks:
        events.append(_make_key_input(m_vk, key_up=False))
    events.append(_make_key_input(primary_vk, key_up=False))
    events.append(_make_key_input(primary_vk, key_up=True))
    for m_vk in reversed(mod_vks):
        events.append(_make_key_input(m_vk, key_up=True))

    _send_inputs(events)


def check_altgr_conflicts(
    shortcuts: Iterable[str],
    *,
    ignore_when_shift: bool = True,
) -> list[str]:
    """
    Detect if any configured `Ctrl+Alt+<key>` shortcut collides with an `AltGr` character
    binding on the active Windows keyboard layout using `ToUnicodeEx` (covers full Unicode,
    including non-Latin-1 characters like Polish `ż` U+017C and `€` U+20AC).
    """
    if not IS_WINDOWS:
        return []
    conflicts: list[str] = []
    try:
        user32 = _get_user32()
        hkl = user32.GetKeyboardLayout(0)
        key_state = (ctypes.c_ubyte * 256)()
        key_state[VK_CONTROL] = 0x80
        key_state[VK_MENU] = 0x80
        key_state[VK_LCONTROL] = 0x80
        key_state[VK_RMENU] = 0x80

        # Flag 0x4 (Win10 1607+) avoids mutating dead-key state during probing
        probe_flags = 0x4
        out_buf = ctypes.create_unicode_buffer(8)

        for shortcut_str in shortcuts:
            try:
                win_mods, vk = shortcut_to_win32_modifiers_and_vk(shortcut_str)
            except ValueError:
                continue

            if ignore_when_shift:
                if (win_mods & (MOD_CONTROL | MOD_ALT | MOD_SHIFT)) != (MOD_CONTROL | MOD_ALT):
                    continue
            else:
                if (win_mods & (MOD_CONTROL | MOD_ALT)) != (MOD_CONTROL | MOD_ALT):
                    continue

            scan_code = user32.MapVirtualKeyExW(vk, 0, hkl)
            res = user32.ToUnicodeEx(vk, scan_code, key_state, out_buf, len(out_buf), probe_flags, hkl)
            if res > 0 and out_buf.value and out_buf.value[0].isprintable():
                conflicts.append(shortcut_str)
            elif res < 0:
                # Negative return indicates a dead key bound to AltGr+<vk>
                conflicts.append(shortcut_str)
    except Exception:
        return []
    return conflicts
