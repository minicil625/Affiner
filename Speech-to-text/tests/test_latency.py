"""
Per-stage Latency Verification (`test_latency.py`).
Verifies that deterministic VAD + FLAC encode + rules execution stays well within latency budgets.
"""

from __future__ import annotations

import time

import numpy as np

from promptcore.rules.pipeline import RulePipeline
from voiceprompt.vad import SAMPLE_RATE, VADProcessor, encode_flac


def test_vad_flac_and_rules_stage_latency_budget() -> None:
    vad = VADProcessor(use_silero=False)
    pipeline = RulePipeline(input_type="transcript")

    # 10-second 16 kHz utterance with speech and pauses
    t = np.linspace(0.0, 10.0, SAMPLE_RATE * 10, endpoint=False, dtype=np.float32)
    clip = (0.20 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)

    t0 = time.perf_counter()
    trimmed = vad.trim(clip)
    flac_bytes = encode_flac(trimmed)
    vad_encode_s = time.perf_counter() - t0

    t1 = time.perf_counter()
    res = pipeline.run("um open app dot py and uh refactor camel case get user id right now")
    rules_s = time.perf_counter() - t1

    assert len(flac_bytes) > 100
    assert res.text == "Open app.py and refactor getUserId right now."
    # VAD + FLAC encode <= 0.25s, deterministic rules < 0.02s
    assert vad_encode_s <= 0.25
    assert rules_s <= 0.02
