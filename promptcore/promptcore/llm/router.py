"""
Sequential multi-provider LLM router with reactive 429/5xx cooldowns, auth/404 disabling,
and post-generation guard failover.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from promptcore.config import CoreSettings, ModeRouteConfig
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
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.providers import PRESETS
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.secrets import get as get_secret

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RouteCandidate:
    provider: str
    alias: str          # "fast" | "quality" or explicit model name
    model: str
    config_index: int


class LLMRouter:
    """Routes LLM requests sequentially across configured providers with cooldown failover."""

    def __init__(
        self,
        settings: CoreSettings,
        backend: LLMBackend | None = None,
        rate_limiter: RateLimiter | None = None,
        key_getter: Callable[[str], str | None] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self._key_getter = key_getter or get_secret
        self.backend = backend or OpenAICompatibleBackend(key_getter=self._key_getter)
        self.rate_limiter = rate_limiter or RateLimiter()
        self.on_notice = on_notice

        self._lock = threading.Lock()
        self._cooldown_until: dict[str, float] = {}
        self._disabled_auth: set[str] = set()
        self._unavailable_models: set[tuple[str, str]] = set()

    def close(self) -> None:
        """Close the underlying backend cleanly."""
        close_fn = getattr(self.backend, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()

    def _emit_notice(self, message: str) -> None:
        logger.warning("Router notice: %s", message)
        if self.on_notice:
            with contextlib.suppress(Exception):
                self.on_notice(message)

    def reset_state(self) -> None:
        """Clear auth disables, unavailable model flags, and cooldowns after config/key reload."""
        with self._lock:
            self._disabled_auth.clear()
            self._unavailable_models.clear()
            self._cooldown_until.clear()

    def _resolve_chain_entry(self, entry: str, idx: int) -> RouteCandidate | None:
        if "." not in entry:
            return None
        provider, alias = entry.split(".", 1)
        provider = provider.strip().lower()
        alias = alias.strip()
        prov_cfg = self.settings.providers.get(provider)
        if prov_cfg is None:
            return None
        if alias == "fast":
            model = prov_cfg.models.fast
        elif alias == "quality":
            model = prov_cfg.models.quality
        else:
            model = alias
        return RouteCandidate(provider=provider, alias=alias, model=model, config_index=idx)

    def get_candidates(
        self,
        mode: str,
        exclude_providers: set[str] | None = None,
    ) -> list[RouteCandidate]:
        """Return the ordered list of healthy, enabled candidates for `mode`."""
        if not self.settings.privacy.allow_cloud_text:
            return []

        excluded = {p.strip().lower() for p in exclude_providers} if exclude_providers else set()
        route_cfg: ModeRouteConfig = getattr(self.settings.routing, mode)
        now = time.monotonic()

        with self._lock:
            disabled_auth = set(self._disabled_auth)
            unavailable_models = set(self._unavailable_models)
            cooldown_until = dict(self._cooldown_until)

        valid: list[RouteCandidate] = []
        for idx, entry in enumerate(route_cfg.chain):
            cand = self._resolve_chain_entry(entry, idx)
            if cand is None or cand.provider in excluded:
                continue
            prov_cfg = self.settings.providers.get(cand.provider)
            if not prov_cfg or not prov_cfg.enabled:
                continue
            if cand.provider in disabled_auth:
                continue
            if (cand.provider, cand.model) in unavailable_models:
                continue
            preset = PRESETS.get(cand.provider)
            if (
                preset
                and self.settings.privacy.exclude_training_providers
                and preset.trains_on_free_data
            ):
                continue
            if now < cooldown_until.get(cand.provider, 0.0):
                continue
            requires_key = preset.requires_api_key if preset is not None else True
            if requires_key and not self._key_getter(cand.provider):
                continue
            if cand.provider == "custom" and not (prov_cfg.base_url or "").strip():
                continue
            valid.append(cand)

        return valid

    def _handle_provider_error(self, exc: LLMError) -> None:
        now = time.monotonic()
        notice: str | None = None
        with self._lock:
            if isinstance(exc, LLMRateLimitError):
                new_until = now + max(1.0, exc.retry_after_s)
                self._cooldown_until[exc.provider] = max(
                    self._cooldown_until.get(exc.provider, 0.0), new_until
                )
            elif isinstance(exc, (LLMServerError, LLMTimeoutError)):
                new_until = now + 30.0
                self._cooldown_until[exc.provider] = max(
                    self._cooldown_until.get(exc.provider, 0.0), new_until
                )
            elif isinstance(exc, LLMAuthError):
                self._disabled_auth.add(exc.provider)
                notice = f"Check API key for {exc.provider}"
            elif isinstance(exc, LLMModelNotFoundError):
                self._unavailable_models.add((exc.provider, exc.model))
                notice = f"Model {exc.model} unavailable on {exc.provider}; run check_providers.py"
        if notice is not None:
            self._emit_notice(notice)

    def route(
        self,
        mode: str,
        system: str,
        user: str,
        *,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int = 256,
        stop: list[str] | None = None,
        post_guard: Callable[[LLMResult], bool] | None = None,
        exclude_providers: set[str] | None = None,
    ) -> LLMResult:
        """
        Execute `mode` sequentially across the candidate chain with cooldown failover and post-guard.
        Raises `LLMError` if all candidates fail or time out.
        """
        route_cfg: ModeRouteConfig = getattr(self.settings.routing, mode)
        total_budget_s = route_cfg.timeout_ms / 1000.0

        candidates = self.get_candidates(mode, exclude_providers=exclude_providers)
        if not candidates and exclude_providers:
            candidates = self.get_candidates(mode)
        if not candidates:
            raise LLMError(f"No available cloud providers for mode '{mode}'")

        t_start = time.perf_counter()
        last_error: Exception | None = None

        for cand in candidates:
            remaining_s = total_budget_s - (time.perf_counter() - t_start)
            if remaining_s <= 0.05:
                break

            try:
                res = self.backend.generate(
                    system,
                    user,
                    provider=cand.provider,
                    model=cand.model,
                    json_schema=json_schema,
                    max_tokens=max_tokens,
                    timeout_s=remaining_s,
                    stop=stop,
                )
                self.rate_limiter.record_usage(
                    provider=res.provider,
                    model=res.model,
                    input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens,
                )
            except LLMError as exc:
                self._handle_provider_error(exc)
                last_error = exc
                continue
            except Exception as exc:
                wrapped = LLMServerError(str(exc), provider=cand.provider, model=cand.model)
                self._handle_provider_error(wrapped)
                last_error = wrapped
                continue

            if post_guard is not None and not post_guard(res):
                last_error = LLMGuardAbortedError(
                    f"Post-generation guard failed on {res.provider}/{res.model}",
                    provider=res.provider,
                    model=res.model,
                )
                if (total_budget_s - (time.perf_counter() - t_start)) >= 0.30:
                    continue
                raise last_error

            return res

        if isinstance(last_error, LLMError):
            raise last_error
        raise LLMTimeoutError(f"All candidates exhausted or timed out for mode '{mode}'")