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
import os
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Final

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE: Final[int] = 16000
FRAME_SAMPLES: Final[int] = 512  # 32 ms @ 16 kHz (Silero VAD standard window size)
FRAME_MS: Final[float] = (FRAME_SAMPLES / SAMPLE_RATE) * 1000.0
SILERO_CONTEXT_SAMPLES: Final[int] = 64  # 64-sample context window @ 16 kHz (Silero VAD v5)


def _default_silero_onnx_paths() -> list[Path]:
    """Candidate filesystem locations for standalone `silero_vad.onnx` (~2 MB, no PyTorch)."""
    paths: list[Path] = []
    env_path = os.environ.get("SILERO_VAD_ONNX_PATH")
    if env_path:
        paths.append(Path(env_path))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        paths.append(mp / "silero_vad.onnx")
        paths.append(mp / "models" / "silero_vad.onnx")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        paths.append(exe_dir / "silero_vad.onnx")
        paths.append(exe_dir / "models" / "silero_vad.onnx")
    here = Path(__file__).resolve().parent
    paths.append(here / "assets" / "silero_vad.onnx")
    paths.append(here.parent / "models" / "silero_vad.onnx")
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.append(Path(appdata) / "VoicePrompt" / "models" / "silero_vad.onnx")
    else:
        paths.append(Path.home() / ".config" / "VoicePrompt" / "models" / "silero_vad.onnx")
    return paths


class VADProcessor:
    """
    Voice Activity Detector and audio silence trimmer (Task 1.1).
    Runs Silero VAD directly via `onnxruntime.InferenceSession` using pure NumPy
    (thread-safe, no PyTorch dependency), with automatic deterministic energy-gate fallback.
    """

    def __init__(
        self,
        threshold: float = 0.45,
        energy_threshold: float = 0.012,
        max_pause_ms: int = 700,
        target_pause_ms: int = 300,
        pad_ms: int = 96,
        use_silero: bool = True,
        model_path: Path | str | None = None,
    ) -> None:
        self.threshold = threshold
        self.energy_threshold = energy_threshold
        self.max_pause_ms = max_pause_ms
        self.target_pause_ms = target_pause_ms
        self.pad_ms = pad_ms
        self._use_silero = use_silero
        self._model_path = Path(model_path) if model_path is not None else None
        self._ort_session: Any = None
        self._ort_input_names: set[str] = set()
        self._silero_failed = False
        self._lock = threading.Lock()

    def _resolve_onnx_path(self) -> Path | None:
        if self._model_path is not None:
            return self._model_path if self._model_path.exists() else None
        for candidate in _default_silero_onnx_paths():
            if candidate.exists():
                return candidate
        return None

    def _get_ort_session(self) -> Any:
        if not self._use_silero or self._silero_failed:
            return None
        if self._ort_session is not None:
            return self._ort_session
        with self._lock:
            if self._ort_session is not None:
                return self._ort_session
            if self._silero_failed:
                return None
            onnx_path = self._resolve_onnx_path()
            if onnx_path is None:
                logger.info(
                    "silero_vad.onnx not found (run setup.ps1 to download); "
                    "falling back to deterministic NumPy energy VAD."
                )
                self._silero_failed = True
                return None
            try:
                import onnxruntime as ort

                opts = ort.SessionOptions()
                opts.inter_op_num_threads = 1
                opts.intra_op_num_threads = 1
                session = ort.InferenceSession(
                    str(onnx_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                self._ort_input_names = {inp.name for inp in session.get_inputs()}
                self._ort_session = session
                return self._ort_session
            except Exception as exc:
                logger.debug("Silero ONNX Runtime session unavailable (%s); using NumPy energy VAD.", exc)
                self._silero_failed = True
                return None

    def _run_silero_onnx(
        self,
        session: Any,
        frames: np.ndarray,
        sample_rate: int,
    ) -> list[float]:
        """
        Run pure-NumPy Silero VAD ONNX inference with per-call local RNN state so
        concurrent callers (incremental watcher + worker thread) never race on hidden state.
        Supports both Silero v5 (`input`, `state`, `sr`) and v4 (`input`, `h`, `c`, `sr`).
        """
        n_frames = frames.shape[0]
        sr_arr = np.array(sample_rate, dtype=np.int64)
        probs: list[float] = []

        if "state" in self._ort_input_names:
            # Silero VAD v5 ONNX signature: input=(1, 576), state=(2, 1, 128), sr=int64
            state = np.zeros((2, 1, 128), dtype=np.float32)
            context = np.zeros((1, SILERO_CONTEXT_SAMPLES), dtype=np.float32)
            for i in range(n_frames):
                chunk = frames[i].reshape(1, FRAME_SAMPLES)
                inp = np.concatenate([context, chunk], axis=1).astype(np.float32, copy=False)
                out, state = session.run(None, {"input": inp, "state": state, "sr": sr_arr})
                context = chunk[:, -SILERO_CONTEXT_SAMPLES:]
                probs.append(float(np.asarray(out).reshape(-1)[0]))
            return probs

        # Silero VAD v4 ONNX signature: input=(1, 512), h=(2, 1, 64), c=(2, 1, 64), sr=int64
        h = np.zeros((2, 1, 64), dtype=np.float32)
        c = np.zeros((2, 1, 64), dtype=np.float32)
        for i in range(n_frames):
            chunk = frames[i].reshape(1, FRAME_SAMPLES).astype(np.float32, copy=False)
            out, h, c = session.run(None, {"input": chunk, "sr": sr_arr, "h": h, "c": c})
            probs.append(float(np.asarray(out).reshape(-1)[0]))
        return probs

    def frame_speech_probabilities(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
    ) -> list[float]:
        """
        Compute per-frame (512-sample / 32 ms @ 16 kHz) speech probability in `[0.0, 1.0]`.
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

        session = self._get_ort_session()
        if session is not None and sample_rate == SAMPLE_RATE:
            try:
                return self._run_silero_onnx(session, frames, sample_rate)
            except Exception as exc:
                logger.debug("Silero ONNX inference fallback to energy VAD: %s", exc)
                self._silero_failed = True

        # Deterministic NumPy RMS fallback
        probs: list[float] = []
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
        frame_ms = (FRAME_SAMPLES / max(1, sample_rate)) * 1000.0
        min_frames = max(1, round(min_speech_ms / frame_ms))
        return speech_frames >= min_frames

    def _trim_with_probs(
        self,
        arr: np.ndarray,
        probs: list[float],
        sample_rate: int,
    ) -> np.ndarray:
        is_speech = [p >= self.threshold for p in probs]
        if not any(is_speech):
            return np.zeros(0, dtype=np.float32)

        n_frames = len(is_speech)
        frame_ms = (FRAME_SAMPLES / max(1, sample_rate)) * 1000.0
        pad_frames = max(1, round(self.pad_ms / frame_ms))
        max_pause_frames = max(2, round(self.max_pause_ms / frame_ms))
        target_pause_frames = max(1, round(self.target_pause_ms / frame_ms))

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
                    sil_start_f = f_idx - silence_run
                    if silence_run > max_pause_frames:
                        # Split compressed pause into post-speech decay and pre-onset pad
                        # immediately before the next speech frame so plosives are not clipped.
                        pre_onset_frames = min(pad_frames, max(1, target_pause_frames // 2))
                        post_offset_frames = max(0, target_pause_frames - pre_onset_frames)
                        kept_indices = list(range(sil_start_f, sil_start_f + post_offset_frames))
                        kept_indices.extend(range(f_idx - pre_onset_frames, f_idx))
                    else:
                        kept_indices = list(range(sil_start_f, f_idx))
                    for s_idx in kept_indices:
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
        return self._trim_with_probs(arr, probs, sample_rate)

    def trim_if_speech(
        self,
        audio: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
        min_speech_ms: int = 128,
    ) -> tuple[bool, np.ndarray]:
        """
        Compute VAD probabilities once, returning `(has_speech, trimmed_audio)`.
        Avoids running VAD inference twice on every utterance.
        """
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.15):
            return False, np.zeros(0, dtype=np.float32)
        probs = self.frame_speech_probabilities(arr, sample_rate=sample_rate)
        speech_frames = sum(1 for p in probs if p >= self.threshold)
        frame_ms = (FRAME_SAMPLES / max(1, sample_rate)) * 1000.0
        min_frames = max(1, round(min_speech_ms / frame_ms))
        if speech_frames < min_frames:
            return False, np.zeros(0, dtype=np.float32)
        return True, self._trim_with_probs(arr, probs, sample_rate)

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

        frame_ms = (FRAME_SAMPLES / max(1, sample_rate)) * 1000.0
        min_speech_frames = max(1, round((min_speech_s * 1000.0) / frame_ms))
        min_pause_frames = max(2, round(min_pause_ms / frame_ms))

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
                        split_sample = int(min(arr.size, split_frame * FRAME_SAMPLES))
                        return split_sample
        return None


class IncrementalVADTracker:
    """
    Per-session stateful incremental VAD scanner that evaluates only newly arrived
    512-sample frames on each poll (`O(1)` per poll instead of `O(N^2)` over a long utterance).
    Preserves Silero ONNX RNN hidden state across polls until `reset()` is called after a split.
    """

    def __init__(self, vad: VADProcessor, sample_rate: int = SAMPLE_RATE) -> None:
        self._vad = vad
        self._sample_rate = sample_rate
        self._processed_frames: int = 0
        self._probs: list[float] = []
        self._cumulative_speech: int = 0
        self._pause_run: int = 0
        self._scanned_frames: int = 0
        self._last_scan_params: tuple[float, int] | None = None
        self._v5_state: np.ndarray | None = None
        self._v5_context: np.ndarray | None = None
        self._v4_h: np.ndarray | None = None
        self._v4_c: np.ndarray | None = None

    @property
    def processed_samples(self) -> int:
        return self._processed_frames * FRAME_SAMPLES

    def reset(self) -> None:
        self._processed_frames = 0
        self._probs.clear()
        self._cumulative_speech = 0
        self._pause_run = 0
        self._scanned_frames = 0
        self._last_scan_params = None
        self._v5_state = None
        self._v5_context = None
        self._v4_h = None
        self._v4_c = None

    def _eval_new_frames(self, frames: np.ndarray) -> list[float]:
        n_frames = frames.shape[0]
        if n_frames == 0:
            return []

        session = self._vad._get_ort_session()
        if session is not None and self._sample_rate == SAMPLE_RATE:
            try:
                sr_arr = np.array(self._sample_rate, dtype=np.int64)
                probs: list[float] = []
                if "state" in self._vad._ort_input_names:
                    if self._v5_state is None or self._v5_context is None:
                        self._v5_state = np.zeros((2, 1, 128), dtype=np.float32)
                        self._v5_context = np.zeros((1, SILERO_CONTEXT_SAMPLES), dtype=np.float32)
                    state = self._v5_state
                    context = self._v5_context
                    for i in range(n_frames):
                        chunk = frames[i].reshape(1, FRAME_SAMPLES)
                        inp = np.concatenate([context, chunk], axis=1).astype(np.float32, copy=False)
                        out, state = session.run(None, {"input": inp, "state": state, "sr": sr_arr})
                        context = chunk[:, -SILERO_CONTEXT_SAMPLES:]
                        probs.append(float(np.asarray(out).reshape(-1)[0]))
                    self._v5_state = state
                    self._v5_context = context
                    return probs

                if self._v4_h is None or self._v4_c is None:
                    self._v4_h = np.zeros((2, 1, 64), dtype=np.float32)
                    self._v4_c = np.zeros((2, 1, 64), dtype=np.float32)
                h = self._v4_h
                c = self._v4_c
                for i in range(n_frames):
                    chunk = frames[i].reshape(1, FRAME_SAMPLES).astype(np.float32, copy=False)
                    out, h, c = session.run(None, {"input": chunk, "sr": sr_arr, "h": h, "c": c})
                    probs.append(float(np.asarray(out).reshape(-1)[0]))
                self._v4_h = h
                self._v4_c = c
                return probs
            except Exception as exc:
                logger.debug("Incremental Silero ONNX fallback to energy VAD: %s", exc)
                self._vad._silero_failed = True

        rms_per_frame = np.sqrt(np.mean(np.square(frames), axis=1) + 1e-12)
        probs = []
        for i in range(n_frames):
            rms = float(rms_per_frame[i])
            if rms < self._vad.energy_threshold:
                probs.append(min(0.35, (rms / max(1e-6, self._vad.energy_threshold)) * 0.35))
            else:
                ratio = min(1.0, rms / (self._vad.energy_threshold * 3.0))
                probs.append(0.50 + 0.50 * ratio)
        return probs

    def _scan_for_split(
        self,
        total_samples: int,
        *,
        min_speech_s: float,
        min_pause_ms: int,
    ) -> int | None:
        min_total_samples = int(min_speech_s * self._sample_rate)
        if total_samples < min_total_samples:
            return None

        params = (min_speech_s, min_pause_ms)
        if self._last_scan_params != params:
            self._cumulative_speech = 0
            self._pause_run = 0
            self._scanned_frames = 0
            self._last_scan_params = params

        frame_ms = (FRAME_SAMPLES / max(1, self._sample_rate)) * 1000.0
        min_speech_frames = max(1, round((min_speech_s * 1000.0) / frame_ms))
        min_pause_frames = max(2, round(min_pause_ms / frame_ms))
        threshold = self._vad.threshold

        for idx in range(self._scanned_frames, len(self._probs)):
            prob = self._probs[idx]
            if prob >= threshold:
                self._cumulative_speech += 1
                self._pause_run = 0
            else:
                if self._cumulative_speech >= min_speech_frames:
                    self._pause_run += 1
                    if self._pause_run >= min_pause_frames:
                        split_frame = idx - (self._pause_run // 2)
                        self._scanned_frames = idx + 1
                        return min(total_samples, split_frame * FRAME_SAMPLES)
        self._scanned_frames = len(self._probs)
        return None

    def find_split_delta(
        self,
        new_audio: np.ndarray,
        total_samples: int,
        *,
        min_speech_s: float = 15.0,
        min_pause_ms: int = 500,
    ) -> int | None:
        """
        Evaluate only newly arrived samples starting at `self.processed_samples` (`O(1)` per poll).
        Returns the split sample offset from the start of the active buffer, or `None`.
        """
        if total_samples < self.processed_samples:
            # Buffer shrunk unexpectedly (e.g. external pop/reset); resync on next poll.
            self.reset()
            return None

        arr = np.asarray(new_audio, dtype=np.float32).reshape(-1)
        n_new_frames = arr.size // FRAME_SAMPLES
        if n_new_frames > 0:
            end_sample = n_new_frames * FRAME_SAMPLES
            new_frames = arr[:end_sample].reshape(-1, FRAME_SAMPLES)
            self._probs.extend(self._eval_new_frames(new_frames))
            self._processed_frames += n_new_frames

        return self._scan_for_split(
            total_samples,
            min_speech_s=min_speech_s,
            min_pause_ms=min_pause_ms,
        )

    def find_split(
        self,
        audio: np.ndarray,
        *,
        min_speech_s: float = 15.0,
        min_pause_ms: int = 500,
    ) -> int | None:
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        total_complete_frames = arr.size // FRAME_SAMPLES
        if total_complete_frames < self._processed_frames:
            # Buffer shrunk unexpectedly (e.g. external pop/reset); resync from scratch.
            self.reset()

        if total_complete_frames > self._processed_frames:
            start_sample = self._processed_frames * FRAME_SAMPLES
            end_sample = total_complete_frames * FRAME_SAMPLES
            new_frames = arr[start_sample:end_sample].reshape(-1, FRAME_SAMPLES)
            self._probs.extend(self._eval_new_frames(new_frames))
            self._processed_frames = total_complete_frames

        return self._scan_for_split(
            arr.size,
            min_speech_s=min_speech_s,
            min_pause_ms=min_pause_ms,
        )


def detect_audio_format(audio_bytes: bytes) -> tuple[str, str]:
    """Return `(filename, mime_type)` matching the actual magic header of encoded audio bytes."""
    if len(audio_bytes) >= 4 and audio_bytes[:4] == b"RIFF":
        return "audio.wav", "audio/wav"
    return "audio.flac", "audio/flac"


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
