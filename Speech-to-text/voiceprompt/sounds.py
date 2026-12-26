"""
Lightweight, zero-dependency audio cues (< 80 ms WAV chimes in memory) played
asynchronously via `winsound.PlaySound(..., SND_ASYNC | SND_MEMORY)` (Task 5.4).
Re-exported from `promptcore.desktop.sounds`.
"""

from __future__ import annotations

from promptcore.desktop.sounds import IS_WINDOWS, SoundPlayer, _build_sine_wav

__all__ = ["IS_WINDOWS", "SoundPlayer", "_build_sine_wav"]
