"""
Low-latency microphone recorder with a 300 ms pre-roll ring buffer, 200 ms post-roll,
live RMS level meter, incremental chunk extraction, and automatic stream recovery on
microphone disconnect or default-device change (Task 1.1, Task 1.4, Task 6.1).
"""

from __future__ import annotations

import bisect
import collections
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any, Final

import numpy as np

from voiceprompt.config import RecordingConfig
from voiceprompt.vad import FRAME_SAMPLES, SAMPLE_RATE

logger = logging.getLogger(__name__)

BLOCK_DURATION_MS: Final[float] = (FRAME_SAMPLES / SAMPLE_RATE) * 1000.0  # 32 ms


class AudioRecorder:
    """
    Manages a persistent 16 kHz mono `float32` `sounddevice.InputStream` with a ring buffer
    so the first and last syllables of push-to-talk utterances are never clipped.
    """

    def __init__(
        self,
        config: RecordingConfig | None = None,
        on_level: Callable[[float], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config or RecordingConfig()
        self.on_level = on_level
        self.on_error = on_error

        self._pre_roll_blocks = max(1, round(self.config.pre_roll_ms / BLOCK_DURATION_MS))
        self._ring_buffer: collections.deque[np.ndarray] = collections.deque(
            maxlen=self._pre_roll_blocks
        )
        self._active_frames: list[np.ndarray] = []
        self._active_chunk_ends: list[int] = []
        self._total_recorded_samples: int = 0
        self._popped_any_prefix: bool = False
        self._recording = False
        self._session_id: int = 0
        self._lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._stream: Any = None
        self._stream_healthy = False

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def current_session_id(self) -> int:
        with self._lock:
            return self._session_id

    def update_config(self, new_config: RecordingConfig) -> None:
        device_changed = new_config.device != self.config.device
        self.config = new_config
        self._pre_roll_blocks = max(1, round(self.config.pre_roll_ms / BLOCK_DURATION_MS))
        with self._lock:
            self._ring_buffer = collections.deque(
                self._ring_buffer,
                maxlen=self._pre_roll_blocks,
            )
        if device_changed:
            with self._stream_lock:
                has_stream = self._stream is not None
            if has_stream:
                self.reopen_stream()

    def ensure_stream(self) -> bool:
        """Open (or reopen after device disconnect) the persistent 16 kHz InputStream (Task 6.1)."""
        with self._stream_lock:
            if self._stream is not None and self._stream_healthy:
                with contextlib.suppress(Exception):
                    if bool(self._stream.active):
                        return True

        return self.reopen_stream()

    def reopen_stream(self) -> bool:
        with self._stream_lock:
            self._close_stream_locked()
            try:
                import sounddevice as sd

                dev = None if self.config.device in ("default", "", None) else self.config.device
                stream = sd.InputStream(
                    samplerate=SAMPLE_RATE,
                    channels=1,
                    dtype="float32",
                    blocksize=FRAME_SAMPLES,
                    device=dev,
                    callback=self._audio_callback,
                )
                stream.start()
                self._stream = stream
                self._stream_healthy = True
                logger.debug("Opened sounddevice InputStream (16 kHz mono, blocksize=%d)", FRAME_SAMPLES)
                return True
            except Exception as exc:
                self._stream_healthy = False
                logger.warning("Could not open microphone stream: %s", exc)
                on_error = self.on_error
        if on_error:
            with contextlib.suppress(Exception):
                on_error("Microphone unavailable — check audio device")
        return False

    def _close_stream_locked(self) -> None:
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None
        self._stream_healthy = False

    def close_stream(self) -> None:
        with self._stream_lock:
            self._close_stream_locked()

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.debug("sounddevice callback status: %s", status)
        block = np.asarray(indata[:, 0] if indata.ndim > 1 else indata, dtype=np.float32).copy()
        self.feed_block(block)

    def feed_block(self, block: np.ndarray) -> None:
        """
        Feed a single 1-D `float32` audio block into the ring buffer or active recording.
        Exposed as a public method so tests can deterministically feed synthetic audio blocks
        without requiring a physical microphone.
        """
        arr = np.asarray(block, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return

        max_samples = int(self.config.max_seconds * SAMPLE_RATE)
        is_rec = False
        with self._lock:
            if self._recording:
                is_rec = True
                remaining = max_samples - self._total_recorded_samples
                if remaining > 0:
                    clipped = arr[:remaining]
                    self._active_frames.append(clipped)
                    prev_end = self._active_chunk_ends[-1] if self._active_chunk_ends else 0
                    self._active_chunk_ends.append(prev_end + clipped.size)
                    self._total_recorded_samples += clipped.size
            else:
                self._ring_buffer.append(arr)

        if is_rec and self.on_level is not None:
            rms = float(np.sqrt(np.mean(np.square(arr)) + 1e-12))
            level = min(1.0, rms * 8.0)
            with contextlib.suppress(Exception):
                self.on_level(level)

    def start(self, *, require_stream: bool = False) -> bool:
        """
        Begin recording, prepending the ~300 ms pre-roll ring buffer (Task 1.1).
        When `require_stream=True`, returns `False` without entering recording state if
        the microphone `InputStream` cannot be opened.
        """
        stream_ok = self.ensure_stream()
        if require_stream and not stream_ok:
            return False
        with self._lock:
            if self._recording:
                return True
            self._session_id += 1
            self._active_frames = list(self._ring_buffer)
            self._ring_buffer.clear()
            ends: list[int] = []
            running = 0
            for chunk in self._active_frames:
                running += chunk.size
                ends.append(running)
            self._active_chunk_ends = ends
            self._total_recorded_samples = running
            self._popped_any_prefix = False
            self._recording = True
        return True

    def cancel(self) -> None:
        """Abort an in-progress recording without returning audio (e.g. Ctrl+Win+<other key>)."""
        with self._lock:
            self._session_id += 1
            self._recording = False
            self._active_frames.clear()
            self._active_chunk_ends.clear()
            self._total_recorded_samples = 0
            self._popped_any_prefix = False

    def peek_active_audio(self, expected_session_id: int | None = None) -> np.ndarray:
        """Return a copy of currently accumulated active recording samples without holding the lock during concat."""
        with self._lock:
            if not self._recording or not self._active_frames:
                return np.zeros(0, dtype=np.float32)
            if expected_session_id is not None and self._session_id != expected_session_id:
                return np.zeros(0, dtype=np.float32)
            frames = list(self._active_frames)
        return np.concatenate(frames).astype(np.float32, copy=False)

    def peek_active_slice(
        self,
        start_sample: int,
        *,
        expected_session_id: int | None = None,
    ) -> tuple[np.ndarray, int]:
        """
        Return `(new_samples, total_active_samples)` starting from `start_sample` in `O(log N)`
        lock hold time, concatenating only newly arrived chunks *outside* the PortAudio callback lock.
        """
        start = max(0, start_sample)
        with self._lock:
            if not self._recording or not self._active_frames:
                return np.zeros(0, dtype=np.float32), 0
            if expected_session_id is not None and self._session_id != expected_session_id:
                return np.zeros(0, dtype=np.float32), 0
            total = self._active_chunk_ends[-1]
            if start >= total:
                return np.zeros(0, dtype=np.float32), total
            first_idx = bisect.bisect_right(self._active_chunk_ends, start)
            chunk_start_offset = self._active_chunk_ends[first_idx - 1] if first_idx > 0 else 0
            slice_frames = list(self._active_frames[first_idx:])
        if not slice_frames:
            return np.zeros(0, dtype=np.float32), total
        combined = np.concatenate(slice_frames).astype(np.float32, copy=False)
        trim_front = start - chunk_start_offset
        if trim_front > 0:
            combined = combined[trim_front:]
        return combined, total

    def pop_prefix_samples(
        self,
        num_samples: int,
        *,
        expected_session_id: int | None = None,
    ) -> np.ndarray:
        """
        Remove and return the first `num_samples` from the active recording buffer
        for incremental STT (Task 1.4) while recording continues uninterrupted.
        When `expected_session_id` is supplied, refuses to pop if recording has stopped
        or moved to a newer session.
        """
        if num_samples <= 0:
            return np.zeros(0, dtype=np.float32)
        with self._lock:
            if expected_session_id is not None and (
                not self._recording or self._session_id != expected_session_id
            ):
                return np.zeros(0, dtype=np.float32)
            if not self._active_frames:
                return np.zeros(0, dtype=np.float32)
            combined = np.concatenate(self._active_frames).astype(np.float32, copy=False)
            if num_samples >= combined.size:
                self._active_frames = []
                self._active_chunk_ends = []
                prefix = combined
            else:
                prefix = combined[:num_samples]
                tail = combined[num_samples:]
                self._active_frames = [tail]
                self._active_chunk_ends = [tail.size]
            if prefix.size > 0:
                self._popped_any_prefix = True
            return prefix

    def stop(self, apply_post_roll: bool = True) -> np.ndarray:
        """
        Wait `post_roll_ms` (200 ms) so the final syllable isn't clipped, stop recording,
        and return the 1-D `float32` waveform. Clips shorter than `min_seconds` (0.3 s)
        return an empty array unless an incremental prefix was already popped for this utterance.
        """
        with self._stream_lock:
            has_stream = self._stream is not None
        if apply_post_roll and self.config.post_roll_ms > 0 and has_stream:
            time.sleep(self.config.post_roll_ms / 1000.0)

        with self._lock:
            self._session_id += 1
            self._recording = False
            frames = self._active_frames
            self._active_frames = []
            self._active_chunk_ends = []
            self._total_recorded_samples = 0
            popped_any = self._popped_any_prefix
            self._popped_any_prefix = False

        if not frames:
            return np.zeros(0, dtype=np.float32)

        audio = np.concatenate(frames).astype(np.float32, copy=False)
        min_samples = int(self.config.min_seconds * SAMPLE_RATE)
        if not popped_any and audio.size < min_samples:
            logger.debug(
                "Discarding short audio clip (%.2fs < %.2fs)",
                audio.size / SAMPLE_RATE,
                self.config.min_seconds,
            )
            return np.zeros(0, dtype=np.float32)

        max_samples = int(self.config.max_seconds * SAMPLE_RATE)
        if audio.size > max_samples:
            audio = audio[:max_samples]

        return audio
