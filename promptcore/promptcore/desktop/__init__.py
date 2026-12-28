"""
Shared Windows desktop primitives for TextPrompt AI and VoicePrompt AI.
Consolidates single-instance locking, key-redacting logging, atomic config I/O
and file watching, Win32 SendInput/AltGr helpers, Win32 process/clipboard helpers,
status pill overlay, sound cues, and non-blocking Tkinter dialogs.
"""

from __future__ import annotations

__all__ = [
    "config_io",
    "dialogs",
    "overlay",
    "runtime",
    "sounds",
    "tray",
    "win32_hotkeys",
    "win32_keys",
    "win32_process",
]
