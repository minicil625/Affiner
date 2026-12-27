"""
Groq Cloud Whisper STT backend (`whisper-large-v3-turbo`) — default Track A STT (Task 1.2).
Sends in-memory 16 kHz mono FLAC audio to `POST /openai/v1/audio/transcriptions` with
`response_format="verbose_json"` and a vocabulary prompt (<= 224 tokens).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Final

import httpx
import numpy as np
from promptcore.llm.net import ConnectionManager
from promptcore.secrets import get as get_secret

from voiceprompt.stt.base import (
    SegmentInfo,
    STTAuthError,
    STTError,
    STTRateLimitError,
    STTTimeoutError,
    STTUnavailableError,
    TranscriptResult,
)
from voiceprompt.vad import SAMPLE_RATE, detect_audio_format, encode_flac

logger = logging.getLogger(__name__)

GROQ_STT_TIMEOUT_S: Final[float] = 4.0
_DURATION_FULL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+$",
    re.IGNORECASE,
)
_DURATION_PART_RE: Final[re.Pattern[str]] = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)


def _parse_retry_after(headers: httpx.Headers | dict[str, str]) -> float:
    raw = headers.get("retry-after") or headers.get("x-ratelimit-reset-requests")
    if not raw:
        return 60.0
    s = raw.strip()
    try:
        return max(1.0, float(s))
    except ValueError:
        pass
    if not _DURATION_FULL_RE.match(s):
        return 60.0
    parts = _DURATION_PART_RE.findall(s)
    if not parts:
        return 60.0
    total = 0.0
    for val_s, unit in parts:
        val = float(val_s)
        u = unit.lower()
        if u == "ms":
            total += val / 1000.0
        elif u == "s":
            total += val
        elif u == "m":
            total += val * 60.0
        elif u == "h":
            total += val * 3600.0
    return max(1.0, total)


class GroqWhisperBackend:
    """
    Cloud STT backend using Groq's OpenAI-compatible `/audio/transcriptions` endpoint.
    Reuses the persistent HTTP/2 `ConnectionManager` client for `groq`.
    """

    name: str = "groq"

    def __init__(
        self,
        model: str = "whisper-large-v3-turbo",
        conn_manager: ConnectionManager | None = None,
        timeout_s: float = GROQ_STT_TIMEOUT_S,
    ) -> None:
        self.model = model
        self.conn_manager = conn_manager or ConnectionManager()
        self.timeout_s = timeout_s

    def healthy(self) -> bool:
        return bool(get_secret("groq"))

    def prewarm(self) -> bool:
        """Warm the Groq TLS connection on push-to-talk key press only when idle (§4.7)."""
        self.conn_manager.prewarm_if_idle("groq", background=True)
        return True

    def transcribe(
        self,
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        sample_rate: int = SAMPLE_RATE,
    ) -> TranscriptResult:
        api_key = get_secret("groq")
        if not api_key:
            raise STTAuthError("Missing API key for provider 'groq'", backend="groq", status_code=401)

        if isinstance(audio, bytes):
            audio_bytes = audio
            audio_seconds = 0.0
        else:
            arr = np.asarray(audio, dtype=np.float32).reshape(-1)
            audio_seconds = float(arr.size / max(1, sample_rate))
            audio_bytes = encode_flac(arr, sample_rate=sample_rate)

        filename, mime_type = detect_audio_format(audio_bytes)
        data: dict[str, Any] = {
            "model": self.model,
            "language": "en",
            "temperature": "0",
            "response_format": "verbose_json",
        }
        if vocab_prompt.strip():
            data["prompt"] = vocab_prompt.strip()[:896]

        files = {
            "file": (filename, audio_bytes, mime_type),
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
        }

        client = self.conn_manager.get_client("groq")
        t0 = time.perf_counter()
        try:
            resp = client.post(
                "/audio/transcriptions",
                data=data,
                files=files,
                headers=headers,
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise STTTimeoutError(f"Groq Whisper timed out: {exc}", backend="groq") from exc
        except httpx.HTTPError as exc:
            raise STTUnavailableError(f"Groq Whisper network error: {exc}", backend="groq") from exc

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}

        if resp.status_code in (401, 403):
            raise STTAuthError(
                f"Groq authentication failed ({resp.status_code})",
                backend="groq",
                status_code=resp.status_code,
            )
        if resp.status_code == 429:
            raise STTRateLimitError(
                "Groq STT rate limit exceeded (429)",
                backend="groq",
                retry_after_s=_parse_retry_after(resp.headers),
                headers=resp_headers,
            )
        if resp.status_code == 404:
            raise STTUnavailableError(
                f"Groq STT model {self.model!r} not found (404)",
                backend="groq",
                status_code=404,
            )
        if resp.status_code >= 400:
            raise STTUnavailableError(
                f"Groq STT HTTP {resp.status_code}: {resp.text[:200]}",
                backend="groq",
                status_code=resp.status_code,
            )

        self.conn_manager.touch("groq")

        try:
            body = resp.json()
        except Exception as exc:
            raise STTError(f"Invalid JSON from Groq Whisper: {exc}", backend="groq") from exc

        text = str(body.get("text") or "").strip()
        duration = float(body.get("duration") or audio_seconds)
        raw_segments = body.get("segments") or []
        segments: list[SegmentInfo] = []
        for s in raw_segments:
            if not isinstance(s, dict):
                continue
            avg_lp = s.get("avg_logprob")
            no_sp = s.get("no_speech_prob")
            segments.append(
                SegmentInfo(
                    text=str(s.get("text") or ""),
                    start=float(s.get("start") or 0.0),
                    end=float(s.get("end") or 0.0),
                    avg_logprob=float(avg_lp if avg_lp is not None else -0.2),
                    no_speech_prob=float(no_sp if no_sp is not None else 0.0),
                )
            )

        return TranscriptResult(
            text=text,
            segments=segments,
            word_confidences=[],
            backend="groq",
            model=self.model,
            ms=elapsed_ms,
            audio_seconds=duration,
            headers=resp_headers,
        )
