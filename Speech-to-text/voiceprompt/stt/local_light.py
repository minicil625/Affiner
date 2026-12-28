"""
Optional lightweight local STT backend (`faster-whisper` `base.en` / `small.en`, `int8`)
for offline use, excluded apps, or cloud STT failover (Task 0.4, Task 1.2).
- Strictly restricts models to `base.en` and `small.en` (no heavy models per §2.1).
- Lazy-loaded on first use unless `stt.local_preload: true` so idle RAM stays minimal.
- Extracts per-word probabilities for `compute_stt_signals`.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Final

import numpy as np

from voiceprompt.config import get_voiceprompt_appdata_dir
from voiceprompt.stt.base import (
    SegmentInfo,
    STTUnavailableError,
    TranscriptResult,
    WordConfidence,
)
from voiceprompt.vad import SAMPLE_RATE

logger = logging.getLogger(__name__)

ALLOWED_LOCAL_MODELS: Final[frozenset[str]] = frozenset({"base.en", "small.en"})


def is_faster_whisper_installed() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


class LocalWhisperBackend:
    """
    Lightweight local Whisper backend using `faster-whisper` (`base.en` or `small.en`).
    """

    name: str = "local_light"

    def __init__(
        self,
        model_name: str = "base.en",
        device: str = "cpu",
        preload: bool = False,
        download_root: Path | str | None = None,
    ) -> None:
        if model_name not in ALLOWED_LOCAL_MODELS:
            raise ValueError(
                f"Unsupported local STT model {model_name!r}; only {sorted(ALLOWED_LOCAL_MODELS)} are permitted (§2.1)."
            )
        self.model_name = model_name
        self.device = device.lower()
        self.download_root = (
            Path(download_root)
            if download_root
            else (get_voiceprompt_appdata_dir() / "models")
        )
        self._model: Any = None
        self._loaded_key: tuple[str, str] | None = None
        self._lock = threading.Lock()

        if preload and is_faster_whisper_installed():
            threading.Thread(
                target=self._preload_model,
                daemon=True,
                name="local-whisper-preload",
            ).start()

    def _preload_model(self) -> None:
        try:
            self._ensure_model()
        except Exception as exc:
            logger.warning("Background local STT model preload failed: %s", exc)

    def configure(self, model_name: str, device: str) -> None:
        """Update model/device configuration and invalidate cached model if changed."""
        if model_name not in ALLOWED_LOCAL_MODELS:
            raise ValueError(
                f"Unsupported local STT model {model_name!r}; only {sorted(ALLOWED_LOCAL_MODELS)} are permitted (§2.1)."
            )
        norm_dev = device.lower()
        with self._lock:
            self.model_name = model_name
            self.device = norm_dev
            if self._loaded_key != (model_name, norm_dev):
                self._model = None
                self._loaded_key = None

    def healthy(self) -> bool:
        return is_faster_whisper_installed()

    def _ensure_model(self) -> Any:
        desired = (self.model_name, self.device)
        if self._model is not None and self._loaded_key == desired:
            return self._model
        with self._lock:
            desired = (self.model_name, self.device)
            if self._model is not None and self._loaded_key == desired:
                return self._model
            if not is_faster_whisper_installed():
                raise STTUnavailableError(
                    "Local STT required (install optional extra: uv sync --extra local-stt)",
                    backend="local_light",
                )
            try:
                from faster_whisper import WhisperModel

                self.download_root.mkdir(parents=True, exist_ok=True)
                compute_type = "int8_float16" if self.device == "cuda" else "int8"
                self._model = WhisperModel(
                    self.model_name,
                    device=self.device,
                    compute_type=compute_type,
                    download_root=str(self.download_root),
                )
                self._loaded_key = desired
                logger.info(
                    "Loaded local faster-whisper model %s (%s, %s)",
                    self.model_name,
                    self.device,
                    compute_type,
                )
                return self._model
            except Exception as exc:
                raise STTUnavailableError(
                    f"Failed to load local faster-whisper model ({exc})",
                    backend="local_light",
                ) from exc

    def transcribe(
        self,
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        sample_rate: int = SAMPLE_RATE,
    ) -> TranscriptResult:
        model = self._ensure_model()
        t0 = time.perf_counter()

        if isinstance(audio, bytes):
            import io

            import soundfile as sf

            arr, sr = sf.read(io.BytesIO(audio), dtype="float32")
            if arr.ndim > 1:
                arr = arr[:, 0]
            in_sr = int(sr)
            audio_seconds = float(arr.size / max(1, in_sr))
        else:
            arr = np.asarray(audio, dtype=np.float32).reshape(-1)
            in_sr = int(sample_rate)
            audio_seconds = float(arr.size / max(1, in_sr))

        if in_sr > 0 and in_sr != SAMPLE_RATE and arr.size > 1:
            target_len = max(1, round(arr.size * (SAMPLE_RATE / float(in_sr))))
            old_x = np.linspace(0.0, 1.0, num=arr.size, dtype=np.float64)
            new_x = np.linspace(0.0, 1.0, num=target_len, dtype=np.float64)
            arr = np.interp(new_x, old_x, arr).astype(np.float32)

        beam_size = 5 if self.device == "cuda" else 1
        initial_prompt = vocab_prompt.strip()[:800] if vocab_prompt and vocab_prompt.strip() else None

        try:
            segments_iter, _ = model.transcribe(
                arr,
                language="en",
                beam_size=beam_size,
                without_timestamps=False,
                condition_on_previous_text=False,
                word_timestamps=True,
                initial_prompt=initial_prompt,
            )
            seg_list: list[SegmentInfo] = []
            word_confs: list[WordConfidence] = []
            text_parts: list[str] = []

            for seg in segments_iter:
                seg_text = str(getattr(seg, "text", "")).strip()
                if seg_text:
                    text_parts.append(seg_text)
                seg_list.append(
                    SegmentInfo(
                        text=seg_text,
                        start=float(getattr(seg, "start", 0.0)),
                        end=float(getattr(seg, "end", 0.0)),
                        avg_logprob=float(getattr(seg, "avg_logprob", -0.2)),
                        no_speech_prob=float(getattr(seg, "no_speech_prob", 0.0)),
                    )
                )
                words = getattr(seg, "words", None) or []
                for w in words:
                    w_txt = str(getattr(w, "word", "")).strip()
                    w_prob = float(getattr(w, "probability", 1.0))
                    if w_txt:
                        word_confs.append(WordConfidence(word=w_txt, probability=w_prob))

        except Exception as exc:
            raise STTUnavailableError(f"Local faster-whisper transcription error: {exc}", backend="local_light") from exc

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return TranscriptResult(
            text=" ".join(text_parts).strip(),
            segments=seg_list,
            word_confidences=word_confs,
            backend="local_light",
            model=self.model_name,
            ms=elapsed_ms,
            audio_seconds=audio_seconds,
            headers={},
        )
