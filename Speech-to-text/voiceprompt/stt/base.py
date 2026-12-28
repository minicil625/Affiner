"""
STTBackend protocol, `TranscriptResult`, `SingleCallResult`, and normalized STT exceptions (Task 1.2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import numpy as np


@dataclass
class SegmentInfo:
    """Whisper segment metadata used for hallucination guards and confidence signals."""

    text: str
    start: float = 0.0
    end: float = 0.0
    avg_logprob: float = -0.2
    no_speech_prob: float = 0.0


@dataclass
class WordConfidence:
    """Per-word confidence score from local faster-whisper or word-level timestamps."""

    word: str
    probability: float = 1.0


@dataclass
class TranscriptResult:
    """Standardized output of any `STTBackend.transcribe()` call."""

    text: str
    segments: list[SegmentInfo] = field(default_factory=list)
    word_confidences: list[WordConfidence] = field(default_factory=list)
    backend: str = "groq"
    model: str = ""
    ms: float = 0.0
    audio_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class SingleCallResult:
    """Returned by Gemini single-call audio-to-refined-prompt mode (Task 3.3)."""

    transcript: str
    output: str
    backend: str = "gemini"
    model: str = ""
    ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    headers: dict[str, str] = field(default_factory=dict)


class STTError(Exception):
    """Base normalized exception for STT backends."""

    def __init__(self, message: str, backend: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.backend = backend
        self.status_code = status_code


class STTAuthError(STTError):
    """HTTP 401 / 403 or missing API key."""


class STTRateLimitError(STTError):
    """HTTP 429 rate-limit exceeded."""

    def __init__(
        self,
        message: str,
        backend: str = "",
        retry_after_s: float = 60.0,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message, backend=backend, status_code=429)
        self.retry_after_s = retry_after_s
        self.headers = headers or {}


class STTUnavailableError(STTError):
    """HTTP 5xx, 404 model missing, network outage, or local STT package not installed."""


class STTTimeoutError(STTError):
    """Request timed out."""


@runtime_checkable
class STTBackend(Protocol):
    """Protocol implemented by `GroqWhisperBackend`, `GeminiAudioBackend`, and `LocalWhisperBackend`."""

    name: str

    def transcribe(
        self,
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        sample_rate: int = 16000,
    ) -> TranscriptResult: ...

    def healthy(self) -> bool: ...


def build_vocab_prompt(
    canonical_terms: list[str],
    context_tail: str = "",
    max_tokens: int = 200,
) -> str:
    """
    Build a concise Whisper `prompt` string <= 224 tokens combining optional continuity
    context from the previous incremental segment (~30 words) and canonical vocabulary terms.
    """
    max_chars = max_tokens * 4  # ~4 chars per token
    parts: list[str] = []
    used_chars = 0

    if context_tail.strip():
        tail_words = context_tail.strip().split()[-30:]
        tail_str = " ".join(tail_words)
        parts.append(tail_str)
        used_chars += len(tail_str) + 2

    vocab_items: list[str] = []
    seen: set[str] = set()
    for term in canonical_terms:
        clean = term.strip()
        if not clean or clean.lower() in seen:
            continue
        seen.add(clean.lower())
        cost = len(clean) + 2
        if used_chars + cost > max_chars:
            break
        vocab_items.append(clean)
        used_chars += cost

    if vocab_items:
        parts.append(", ".join(vocab_items))

    return " — ".join(parts)
