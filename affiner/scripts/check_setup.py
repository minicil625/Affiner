"""
Unified setup & connectivity diagnostic CLI for Affiner (`affiner/scripts/check_setup.py`).
Checks configured LLM providers (Groq, Gemini, OpenRouter, custom) and STT backends
(Groq Whisper, Gemini Audio, local faster-whisper) in one command.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np

from affiner.config import load_app_settings
from affiner.stt import STTRouter
from affiner.vad import SAMPLE_RATE
from promptcore.llm.base import LLMError
from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.providers import PRESETS
from promptcore.secrets import get as get_secret


def check_setup(*, live: bool = False, config_path: Path | None = None) -> int:
    """Inspect configured keys/backends and optionally run live ping checks."""
    settings = load_app_settings(config_path)
    base_urls = {n: c.base_url for n, c in settings.providers.items() if c.base_url}
    conn_mgr = ConnectionManager(base_urls=base_urls)
    backend = OpenAICompatibleBackend(conn_manager=conn_mgr)
    stt_router = STTRouter(settings=settings, conn_manager=conn_mgr)

    print("=== Affiner LLM Providers ===")
    ready_llms = 0
    try:
        for name, cfg in settings.providers.items():
            preset = PRESETS.get(name)
            requires_key = preset.requires_api_key if preset else True
            has_key = bool(get_secret(name))
            key_label = "key ok" if has_key else ("optional" if not requires_key else "NO KEY")
            status = "enabled" if cfg.enabled else "disabled"
            extra = ""

            if live and cfg.enabled and (has_key or not requires_key):
                if name == "custom" and not cfg.base_url:
                    extra = " -> SKIP (no base_url)"
                else:
                    t0 = time.perf_counter()
                    try:
                        backend.generate(
                            "Clean the text and return only the cleaned sentence.",
                            "pls fix teh bug",
                            provider=name,
                            model=cfg.models.fast,
                            max_tokens=32,
                            timeout_s=5.0,
                        )
                        ms = (time.perf_counter() - t0) * 1000.0
                        extra = f" -> OK ({ms:.0f} ms, {cfg.models.fast})"
                        ready_llms += 1
                    except LLMError as exc:
                        extra = f" -> FAIL ({exc})"
            elif cfg.enabled and (has_key or (name == "custom" and cfg.base_url)):
                ready_llms += 1

            print(f"  {name:11s} [{status:8s}] ({key_label}){extra}")

        print("\n=== Affiner Voice / STT ===")
        print(f"  voice.enabled={settings.voice.enabled}  profile={settings.stt.profile}")
        for name, stt_b in stt_router.backends.items():
            healthy = stt_b.healthy()
            extra = ""
            if live and healthy and name in ("groq", "gemini"):
                t = np.linspace(0.0, 0.5, SAMPLE_RATE // 2, endpoint=False, dtype=np.float32)
                clip = (0.05 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
                t0 = time.perf_counter()
                try:
                    stt_b.transcribe(clip, sample_rate=SAMPLE_RATE)
                    extra = f" -> OK ({(time.perf_counter() - t0) * 1000:.0f} ms)"
                except Exception as exc:
                    extra = f" -> FAIL ({exc})"
            print(f"  {name:11s} [{'ready' if healthy else 'not ready'}]{extra}")
    finally:
        stt_router.close()
        conn_mgr.close_all()

    return 0 if ready_llms > 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Affiner LLM and STT setup")
    parser.add_argument("--live", action="store_true", help="Send a live test request to enabled providers")
    args = parser.parse_args()
    return check_setup(live=args.live)


if __name__ == "__main__":
    raise SystemExit(main())
