"""
Unit tests for `promptcore/prompt_engine.py` (Tasks 3.3 & 3.4 AC).
Covers:
  - Mode 1 local fast path (0 API calls when signals are clean)
  - Mode 1 LLM route when unresolved correction cue or grammar risk is present
  - Mode 1 guard rejection when LLM answers the prompt or drops a `⟦n⟧` placeholder
  - Mode 2 `CleanImproved` PRD template rendering & fast-path optimization
  - Mode 3 `StructuredPrompt` JSON validation, 1-step repair retry on next provider, and fallback
  - Privacy enforcement (`allow_cloud_text=False` and `local_only=True`)
  - 256-entry LRU cache hit on repeat trigger
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from promptcore.config import CoreSettings
from promptcore.llm.base import LLMResult
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.prompt_engine import PromptEngine


class StubEngineBackend:
    """Configurable backend stub for testing PromptEngine modes and guards."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.call_count = 0

    def warmup(self, provider: str) -> bool:
        return True

    def healthy(self, provider: str) -> bool:
        return True

    def generate(self, system: str, user: str, **kwargs: Any) -> LLMResult:
        self.call_count += 1
        return self.handler(system=system, user=user, call_count=self.call_count, **kwargs)


def test_mode1_takes_fast_path_without_calling_llm(tmp_path: Path) -> None:
    backend = StubEngineBackend(lambda **_: LLMResult(text="should not be called", provider="groq", model="m1"))
    engine = PromptEngine(
        settings=CoreSettings(),
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )

    res = engine.process("um pls fix the bug in app dot py thx", mode="clean_only")
    assert res.path == "fast"
    assert res.output == "Please fix the bug in app.py, thanks."
    assert backend.call_count == 0


def test_mode1_routes_complex_correction_to_llm_and_preserves_placeholders(tmp_path: Path) -> None:
    def _llm_handler(user: str, provider: str, model: str, **_: Any) -> LLMResult:
        # Verify vocabulary hint and input tag are in the user message
        assert "<input_text>" in user
        assert "⟦0⟧" in user
        return LLMResult(
            text="<output>Send the error report in ⟦0⟧ to Sarah tomorrow.</output>",
            provider=provider,
            model=model,
        )

    settings = CoreSettings()
    settings.routing.clean_only.hedge.enabled = False
    backend = StubEngineBackend(_llm_handler)
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    raw = "send the error report in `report.json` to John wait actually send it to Sarah tomorrow"
    res = engine.process(raw, mode="clean_only")
    assert res.path == "llm"
    assert res.output == "Send the error report in `report.json` to Sarah tomorrow."
    assert backend.call_count == 1

    # Second identical trigger hits the LRU cache with 0 additional LLM calls
    res_cached = engine.process(raw, mode="clean_only")
    assert res_cached.path == "cache"
    assert res_cached.output == res.output
    assert backend.call_count == 1


def test_mode1_guard_blocks_answering_and_dropped_placeholders(tmp_path: Path) -> None:
    settings = CoreSettings()
    settings.routing.clean_only.hedge.enabled = False
    settings.routing.clean_only.chain = ["groq.fast", "cerebras.fast"]

    def _bad_llm(**kwargs: Any) -> LLMResult:
        prov = kwargs["provider"]
        if prov == "groq":
            # Tries to answer the prompt instead of cleaning
            return LLMResult(text="Sure, here is how you fix the bug in your code:", provider="groq", model="m1")
        # Drops required placeholder ⟦0⟧
        return LLMResult(text="Send the report to Sarah tomorrow.", provider="cerebras", model="m2")

    backend = StubEngineBackend(_bad_llm)
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    raw = "send `report.json` to John wait actually send it to Sarah tomorrow"
    res = engine.process(raw, mode="clean_only")
    # Both providers failed the safety guard -> falls back safely to deterministic rule output with `report.json` intact
    assert res.path == "fallback"
    assert "`report.json`" in res.output
    assert not res.output.startswith("Sure")


def test_mode2_renders_enhanced_prompt_only_with_unmasked_spans(tmp_path: Path) -> None:
    settings = CoreSettings()
    settings.routing.clean_plus_improved.hedge.enabled = False

    def _mode2_llm(**kwargs: Any) -> LLMResult:
        payload = {
            "clean": "Fix the bug in ⟦0⟧.",
            "enhanced": "Diagnose and fix the bug in ⟦0⟧, adding unit tests to verify the fix.",
        }
        return LLMResult(text=json.dumps(payload), provider=kwargs["provider"], model=kwargs["model"])

    backend = StubEngineBackend(_mode2_llm)
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    res = engine.process("pls fix the bug in `auth_service.py`", mode="clean_plus_improved")
    assert res.path == "llm"
    assert res.output == "Diagnose and fix the bug in `auth_service.py`, adding unit tests to verify the fix."
    assert "**Enhanced Prompt:**" not in res.output


def test_mode3_structured_json_repairs_on_next_provider(tmp_path: Path) -> None:
    settings = CoreSettings()
    settings.routing.structured_json.hedge.enabled = False
    settings.routing.structured_json.chain = ["gemini.quality", "groq.quality"]

    def _mode3_llm(**kwargs: Any) -> LLMResult:
        if kwargs["call_count"] == 1:
            # First attempt returns invalid schema (empty goal)
            return LLMResult(text='{"goal": ""}', provider=kwargs["provider"], model=kwargs["model"])
        # Second attempt (repair retry) sees <validation_error> and returns valid StructuredPrompt JSON
        assert "<validation_error>" in kwargs["user"]
        valid = {
            "goal": "Refactor ⟦0⟧ to use FastAPI.",
            "context": {"file": "⟦0⟧"},
            "requirements": ["Use FastAPI routes"],
            "constraints": {},
            "steps": ["Update ⟦0⟧"],
            "expected_output": "Refactored ⟦0⟧",
        }
        return LLMResult(text=json.dumps(valid), provider=kwargs["provider"], model=kwargs["model"])

    backend = StubEngineBackend(_mode3_llm)
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    res = engine.process("refactor `server.py` to use fastapi", mode="structured_json")
    assert res.path == "llm"
    parsed = json.loads(res.output)
    assert parsed["goal"] == "Refactor `server.py` to use FastAPI."
    assert parsed["steps"] == ["Update `server.py`"]
    assert backend.call_count == 2


def test_secrets_redact_key_caches_keyring_and_avoids_recursion(monkeypatch: Any) -> None:
    import keyring
    from keyring.errors import KeyringError

    import promptcore.secrets as secrets_mod

    secrets_mod.clear_cache()
    calls = 0

    def _failing_keyring(_service: str, _provider: str) -> str | None:
        nonlocal calls
        calls += 1
        raise KeyringError("locked vault")

    monkeypatch.setattr(keyring, "get_password", _failing_keyring)

    out1 = secrets_mod.redact_key("Auth failed with Bearer raw_unsaved_token_12345")
    out2 = secrets_mod.redact_key("Leaked gsk_UnsavedGroqSecretKey123456")

    assert "raw_unsaved_token_12345" not in out1
    assert "Bearer [REDACTED]" in out1
    assert "gsk_UnsavedGroqSecretKey123456" not in out2
    assert "[REDACTED]" in out2
    # Keyring was queried once per provider on first redact_key and cached thereafter
    assert calls == len(secrets_mod.KNOWN_PROVIDERS)
    secrets_mod.clear_cache()


def test_connection_manager_multipart_and_json_content_types() -> None:
    from promptcore.llm.net import ConnectionManager

    mgr = ConnectionManager(key_getter=lambda _: "test-key")
    try:
        client = mgr.get_client("groq")
        mp_req = client.build_request(
            "POST",
            "/audio/transcriptions",
            data={"model": "whisper-large-v3-turbo"},
            files={"file": ("audio.flac", b"fLaC1234", "audio/flac")},
        )
        assert mp_req.headers.get("content-type", "").startswith("multipart/form-data; boundary=")

        json_req = client.build_request("POST", "/chat/completions", json={"model": "llama-3.1-8b-instant"})
        assert json_req.headers.get("content-type") == "application/json"
    finally:
        mgr.close_all()


def test_self_correction_on_masked_span_preserves_context_and_placeholder_integrity() -> None:
    from promptcore.masking import verify
    from promptcore.rules.pipeline import RulePipeline

    pipeline = RulePipeline(input_type="typed")
    res = pipeline.run("update the implementation of `functon` wait no `RulePipeline` in `pipeline.py`")
    assert res.text == "Update the implementation of `RulePipeline` in `pipeline.py`."
    assert verify(res.masked_text, res.spans) is True
    assert res.spans == ["`RulePipeline`", "`pipeline.py`"]


def test_cache_respects_local_only_and_extra_signals(tmp_path: Path) -> None:
    from promptcore.signals import FastPathSignals

    settings = CoreSettings()
    settings.routing.clean_only.hedge.enabled = False
    backend = StubEngineBackend(
        lambda provider, model, **_: LLMResult(
            text="<output>Send the report to Sarah tomorrow.</output>",
            provider=provider,
            model=model,
        )
    )
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    raw = "send the report to John wait actually send it to Sarah tomorrow"
    res_cloud = engine.process(raw, mode="clean_only")
    assert res_cloud.path == "llm"
    assert res_cloud.output == "Send the report to Sarah tomorrow."

    # In local_only mode (excluded app), previously cached cloud output must NOT be served
    res_local = engine.process(raw, mode="clean_only", local_only=True)
    assert res_local.path == "fast"
    assert res_local.provider == "local"
    assert "John" in res_local.output

    # Fast-path cached output must NOT mask a subsequent low-confidence STT extra_signals call
    fast_raw = "check the server logs"
    res_fast = engine.process(fast_raw, mode="clean_only")
    assert res_fast.path == "fast"
    calls_before = backend.call_count
    res_low_conf = engine.process(
        fast_raw,
        mode="clean_only",
        extra_signals=FastPathSignals(word_count=4, low_confidence_words=2),
    )
    assert res_low_conf.path != "cache"
    assert backend.call_count > calls_before


def test_long_input_chunking_enforces_clean_guard_and_partial_fallback_notice(tmp_path: Path) -> None:
    settings = CoreSettings()
    settings.modes.fast_path = False
    settings.routing.clean_only.hedge.enabled = False
    settings.routing.clean_only.chain = ["groq.fast"]

    para1 = " ".join(f"alpha{i}" for i in range(95)) + "."
    para2 = " ".join(f"beta{i}" for i in range(95)) + "."
    long_text = f"{para1}\n\n{para2}"

    def _chunk_handler(user: str, provider: str, model: str, **_: Any) -> LLMResult:
        if "alpha1" in user:
            return LLMResult(text=f"<output>{para1.capitalize()}</output>", provider=provider, model=model)
        # Chunk 2 returns unrelated hallucinated text (0% overlap) -> must be rejected by check_clean_guard
        return LLMResult(text="<output>Completely unrelated hallucinated sentence.</output>", provider=provider, model=model)

    backend = StubEngineBackend(_chunk_handler)
    engine = PromptEngine(
        settings=settings,
        input_type="typed",
        backend=backend,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage.json"),
    )
    engine.router._key_getter = lambda _: "test-key"

    res = engine.process(long_text, mode="clean_only")
    assert res.path == "llm"
    assert res.notice is not None and "Partial fallback" in res.notice
    assert "Beta0" in res.output
    assert "hallucinated" not in res.output


def test_custom_slash_shorthand_and_extra_secret_redaction() -> None:
    import promptcore.secrets as secrets_mod
    from promptcore.rules.pipeline import RulePipeline

    pipeline = RulePipeline(
        shorthand_map={"r/w": "read/write", "tcp/ip": "TCP/IP"},
        input_type="typed",
    )
    res = pipeline.run("grant r/w access over tcp/ip")
    assert res.text == "Grant read/write access over TCP/IP."

    scrubbed = secrets_mod.redact_key("keys csk-1234567890abcdef and ghp_1234567890abcdefghij")
    assert "csk-1234567890abcdef" not in scrubbed
    assert "ghp_1234567890abcdefghij" not in scrubbed