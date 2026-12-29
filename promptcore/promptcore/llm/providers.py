"""
OpenAI-compatible provider presets: groq (default), gemini (backup), openrouter (optional),
and custom (user-configured base_url for Ollama, LM Studio, or any OpenAI-compatible API).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final


@dataclass(frozen=True)
class ProviderPreset:
    """Static capabilities and endpoint metadata for an LLM provider."""

    name: str
    base_url: str
    enabled_by_default: bool
    supports_json_schema: bool
    supports_json_object: bool
    supports_reasoning_effort: bool
    trains_on_free_data: bool
    requires_api_key: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)


PRESETS: Final[dict[str, ProviderPreset]] = {
    "groq": ProviderPreset(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        enabled_by_default=True,
        supports_json_schema=False,
        supports_json_object=True,
        supports_reasoning_effort=False,
        trains_on_free_data=False,
    ),
    "gemini": ProviderPreset(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        enabled_by_default=True,
        supports_json_schema=True,
        supports_json_object=True,
        supports_reasoning_effort=True,
        trains_on_free_data=True,
    ),
    "openrouter": ProviderPreset(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        enabled_by_default=False,
        supports_json_schema=False,
        supports_json_object=True,
        supports_reasoning_effort=False,
        trains_on_free_data=True,
        extra_headers={
            "HTTP-Referer": "https://github.com/minicil625/Affiner",
            "X-Title": "Affiner",
        },
    ),
    "custom": ProviderPreset(
        name="custom",
        base_url="",
        enabled_by_default=False,
        supports_json_schema=False,
        supports_json_object=True,
        supports_reasoning_effort=False,
        trains_on_free_data=False,
        requires_api_key=False,
    ),
}


def get_preset(provider: str) -> ProviderPreset:
    """Return the preset for `provider` (raises KeyError if unknown)."""
    norm = provider.strip().lower()
    if norm not in PRESETS:
        raise KeyError(f"Unknown provider preset: '{provider}'")
    return PRESETS[norm]