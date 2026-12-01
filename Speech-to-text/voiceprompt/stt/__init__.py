"""
Speech-to-text backends, hallucination guards, confidence signal extraction, and STT router.
"""

from voiceprompt.stt.base import (
    STTAuthError,
    STTBackend,
    STTError,
    STTRateLimitError,
    STTTimeoutError,
    STTUnavailableError,
    SegmentInfo,
    SingleCallResult,
    TranscriptResult,
    WordConfidence,
    build_vocab_prompt,
)
from voiceprompt.stt.guards import apply_stt_guards
from voiceprompt.stt.router import STTRouter
from voiceprompt.stt.signals import compute_stt_signals

__all__ = [
    "STTAuthError",
    "STTBackend",
    "STTError",
    "STTRateLimitError",
    "STTRouter",
    "STTTimeoutError",
    "STTUnavailableError",
    "SegmentInfo",
    "SingleCallResult",
    "TranscriptResult",
    "WordConfidence",
    "apply_stt_guards",
    "build_vocab_prompt",
    "compute_stt_signals",
]
