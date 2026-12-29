"""
Cloud and custom OpenAI-compatible LLM backends, in-memory daily counters, and sequential failover routing for promptcore.
"""

from promptcore.llm.base import (
    LLMAuthError,
    LLMBackend,
    LLMError,
    LLMGuardAbortedError,
    LLMModelNotFoundError,
    LLMRateLimitError,
    LLMResult,
    LLMServerError,
    LLMTimeoutError,
)
from promptcore.llm.providers import PRESETS, ProviderPreset, get_preset

__all__ = [
    "PRESETS",
    "LLMAuthError",
    "LLMBackend",
    "LLMError",
    "LLMGuardAbortedError",
    "LLMModelNotFoundError",
    "LLMRateLimitError",
    "LLMResult",
    "LLMServerError",
    "LLMTimeoutError",
    "ProviderPreset",
    "get_preset",
]