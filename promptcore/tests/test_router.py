"""
Unit tests for `promptcore/llm/rate_limiter.py`, `promptcore/llm/router.py`,
`promptcore/llm/openai_compat.py`, and custom OpenAI-compatible providers.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from promptcore.config import CoreSettings
from promptcore.llm.base import (
    LLMAuthError,
    LLMModelNotFoundError,
    LLMRateLimitError,
    LLMResult,
    LLMServerError,
)
from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.llm.router import LLMRouter


class ScriptedMockBackend:
    """Deterministic backend stub for testing sequential router failover and guards."""

    def __init__(self, behaviors: dict[str, Any]) -> None:
        self.behaviors = behaviors
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def warmup(self, provider: str) -> bool:
        return True

    def healthy(self, provider: str) -> bool:
        return True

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
        with self._lock:
            self.calls.append((provider, model))

        action = self.behaviors.get(provider)
        if callable(action):
            return action(provider=provider, model=model)
        if isinstance(action, Exception):
            raise action
        if isinstance(action, LLMResult):
            return action
        return LLMResult(text=f"cleaned by {provider}", provider=provider, model=model, total_ms=80.0)


def test_router_failover_on_429_401_404() -> None:
    settings = CoreSettings()
    settings.providers["openrouter"].enabled = True
    settings.providers["custom"].enabled = True
    settings.routing.clean_only.chain = [
        "groq.fast",
        "gemini.fast",
        "openrouter.fast",
        "custom.fast",
    ]
    notices: list[str] = []
    limiter = RateLimiter()

    backend = ScriptedMockBackend(
        {
            "groq": LLMRateLimitError("429 Too Many Requests", provider="groq", retry_after_s=30.0),
            "gemini": LLMAuthError("401 Unauthorized", provider="gemini", status_code=401),
            "openrouter": LLMModelNotFoundError(
                "404 Not Found",
                provider="openrouter",
                model="meta-llama/llama-3.2-3b-instruct:free",
            ),
            "custom": LLMResult(
                text="Fixed text.",
                provider="custom",
                model="llama3.2",
                total_ms=120.0,
                input_tokens=20,
                output_tokens=10,
            ),
        }
    )

    router = LLMRouter(
        settings=settings,
        backend=backend,
        rate_limiter=limiter,
        key_getter=lambda _: "test-key",
        on_notice=notices.append,
    )

    res = router.route("clean_only", "sys", "user")
    assert res.provider == "custom"
    assert res.text == "Fixed text."
    assert any("Check API key for gemini" in n for n in notices)
    assert any("unavailable on openrouter" in n for n in notices)

    # Next call skips groq (in 429 cooldown), gemini (401 disabled), and openrouter (404 model)
    backend.behaviors["custom"] = LLMResult(text="Second call.", provider="custom", model="llama3.2")
    backend.calls.clear()
    res2 = router.route("clean_only", "sys", "user")
    assert res2.provider == "custom"
    assert backend.calls == [("custom", "llama3.2")]


def test_router_guard_soft_failure_retries_next_provider() -> None:
    settings = CoreSettings()
    settings.routing.clean_only.chain = ["groq.fast", "gemini.fast"]

    backend = ScriptedMockBackend(
        {
            "groq": LLMResult(text="Sure! Here is your answer:", provider="groq", model="m1"),
            "gemini": LLMResult(text="Valid cleaned prompt.", provider="gemini", model="m2"),
        }
    )
    router = LLMRouter(
        settings=settings,
        backend=backend,
        rate_limiter=RateLimiter(),
        key_getter=lambda _: "test-key",
    )

    res = router.route(
        "clean_only",
        "sys",
        "user",
        post_guard=lambda r: not r.text.startswith("Sure!"),
    )
    assert res.provider == "gemini"
    assert res.text == "Valid cleaned prompt."


def test_rate_limiter_in_memory_concurrent_counts() -> None:
    limiter = RateLimiter()

    def _worker() -> None:
        for _ in range(15):
            limiter.record_usage("groq", "llama-3.1-8b-instant", input_tokens=50, output_tokens=25)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_worker) for _ in range(4)]
        for f in futs:
            f.result()

    summary = limiter.get_daily_summary()
    assert summary["groq"]["requests"] == 60
    assert summary["groq"]["tokens"] == 60 * 75


def test_custom_openai_compatible_provider_works_without_api_key() -> None:
    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        seen_auth.append(req.headers.get("authorization"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "<output>Cleaned locally.</output>"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6},
            },
        )

    settings = CoreSettings()
    settings.providers["groq"].enabled = False
    settings.providers["gemini"].enabled = False
    settings.providers["custom"].enabled = True
    settings.providers["custom"].base_url = "http://localhost:11434/v1"

    mgr = ConnectionManager(
        key_getter=lambda _: None,
        base_urls={"custom": "http://localhost:11434/v1"},
    )
    mgr._clients["custom"] = httpx.Client(
        base_url="http://localhost:11434/v1",
        transport=httpx.MockTransport(_handler),
    )
    mgr._client_urls["custom"] = "http://localhost:11434/v1"

    backend = OpenAICompatibleBackend(conn_manager=mgr, key_getter=lambda _: None)
    router = LLMRouter(settings=settings, backend=backend, key_getter=lambda _: None)
    try:
        res = router.route("clean_only", "sys", "usr")
        assert res.provider == "custom"
        assert res.text == "<output>Cleaned locally.</output>"
        assert seen_urls == ["http://localhost:11434/v1/chat/completions"]
        assert seen_auth == [None]
    finally:
        mgr.close_all()


def test_openai_compat_null_content_and_malformed_json() -> None:
    def _null_content_transport(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": None}}], "usage": {}})

    mgr = ConnectionManager(key_getter=lambda _: "test-key")
    mgr._clients["groq"] = httpx.Client(
        base_url="https://api.groq.com/openai/v1",
        transport=httpx.MockTransport(_null_content_transport),
    )
    mgr._client_urls["groq"] = "https://api.groq.com/openai/v1"
    backend = OpenAICompatibleBackend(conn_manager=mgr, key_getter=lambda _: "test-key")
    try:
        res = backend.generate("system prompt text", "user prompt text", provider="groq", model="llama-3.1-8b-instant")
        assert res.text == ""
        assert res.input_tokens > 0

        # Malformed HTML 200 raises LLMServerError (caught by PromptEngine), not raw JSONDecodeError
        mgr._clients["groq"] = httpx.Client(
            base_url="https://api.groq.com/openai/v1",
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="<html>Bad Gateway</html>")),
        )
        with pytest.raises(LLMServerError):
            backend.generate("sys", "usr", provider="groq", model="llama-3.1-8b-instant")
    finally:
        mgr.close_all()


def test_prompt_engine_warmup_and_prewarm_respect_allow_cloud_text() -> None:
    from promptcore.prompt_engine import PromptEngine

    warmup_calls: list[str] = []

    class _SpyBackend(ScriptedMockBackend):
        def warmup(self, provider: str) -> bool:
            warmup_calls.append(provider)
            return True

    settings = CoreSettings()
    settings.privacy.allow_cloud_text = False
    engine = PromptEngine(
        settings=settings,
        backend=_SpyBackend({}),
        rate_limiter=RateLimiter(),
    )
    assert engine.warmup() == {}
    engine.prewarm("clean_only")
    assert warmup_calls == []