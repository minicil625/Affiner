"""
Task 0.3 & Task 0.4 — `Speech-to-text/scripts/check_stt.py`
Verifies configured STT providers (Groq Whisper, Gemini Audio, and optional local `faster-whisper`),
measures real transcription latency (p50/p95) on 2 s / 10 s (or `--bench` 5 s / 10 s / 20 s) audio clips,
inspects rate-limit headers, and writes `stt_benchmark_results.md`.
"""

from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path
from typing import Any

import numpy as np

from promptcore.secrets import get as get_secret
from voiceprompt.config import AppSettings, load_app_settings
from voiceprompt.stt.gemini_audio import GeminiAudioBackend
from voiceprompt.stt.groq_whisper import GroqWhisperBackend
from voiceprompt.stt.local_light import LocalWhisperBackend, is_faster_whisper_installed
from voiceprompt.vad import SAMPLE_RATE


def _synthesize_test_clip(duration_s: float) -> np.ndarray:
    """Generate a clean voice-band harmonic test waveform of `duration_s` seconds at 16 kHz."""
    t = np.linspace(0.0, duration_s, int(SAMPLE_RATE * duration_s), endpoint=False, dtype=np.float32)
    wave = 0.15 * np.sin(2.0 * np.pi * 220.0 * t) + 0.08 * np.sin(2.0 * np.pi * 440.0 * t)
    return wave.astype(np.float32)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, round((pct / 100.0) * (len(s) - 1))))
    return s[idx]


def check_and_benchmark_stt(
    settings: AppSettings | None = None,
    bench_mode: bool = False,
    output_md_path: Path | None = None,
) -> dict[str, Any]:
    cfg = settings or load_app_settings()
    durations = [5.0, 10.0, 20.0] if bench_mode else [2.0, 10.0]
    clips = {f"{int(d)}s": _synthesize_test_clip(d) for d in durations}

    print("=====================================================================")
    print("  VoicePrompt AI — Speech-to-Text Provider Check & Latency Benchmark ")
    print("=====================================================================\n")

    backends: list[tuple[str, Any]] = []
    if get_secret("groq"):
        backends.append(("groq", GroqWhisperBackend(model=cfg.stt.groq_model)))
        print(f"[✓] groq          : API key found (model={cfg.stt.groq_model})")
    else:
        print("[-] groq          : Skipped (no API key in 'PromptCore' keyring)")

    if get_secret("gemini"):
        backends.append(("gemini", GeminiAudioBackend(model=cfg.stt.gemini_model)))
        print(f"[✓] gemini        : API key found (model={cfg.stt.gemini_model})")
    else:
        print("[-] gemini        : Skipped (no API key in 'PromptCore' keyring)")

    if is_faster_whisper_installed():
        backends.append(
            (
                "local_light",
                LocalWhisperBackend(
                    model_name=cfg.stt.resolved_local_model(),
                    device=cfg.stt.local_device,
                ),
            )
        )
        print(f"[✓] local_light   : faster-whisper installed (model={cfg.stt.resolved_local_model()})")
    else:
        print("[-] local_light   : Skipped (faster-whisper not installed; run 'uv sync --extra local-stt')")

    rows: list[dict[str, Any]] = []
    try:
        for name, backend in backends:
            latencies: list[float] = []
            last_headers: dict[str, str] = {}
            for label, clip in clips.items():
                try:
                    res = backend.transcribe(clip, vocab_prompt="FastAPI, PostgreSQL, Pydantic, kubectl")
                    latencies.append(res.ms)
                    if res.headers:
                        last_headers.update(res.headers)
                    print(f"    -> {name:<12} [{label}]: {res.ms:.0f} ms | transcript={res.text!r}")
                except Exception as exc:
                    print(f"    [!] {name:<12} [{label}] failed: {exc}")

            if latencies:
                p50 = statistics.median(latencies)
                p95 = _percentile(latencies, 95.0)
                rem_req = last_headers.get("x-ratelimit-remaining-requests", "n/a")
                rem_sec = last_headers.get("x-ratelimit-remaining-audio-seconds", "n/a")
                rows.append(
                    {
                        "backend": name,
                        "model": getattr(backend, "model", getattr(backend, "model_name", "")),
                        "p50_ms": round(p50, 1),
                        "p95_ms": round(p95, 1),
                        "rem_requests": rem_req,
                        "rem_audio_seconds": rem_sec,
                    }
                )
    finally:
        for _, backend in backends:
            close_fn = getattr(backend, "close", None)
            if callable(close_fn):
                close_fn()
            conn_mgr = getattr(backend, "conn_manager", None)
            if conn_mgr is not None and hasattr(conn_mgr, "close_all"):
                conn_mgr.close_all()

    md_path = output_md_path or Path("stt_benchmark_results.md")
    lines = [
        "# Speech-to-Text Provider Benchmark Results",
        "",
        f"Generated: `{time.strftime('%Y-%m-%d %H:%M:%S')}`",
        "",
        "| Backend | Model | Latency p50 (ms) | Latency p95 (ms) | Remaining Requests | Remaining Audio Secs |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['backend']}` | `{r['model']}` | {r['p50_ms']} | {r['p95_ms']} | "
            f"{r['rem_requests']} | {r['rem_audio_seconds']} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n[✓] Wrote STT benchmark report to: {md_path.resolve()}")
    return {"rows": rows, "report_path": str(md_path)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Check and benchmark VoicePrompt STT providers")
    parser.add_argument("--bench", action="store_true", help="Benchmark on 5s, 10s, and 20s clips")
    args = parser.parse_args()
    check_and_benchmark_stt(bench_mode=args.bench)


if __name__ == "__main__":
    main()
