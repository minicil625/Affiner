"""
Silero VAD (ONNX) silence trimming, speech detection, incremental pause splitting,
and in-memory 16 kHz mono FLAC encoding (Task 1.1, Task 1.4).
- Trims leading and trailing silence before uploading to Cloud STT.
- Shortens internal pauses > 700 ms down to 300 ms (~50% smaller uploads, fewer hallucinations).
- When `has_speech(audio)` is False, aborts before any network call (0 quota used).
- Includes a deterministic pure-NumPy RMS/zero-crossing VAD fallback if the Silero ONNX
  runtime model is unavailable in minimal/offline test environments.
"""

from __future__ import annotations

import io
import logging
import threading
import wave
from typing import Any, Final

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE: Final[int] = 16000
FRAME_SAMPLES: Final[int] = 512  # 32 ms @ 16 kHz (Silero VAD standard window size)
FRAME_MS: Final[float] = (FRAME_SAMPLES / SAMPLE_RATE) * 1000.0


class VADProcessor:
    """
    Voice Activity Detector and audio silence trimmer (Task 1.1).
    Uses Silero VAD ONNX (`silero_vad`) when available, with automatic energy-gate fallback.
    """

    def __init__(
        self,
        threshold: float = 0.45,
        energy_threshold: float = 0.012,
        max_pause_ms: int = 700,
        target_pause_ms: int = 300,
        pad_ms: int = 96,
        use_silero: bool = True,
    ) -> None:
        self.threshold = threshold
        self.energy_threshold = energy_threshold
        self.max_pause_ms = max_pause_ms
        self.target_pause_ms = target_pause_ms
        self.pad_ms = pad_ms
        self._use_silero = use_silero
        self._silero_model: Any = None
        self._silero_failed = False
        self._lock = threading.Lock()

    def _get_silero_model(self) -> Any:
        if not self._use_silero or self._silero_failed:
            return None
        if self._silero_model is not None:
            return self._silero_model
        with self._lock:
            if self._silero_model is not None:
                return self._silero_model
            try:
                from silero_vad import load_silero_vad

                self._silero_model = load_silero_vad(onnx=True)
                return self._silero_model
            except Exception as exc:
                logger.debug("Silero VAD ONNX not loaded (%s); using NumPy energy VAD.", exc)
                self._silero_failed = True
                return None

    def frame_speech_probabilities(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
    ) -> list[float]:
        """
        Compute per-frame (512-sample / 32 ms) speech probability in `[0.0, 1.0]`.
        """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return []

        n_frames = max(1, int(np.ceil(arr.size / FRAME_SAMPLES)))
        padded_len = n_frames * FRAME_SAMPLES
        if padded_len > arr.size:
            padded = np.zeros(padded_len, dtype=np.float32)
            padded[: arr.size] = arr
        else:
            padded = arr

        frames = padded.reshape(n_frames, FRAME_SAMPLES)
        rms_per_frame = np.sqrt(np.mean(np.square(frames), axis=1) + 1e-12)

        model = self._get_silero_model()
        if model is not None and sample_rate == SAMPLE_RATE:
            try:
                if hasattr(model, "reset_states"):
                    model.reset_states()
                probs: list[float] = []
                for i in range(n_frames):
                    if rms_per_frame[i] < 1e-4:
                        probs.append(0.0)
                        continue
                    chunk = frames[i]
                    res = model(chunk, sample_rate)
                    val = float(res.item() if hasattr(res, "item") else res)
                    probs.append(val)
                return probs
            except Exception as exc:
                logger.debug("Silero inference fallback to energy VAD: %s", exc)

        # Deterministic NumPy RMS + voice-band zero-crossing fallback
        probs = []
        for i in range(n_frames):
            rms = float(rms_per_frame[i])
            if rms < self.energy_threshold:
                probs.append(min(0.35, (rms / max(1e-6, self.energy_threshold)) * 0.35))
            else:
                ratio = min(1.0, rms / (self.energy_threshold * 3.0))
                probs.append(0.50 + 0.50 * ratio)
        return probs

    def has_speech(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
        min_speech_ms: int = 128,
    ) -> bool:
        """
        Return True if `audio` contains at least `min_speech_ms` of active speech frames.
        """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.15):
            return False
        probs = self.frame_speech_probabilities(arr, sample_rate=sample_rate)
        speech_frames = sum(1 for p in probs if p >= self.threshold)
        min_frames = max(1, int(round(min_speech_ms / FRAME_MS)))
        return speech_frames >= min_frames

    def trim(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
    ) -> np.ndarray:
        """
        Strip leading and trailing silence (keeping `pad_ms` context around speech)
        and compress internal silence stretches > `max_pause_ms` (700 ms) down to
        `target_pause_ms` (300 ms) per Task 1.1.
        Returns an empty array if no speech is detected.
        """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return np.zeros(0, dtype=np.float32)

        probs = self.frame_speech_probabilities(arr, sample_rate=sample_rate)
        is_speech = [p >= self.threshold for p in probs]
        if not any(is_speech):
            return np.zeros(0, dtype=np.float32)

        n_frames = len(is_speech)
        pad_frames = max(1, int(round(self.pad_ms / FRAME_MS)))
        max_pause_frames = max(2, int(round(self.max_pause_ms / FRAME_MS)))
        target_pause_frames = max(1, int(round(self.target_pause_ms / FRAME_MS)))

        first_speech = next(i for i, flag in enumerate(is_speech) if flag)
        last_speech = n_frames - 1 - next(i for i, flag in enumerate(reversed(is_speech)) if flag)

        start_frame = max(0, first_speech - pad_frames)
        end_frame = min(n_frames - 1, last_speech + pad_frames)

        kept_chunks: list[np.ndarray] = []
        silence_run = 0

        for f_idx in range(start_frame, end_frame + 1):
            sample_start = f_idx * FRAME_SAMPLES
            sample_end = min(arr.size, sample_start + FRAME_SAMPLES)
            if sample_start >= arr.size:
                break
            frame_slice = arr[sample_start:sample_end]

            if is_speech[f_idx]:
                if silence_run > 0:
                    allowed_silence = (
                        target_pause_frames if silence_run > max_pause_frames else silence_run
                    )
                    sil_start_f = f_idx - silence_run
                    for s_idx in range(sil_start_f, sil_start_f + allowed_silence):
                        s0 = s_idx * FRAME_SAMPLES
                        s1 = min(arr.size, s0 + FRAME_SAMPLES)
                        if s0 < s1:
                            kept_chunks.append(arr[s0:s1])
                    silence_run = 0
                kept_chunks.append(frame_slice)
            else:
                silence_run += 1

        # Keep trailing pad silence at the end of the utterance
        if silence_run > 0:
            trailing_keep = min(silence_run, pad_frames)
            sil_start_f = (end_frame + 1) - silence_run
            for s_idx in range(sil_start_f, sil_start_f + trailing_keep):
                s0 = s_idx * FRAME_SAMPLES
                s1 = min(arr.size, s0 + FRAME_SAMPLES)
                if s0 < s1:
                    kept_chunks.append(arr[s0:s1])

        if not kept_chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(kept_chunks).astype(np.float32, copy=False)

    def find_incremental_split(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
        min_speech_s: float = 15.0,
        min_pause_ms: int = 500,
    ) -> int | None:
        """
        Task 1.4 — Inspect an active recording buffer for incremental STT segmentation:
        When >= `min_speech_s` of speech has been spoken followed by a pause of >= `min_pause_ms`,
        return the sample index at the midpoint of that pause so the segment can be transcribed
        immediately while the user continues speaking.
        """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        min_total_samples = int(min_speech_s * sample_rate)
        if arr.size < min_total_samples:
            return None

        probs = self.frame_speech_probabilities(arr, sample_rate=sample_rate)
        is_speech = [p >= self.threshold for p in probs]

        min_speech_frames = max(1, int(round((min_speech_s * 1000.0) / FRAME_MS)))
        min_pause_frames = max(2, int(round(min_pause_ms / FRAME_MS)))

        cumulative_speech = 0
        pause_run = 0
        for idx, flag in enumerate(is_speech):
            if flag:
                cumulative_speech += 1
                pause_run = 0
            else:
                if cumulative_speech >= min_speech_frames:
                    pause_run += 1
                    if pause_run >= min_pause_frames:
                        split_frame = idx - (pause_run // 2)
                        split_sample = min(arr.size, split_frame * FRAME_SAMPLES)
                        return split_sample
        return None


def encode_flac(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> bytes:
    """
    Encode 1-D `float32` mono audio into in-memory 16 kHz FLAC bytes (Task 1.1).
    Falls back to in-memory 16-bit PCM WAV if `soundfile` is unavailable.
    """
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    arr = np.clip(arr, -1.0, 1.0)
    buf = io.BytesIO()
    try:
        import soundfile as sf

        sf.write(buf, arr, sample_rate, format="FLAC", subtype="PCM_16")
        return buf.getvalue()
    except Exception as exc:
        logger.debug("soundfile FLAC encode unavailable (%s), using in-memory WAV fallback.", exc)
        buf = io.BytesIO()
        pcm16 = (arr * 32767.0).astype(np.int16)
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16.tobytes())
        return buf.getvalue()
