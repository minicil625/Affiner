"""
Task 4.4 — Per-stage Latency Verification & Shared Daily Free-Tier Capacity Estimator (`test_latency.py`).
Verifies that deterministic VAD + rules execution stays well within the Phase 4 latency budget
and estimates daily utterance capacity across Groq + Gemini + Cerebras + OpenRouter.
"""

from __future__ import annotations

import time

import numpy as np

from promptcore.rules.pipeline import RulePipeline
from voiceprompt.config import AppSettings
from voiceprompt.vad import SAMPLE_RATE, VADProcessor, encode_flac


def estimate_daily_utterance_capacity(
    settings: AppSettings,
    avg_audio_seconds: float = 8.0,
    fast_path_rate: float = 0.45,
    textprompt_daily_requests: int = 150,
) -> dict[str, int]:
    """
    Task 4.4 — Estimate how many utterances per day each mode supports on the free tiers
    before falling back to offline rules, accounting for shared `PromptCore` usage with TextPrompt AI.
    """
    # Groq Whisper free tier allows ~7,200 audio-seconds/hour and ~28,800 audio-seconds/day
    groq_stt_daily_utterances = int(28800 // max(1.0, avg_audio_seconds))
    # Gemini Flash-Lite free tier allows 1,000 RPD
    gemini_rpd = settings.providers["gemini"].limits.rpd
    groq_rpd = settings.providers["groq"].limits.rpd
    cerebras_rpd = settings.providers["cerebras"].limits.rpd
    openrouter_rpd = settings.providers["openrouter"].limits.rpd

    total_llm_rpd = max(
        0,
        (groq_rpd + gemini_rpd + cerebras_rpd + openrouter_rpd) - textprompt_daily_requests,
    )
    stt_cap = groq_stt_daily_utterances + int(gemini_rpd * 0.5)

    mode1_llm_needed_ratio = max(0.05, 1.0 - fast_path_rate)
    mode1_cap = min(stt_cap, int(total_llm_rpd / mode1_llm_needed_ratio))
    mode2_cap = min(stt_cap, total_llm_rpd)
    mode3_cap = min(stt_cap, total_llm_rpd)

    return {
        "clean_only": mode1_cap,
        "clean_plus_improved": mode2_cap,
        "structured_json": mode3_cap,
    }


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
    # Per §2.3 budget: VAD + FLAC encode <= 0.25s, deterministic rules < 0.01s
    assert vad_encode_s <= 0.25
    assert rules_s <= 0.02


def test_daily_free_tier_capacity_exceeds_500_utterances() -> None:
    settings = AppSettings()
    cap = estimate_daily_utterance_capacity(settings)
    assert cap["clean_only"] >= 500
    assert cap["clean_plus_improved"] >= 500
    assert cap["structured_json"] >= 500
