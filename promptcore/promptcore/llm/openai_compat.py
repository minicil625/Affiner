"""
Unified non-streaming OpenAI-compatible backend for cloud and custom providers.
Handles JSON schema / json_object formatting and normalized error mapping
(429, 401/403, 404, 5xx, timeout).
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from typing import Any

import httpx

from promptcore.llm.base import (
    LLMAuthError,
    LLMError,
    LLMModelNotFoundError,
    LLMRateLimitError,
    LLMResult,
    LLMServerError,
    LLMTimeoutError,
)
from promptcore.llm.net import ConnectionManager
from promptcore.llm.providers import get_preset
from promptcore.llm.rate_limiter import parse_duration_seconds
from promptcore.secrets import get as get_secret


class OpenAICompatibleBackend:
    """Single non-streaming backend covering all OpenAI-compatible providers."""

    def __init__(
        self,
        conn_manager: ConnectionManager | None = None,
        key_getter: Callable[[str], str | None] | None = None,
    ) -> None:
        self._key_getter = key_getter or get_secret
        self.conn_manager = conn_manager or ConnectionManager(key_getter=self._key_getter)

    def close(self) -> None:
        """Close all pooled HTTP clients owned by this backend's connection manager."""
        self.conn_manager.close_all()

    def warmup(self, provider: str) -> bool:
        return self.conn_manager.warmup_provider(provider)

    def healthy(self, provider: str) -> bool:
        return self.conn_manager.healthy(provider)

    def _build_payload(
        self,
        *,
        provider: str,
        model: str,
        system: str,
        user: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int,
        stop: list[str] | None,
    ) -> dict[str, Any]:
        preset = get_preset(provider)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.0,
            "top_p": 1.0,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if stop:
            payload["stop"] = stop

        if preset.supports_reasoning_effort and ("2.5" in model or "gpt-oss" in model or "reasoning" in model):
            payload["reasoning_effort"] = "low"

        if json_schema is not None:
            if preset.supports_json_schema:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": json_schema.get("title", "response_schema"),
                        "schema": json_schema,
                    },
                }
            elif preset.supports_json_object:
                payload["response_format"] = {"type": "json_object"}

        return payload

    def _raise_for_status(
        self,
        resp: httpx.Response,
        provider: str,
        model: str,
    ) -> None:
        status = resp.status_code
        if status < 400:
            return

        headers = {k.lower(): v for k, v in resp.headers.items()}
        body_preview = ""
        with contextlib.suppress(Exception):
            body_preview = resp.text[:300]

        if status == 429:
            retry_raw = headers.get("retry-after") or headers.get("x-ratelimit-reset-requests")
            parsed_retry = parse_duration_seconds(retry_raw)
            retry_s = 60.0 if parsed_retry is None else max(1.0, parsed_retry)
            raise LLMRateLimitError(
                f"Rate limit exceeded on {provider}/{model}: {body_preview}",
                provider=provider,
                model=model,
                retry_after_s=retry_s,
                headers=headers,
            )
        if status in (401, 403):
            raise LLMAuthError(
                f"Authentication failed ({status}) on {provider}: check API key",
                provider=provider,
                model=model,
                status_code=status,
                headers=headers,
            )
        if status == 404:
            raise LLMModelNotFoundError(
                f"Model '{model}' not found (404) on {provider}",
                provider=provider,
                model=model,
                status_code=404,
                headers=headers,
            )
        if status >= 500:
            raise LLMServerError(
                f"Server error ({status}) on {provider}/{model}: {body_preview}",
                provider=provider,
                model=model,
                status_code=status,
                headers=headers,
            )
        raise LLMError(
            f"HTTP {status} from {provider}/{model}: {body_preview}",
            provider=provider,
            model=model,
            status_code=status,
            headers=headers,
        )

    def generate(
        self,
        system: str,
        user: str,
        *,
        provider: str,
        model: str,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int = 256,
        timeout_s: float = 1.5,
        stop: list[str] | None = None,
    ) -> LLMResult:
        norm_provider = provider.strip().lower()
        preset = get_preset(norm_provider)
        api_key = self._key_getter(norm_provider)
        if preset.requires_api_key and not api_key:
            raise LLMAuthError(
                f"Missing API key for provider '{norm_provider}'",
                provider=norm_provider,
                model=model,
            )

        payload = self._build_payload(
            provider=norm_provider,
            model=model,
            system=system,
            user=user,
            json_schema=json_schema,
            max_tokens=max_tokens,
            stop=stop,
        )
        client = self.conn_manager.get_client(norm_provider)
        req_headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        t0 = time.perf_counter()
        try:
            resp = client.post(
                "/chat/completions",
                json=payload,
                headers=req_headers,
                timeout=timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(
                f"Timeout after {timeout_s:.2f}s on {norm_provider}/{model}",
                provider=norm_provider,
                model=model,
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMServerError(
                f"Network error on {norm_provider}/{model}: {exc}",
                provider=norm_provider,
                model=model,
            ) from exc

        total_ms = (time.perf_counter() - t0) * 1000.0
        self._raise_for_status(resp, norm_provider, model)
        self.conn_manager.touch(norm_provider)

        try:
            data = resp.json()
        except Exception as exc:
            raise LLMServerError(
                f"Invalid JSON payload from {norm_provider}/{model}: {exc}",
                provider=norm_provider,
                model=model,
                status_code=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise LLMServerError(
                f"Unexpected non-object JSON payload from {norm_provider}/{model}",
                provider=norm_provider,
                model=model,
                status_code=resp.status_code,
            )

        choices = data.get("choices") or []
        first_msg = (choices[0].get("message") or {}) if choices and isinstance(choices[0], dict) else {}
        raw_text = first_msg.get("content") or ""
        if not isinstance(raw_text, str):
            raw_text = str(raw_text)

        usage = data.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        if in_tok == 0:
            msgs = payload.get("messages") or []
            in_chars = sum(len(str(m.get("content") or "")) for m in msgs if isinstance(m, dict))
            in_tok = max(1, in_chars // 4)
        if out_tok == 0 and raw_text:
            out_tok = max(1, len(raw_text) // 4)
        headers = {k.lower(): v for k, v in resp.headers.items()}

        return LLMResult(
            text=raw_text.strip(),
            provider=norm_provider,
            model=model,
            total_ms=total_ms,
            input_tokens=in_tok,
            output_tokens=out_tok,
            headers=headers,
        )