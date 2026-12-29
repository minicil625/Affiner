"""
Per-stage Latency Regression Suite (`test_latency.py`):
  - Mode 1 typed fast-path p95 latency < 150 ms.
  - Typed eval fixture deterministic corpus check (`eval_typed.jsonl`).
  - Voice VAD + FLAC encode <= 250 ms and transcript rules <= 20 ms.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

import numpy as np

from affiner.typo import TypoEngine
from affiner.vad import SAMPLE_RATE, VADProcessor, encode_flac
from promptcore.config import CoreSettings
from promptcore.prompt_engine import PromptEngine
from promptcore.rules.pipeline import RulePipeline


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, round(0.95 * (len(s) - 1)))
    return s[idx]


def test_mode1_fast_path_p95_latency_under_150ms(shared_typo_engine: TypoEngine) -> None:
    """Fast-path processing p95 < 0.15 s (150 ms)."""
    vocab_path = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    shorthand_path = Path(__file__).resolve().parent.parent / "shorthand.txt"
    engine = PromptEngine(
        settings=CoreSettings(),
        input_type="typed",
        vocab_path=vocab_path,
        shorthand_path=shorthand_path,
        typo_hook=shared_typo_engine.process_masked_text,
    )

    samples = [
        "um pls fix teh bug in app dot py thx",
        "git checkout dash b feature slash login",
        "use sqlite wait actually postgres",
        "setup fastapi w/ pydantic and nextjs",
        "pls check why teh databse conection fails in `db.py` rn",
        "can u update the authantication middleware w/ jwt validation thx",
        "check https://api.groq.com/openai/v1/models and update `providers.py`",
        "Refactor `get_user_by_id` to use async connection pooling with `asyncpg`.",
        "run pytest dash q double dash maxfail",
        "upgrade from v1.1.0 to v2.0.0-rc1 in pyproject dot toml",
    ]

    latencies_s: list[float] = []
    for i in range(20):
        engine.cache.clear()
        sample = samples[i % len(samples)]
        t0 = time.perf_counter()
        res = engine.process(sample, mode="clean_only")
        elapsed = time.perf_counter() - t0
        assert res.path == "fast"
        latencies_s.append(elapsed)

    p50_s = statistics.median(latencies_s)
    p95_s = _p95(latencies_s)
    assert p95_s < 0.15, f"Expected fast-path p95 < 0.15s, got p50={p50_s:.4f}s p95={p95_s:.4f}s"


def test_eval_typed_corpus_fast_path_coverage(shared_typo_engine: TypoEngine) -> None:
    """Verify deterministic Mode 1 rules run cleanly across the typed eval corpus."""
    corpus_path = Path(__file__).resolve().parent / "fixtures" / "eval_typed.jsonl"
    cases = [json.loads(line) for line in corpus_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(cases) >= 20

    vocab_path = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    shorthand_path = Path(__file__).resolve().parent.parent / "shorthand.txt"
    pipeline = RulePipeline.from_paths(vocab_path, shorthand_path, input_type="typed")

    fast_hits = 0
    for case in cases:
        res = pipeline.run(case["input"], typo_hook=shared_typo_engine.process_masked_text)
        assert res.text.strip() != ""
        if res.signals.can_take_fast_path():
            fast_hits += 1

    assert (fast_hits / len(cases)) >= 0.50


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
    # VAD + FLAC encode <= 0.25s, deterministic rules <= 0.02s
    assert vad_encode_s <= 0.25
    assert rules_s <= 0.02
