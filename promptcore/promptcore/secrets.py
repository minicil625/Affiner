"""
Shared API key management using OS keyring (Windows Credential Manager).
Service name is unified as 'PromptCore' so both TextPrompt and VoicePrompt
share keys entered once.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Final

import keyring
from keyring.errors import KeyringError

logger = logging.getLogger(__name__)

SERVICE_NAME: Final[str] = "PromptCore"
_CACHE_TTL_S: Final[float] = 30.0
_ERROR_CACHE_TTL_S: Final[float] = 5.0

KNOWN_PROVIDERS: Final[tuple[str, ...]] = (
    "groq",
    "cerebras",
    "gemini",
    "openrouter",
    "github_models",
    "mistral",
)

ENV_VAR_MAP: Final[dict[str, str]] = {
    "groq": "GROQ_API_KEY",
    "cerebras": "CEREBRAS_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "github_models": "GITHUB_MODELS_TOKEN",
    "mistral": "MISTRAL_API_KEY",
}

_CACHE_LOCK = threading.Lock()
# provider -> (secret_or_none, expires_at_monotonic_ts)
_KEYRING_CACHE: dict[str, tuple[str | None, float]] = {}
_CACHE_GENERATION: int = 0
_IN_REDACT = threading.local()

_BEARER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(Bearer\s+)([^\s\"',;\]\)]+)",
    re.IGNORECASE,
)
_RAW_KEY_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bgsk_[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-or-v1-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bcsk-[A-Za-z0-9_-]{12,}\b"),
)


def clear_cache() -> None:
    """Clear the in-memory keyring lookup cache (call after external key updates / reload)."""
    global _CACHE_GENERATION
    with _CACHE_LOCK:
        _CACHE_GENERATION += 1
        _KEYRING_CACHE.clear()


def _read_keyring_cached(norm_provider: str) -> str | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _KEYRING_CACHE.get(norm_provider)
        if cached is not None and now < cached[1]:
            return cached[0]
        read_gen = _CACHE_GENERATION

    cached_val: str | None = None
    ttl = _CACHE_TTL_S
    try:
        secret = keyring.get_password(SERVICE_NAME, norm_provider)
        if secret and secret.strip():
            cached_val = secret.strip()
    except KeyringError as exc:
        if not getattr(_IN_REDACT, "active", False):
            logger.warning("Keyring read failed for provider '%s': %s", norm_provider, exc)
        # Brief backoff avoids hammering a locked vault on every log line while recovering quickly
        ttl = _ERROR_CACHE_TTL_S

    with _CACHE_LOCK:
        if read_gen == _CACHE_GENERATION:
            _KEYRING_CACHE[norm_provider] = (cached_val, time.monotonic() + ttl)
        else:
            # A concurrent set_key/delete_key/clear_cache ran while reading; prefer fresh cache if present
            fresh = _KEYRING_CACHE.get(norm_provider)
            if fresh is not None and time.monotonic() < fresh[1]:
                return fresh[0]
    return cached_val


def get(provider: str) -> str | None:
    """
    Retrieve the API key for a provider from Windows Credential Manager (service 'PromptCore'),
    falling back to standard environment variables if present.
    Keyring reads are cached in memory for 30s so log redaction does not hit the OS keyring on
    every line while keys updated in a sibling app still propagate automatically.
    """
    norm_provider = provider.strip().lower()
    secret = _read_keyring_cached(norm_provider)
    if secret:
        return secret

    env_name = ENV_VAR_MAP.get(norm_provider)
    if env_name:
        env_val = os.environ.get(env_name)
        if env_val and env_val.strip():
            return env_val.strip()

    return None


def set_key(provider: str, api_key: str) -> bool:
    """Store an API key in the OS keyring under service 'PromptCore'."""
    global _CACHE_GENERATION
    norm_provider = provider.strip().lower()
    cleaned_key = api_key.strip()
    if not cleaned_key:
        return False
    try:
        keyring.set_password(SERVICE_NAME, norm_provider, cleaned_key)
        with _CACHE_LOCK:
            _CACHE_GENERATION += 1
            _KEYRING_CACHE[norm_provider] = (cleaned_key, time.monotonic() + _CACHE_TTL_S)
        return True
    except KeyringError as exc:
        logger.error("Failed to store key in keyring for '%s': %s", norm_provider, exc)
        return False


def delete_key(provider: str) -> bool:
    """Remove a provider's API key from the OS keyring."""
    global _CACHE_GENERATION
    norm_provider = provider.strip().lower()
    try:
        keyring.delete_password(SERVICE_NAME, norm_provider)
        with _CACHE_LOCK:
            _CACHE_GENERATION += 1
            _KEYRING_CACHE[norm_provider] = (None, time.monotonic() + _CACHE_TTL_S)
        return True
    except KeyringError:
        return False


def list_configured_providers() -> list[str]:
    """Return a list of known providers that currently have a non-empty key configured."""
    return [p for p in KNOWN_PROVIDERS if get(p) is not None]


def _redact_patterns(text: str) -> str:
    """Scrub raw bearer tokens and recognizable provider key prefixes not matched via keyring."""
    def _replace_bearer(match: re.Match[str]) -> str:
        token = match.group(2)
        if token.startswith("[REDACTED"):
            return match.group(0)
        return f"{match.group(1)}[REDACTED]"

    out = _BEARER_TOKEN_RE.sub(_replace_bearer, text)
    for pat in _RAW_KEY_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def redact_key(text: str) -> str:
    """Redact any configured API keys (and raw bearer/provider tokens) from log or error strings."""
    if not text:
        return text
    if getattr(_IN_REDACT, "active", False):
        return _redact_patterns(text)

    _IN_REDACT.active = True
    try:
        redacted = text
        for provider in KNOWN_PROVIDERS:
            secret = get(provider)
            if secret and len(secret) >= 4 and secret in redacted:
                redacted = redacted.replace(secret, f"[REDACTED:{provider}]")
        return _redact_patterns(redacted)
    finally:
        _IN_REDACT.active = False