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
from typing import Final

import keyring
from keyring.errors import KeyringError

logger = logging.getLogger(__name__)

SERVICE_NAME: Final[str] = "PromptCore"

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
_KEYRING_CACHE: dict[str, str | None] = {}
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
    with _CACHE_LOCK:
        _KEYRING_CACHE.clear()


def _read_keyring_cached(norm_provider: str) -> str | None:
    with _CACHE_LOCK:
        if norm_provider in _KEYRING_CACHE:
            return _KEYRING_CACHE[norm_provider]

    cached_val: str | None = None
    try:
        secret = keyring.get_password(SERVICE_NAME, norm_provider)
        if secret and secret.strip():
            cached_val = secret.strip()
    except KeyringError as exc:
        if not getattr(_IN_REDACT, "active", False):
            logger.warning("Keyring read failed for provider '%s': %s", norm_provider, exc)

    with _CACHE_LOCK:
        _KEYRING_CACHE[norm_provider] = cached_val
    return cached_val


def get(provider: str) -> str | None:
    """
    Retrieve the API key for a provider from Windows Credential Manager (service 'PromptCore'),
    falling back to standard environment variables if present.
    Keyring reads are cached in memory so log redaction does not hit the OS keyring on every line.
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
    norm_provider = provider.strip().lower()
    cleaned_key = api_key.strip()
    if not cleaned_key:
        return False
    try:
        keyring.set_password(SERVICE_NAME, norm_provider, cleaned_key)
        with _CACHE_LOCK:
            _KEYRING_CACHE[norm_provider] = cleaned_key
        return True
    except KeyringError as exc:
        logger.error("Failed to store key in keyring for '%s': %s", norm_provider, exc)
        return False


def delete_key(provider: str) -> bool:
    """Remove a provider's API key from the OS keyring."""
    norm_provider = provider.strip().lower()
    try:
        keyring.delete_password(SERVICE_NAME, norm_provider)
        with _CACHE_LOCK:
            _KEYRING_CACHE[norm_provider] = None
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
            if secret and len(secret) >= 8 and secret in redacted:
                masked = f"{secret[:4]}...{secret[-3:]}"
                redacted = redacted.replace(secret, f"[REDACTED:{provider}:{masked}]")
        return _redact_patterns(redacted)
    finally:
        _IN_REDACT.active = False