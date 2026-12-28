"""
Task 1.4 — Incremental STT watcher loop and `IncrementalSegment` model extracted from
`voiceprompt.main` to isolate long-dictation streaming segmentation from orchestrator glue.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from voiceprompt.audio_recorder import AudioRecorder
from voiceprompt.config import STTConfig
from voiceprompt.stt import STTRouter, TranscriptResult, build_vocab_prompt
from voiceprompt.vad import SAMPLE_RATE, IncrementalVADTracker, VADProcessor

logger = logging.getLogger("voiceprompt")


@dataclass(frozen=True)
class IncrementalSegment:
    """Ordered output of an incremental STT chunk: either a transcript or retained audio to retry."""

    transcript: TranscriptResult | None = None
    failed_audio: np.ndarray | None = None


def run_incremental_stt_loop(
    *,
    stop_event: threading.Event,
    results: list[IncrementalSegment],
    results_lock: threading.Lock,
    force_local: bool,
    session_id: int,
    recorder: AudioRecorder,
    vad: VADProcessor,
    stt_router: STTRouter,
    get_stt_config: Callable[[], STTConfig],
    get_vocab_terms: Callable[[], list[str]],
) -> None:
    """
    While recording is active, watch VAD every 250 ms using an `O(N)` stateful
    tracker scoped to `session_id`.
    When >= 15 s of speech followed by a pause >= 500 ms is found, pop that audio prefix
    and transcribe it immediately in the background, passing the last ~30 words as context.
    If transcription fails transiently, retain the popped audio segment in order so
    `process_utterance()` can retry it at utterance end without dropping speech.
    """
    tracker = IncrementalVADTracker(vad, sample_rate=SAMPLE_RATE)
    while not stop_event.wait(timeout=0.25):
        stt_cfg = get_stt_config()
        if not recorder.is_recording or not stt_cfg.incremental:
            continue
        new_audio, total_samples = recorder.peek_active_slice(
            tracker.processed_samples, expected_session_id=session_id
        )
        if total_samples == 0:
            if recorder.current_session_id != session_id:
                break
            continue
        split_idx = tracker.find_split_delta(
            new_audio,
            total_samples,
            min_speech_s=stt_cfg.incremental_min_speech_s,
            min_pause_ms=stt_cfg.incremental_min_pause_ms,
        )
        if split_idx is None or split_idx <= 0:
            continue
        if stop_event.is_set():
            break

        chunk_audio = recorder.pop_prefix_samples(
            split_idx, expected_session_id=session_id
        )
        if chunk_audio.size == 0:
            if recorder.current_session_id != session_id:
                break
            continue
        tracker.reset()

        trimmed = vad.trim(chunk_audio, sample_rate=SAMPLE_RATE)
        if trimmed.size == 0:
            continue

        with results_lock:
            prev_tail = ""
            for seg in reversed(results):
                if seg.transcript is not None and seg.transcript.text.strip():
                    prev_tail = seg.transcript.text
                    break
        v_prompt = build_vocab_prompt(get_vocab_terms(), context_tail=prev_tail)
        try:
            res = stt_router.transcribe(
                trimmed,
                vocab_prompt=v_prompt,
                force_local=force_local,
                sample_rate=SAMPLE_RATE,
            )
            if res.text.strip():
                with results_lock:
                    results.append(IncrementalSegment(transcript=res))
                logger.debug("Incremental STT segment transcribed (%d chars)", len(res.text))
        except Exception as exc:
            logger.warning(
                "Incremental STT segment failed (%s); retaining %.1fs audio for retry.",
                exc,
                trimmed.size / SAMPLE_RATE,
            )
            with results_lock:
                results.append(IncrementalSegment(failed_audio=trimmed))


__all__ = [
    "IncrementalSegment",
    "run_incremental_stt_loop",
]
