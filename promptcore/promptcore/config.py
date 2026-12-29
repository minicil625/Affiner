"""
Typed configuration schema for promptcore.
Shared between TextPrompt AI and VoicePrompt AI.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class ModelAliases(BaseModel):
    fast: str
    quality: str


class ProviderConfig(BaseModel):
    enabled: bool = True
    models: ModelAliases
    base_url: str = ""


class ModeRouteConfig(BaseModel):
    chain: list[str]
    timeout_ms: int = 2000


class RoutingConfig(BaseModel):
    clean_only: ModeRouteConfig = Field(
        default_factory=lambda: ModeRouteConfig(
            chain=["groq.fast", "gemini.fast", "openrouter.fast", "custom.fast"],
            timeout_ms=2500,
        )
    )
    clean_plus_improved: ModeRouteConfig = Field(
        default_factory=lambda: ModeRouteConfig(
            chain=["groq.quality", "gemini.quality", "openrouter.quality", "custom.quality"],
            timeout_ms=5000,
        )
    )
    structured_json: ModeRouteConfig = Field(
        default_factory=lambda: ModeRouteConfig(
            chain=["gemini.quality", "groq.quality", "openrouter.quality", "custom.quality"],
            timeout_ms=4000,
        )
    )


class PrivacyConfig(BaseModel):
    allow_cloud_text: bool = True
    exclude_training_providers: bool = False
    excluded_apps: list[str] = Field(
        default_factory=lambda: [
            "KeePassXC.exe",
            "1Password.exe",
            "Bitwarden.exe",
        ]
    )


class ModesConfig(BaseModel):
    default: Literal["clean_only", "clean_plus_improved", "structured_json"] = "clean_only"
    fast_path: bool = True
    fast_path_strictness: Literal["balanced", "aggressive", "off"] = "balanced"
    sentence_punctuation: Literal["auto", "always", "never"] = "auto"
    wrap_json_fence: bool = False


class SchemasConfig(BaseModel):
    structured_json: str = "default"


def default_providers() -> dict[str, ProviderConfig]:
    return {
        "groq": ProviderConfig(
            enabled=True,
            models=ModelAliases(
                fast="llama-3.1-8b-instant",
                quality="llama-3.3-70b-versatile",
            ),
        ),
        "gemini": ProviderConfig(
            enabled=True,
            models=ModelAliases(
                fast="gemini-2.5-flash-lite",
                quality="gemini-2.5-flash-lite",
            ),
        ),
        "openrouter": ProviderConfig(
            enabled=False,
            models=ModelAliases(
                fast="meta-llama/llama-3.2-3b-instruct:free",
                quality="meta-llama/llama-3.3-70b-instruct:free",
            ),
        ),
        "custom": ProviderConfig(
            enabled=False,
            base_url="http://localhost:11434/v1",
            models=ModelAliases(
                fast="llama3.2",
                quality="llama3.2",
            ),
        ),
    }


class CoreSettings(BaseModel):
    providers: dict[str, ProviderConfig] = Field(default_factory=default_providers)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    modes: ModesConfig = Field(default_factory=ModesConfig)
    schemas: SchemasConfig = Field(default_factory=SchemasConfig)
    debug_log_text: bool = False


def get_appdata_dir() -> Path:
    """Return %APPDATA%/PromptCore on Windows or ~/.config/PromptCore elsewhere."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "PromptCore"
    else:
        base = Path.home() / ".config" / "PromptCore"
    base.mkdir(parents=True, exist_ok=True)
    return base


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override dict into base dict."""
    merged = dict(base)
    for k, v in override.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            merged[k] = deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}