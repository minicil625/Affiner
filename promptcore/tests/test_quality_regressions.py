"""
Comprehensive regression tests covering P0/P1/P2 fixes across promptcore:
  - Ambiguous English vocabulary casing & user term prioritization
  - Spoken syntax stopword/article guards vs valid CLI/file shorthand
  - Filler removal ("ER", "you know", newline preservation)
  - Trailing code-fence punctuation, extract_json_object, _strip_output_tags
  - Masking quoted CLI flags & literal user ⟦n⟧ escaping
  - Comment-preserving YAML save_config_field with '#' in quotes & block lists
  - Clipboard format skip filter, Win32 modifier release order, right_ctrl parsing
  - LLMRouter EMA non-starvation & post_guard during hedging
  - PromptCache settings fingerprinting & Mode 2 empty-clean rejection
  - Secrets zero-leak redaction, RateLimiter RPD header classification, unpunctuated chunking
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from promptcore.chunking import split_into_chunks
from promptcore.config import CoreSettings, ProviderLimits
from promptcore.desktop.config_io import save_config_field
from promptcore.desktop.win32_keys import (
    MOD_CONTROL,
    MODIFIER_VKS,
    VK_CONTROL,
    VK_LWIN,
    VK_MENU,
    VK_RCONTROL,
    VK_SPACE,
    parse_shortcut_vks,
    shortcut_to_pynput_format,
    shortcut_to_win32_modifiers_and_vk,
)
from promptcore.desktop.win32_process import CF_DIB, CF_UNICODETEXT, _is_skippable_clipboard_format
from promptcore.llm.base import LLMResult
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.llm.router import LLMRouter
from promptcore.masking import mask, unmask
from promptcore.prompt_engine import PromptEngine, _strip_output_tags
from promptcore.prompts.schemas import extract_json_object, load_custom_schema
from promptcore.rules.fillers import strip_fillers
from promptcore.rules.pipeline import RulePipeline
from promptcore.rules.shorthand import expand_shorthand
from promptcore.rules.spoken_syntax import convert_spoken_syntax
from promptcore.vocab import Vocabulary


def test_ambiguous_english_vocab_not_capitalized_in_prose() -> None:
    vocab = Vocabulary.from_file(None)
    pipe = RulePipeline(vocab=vocab)

    res = pipe.run("please go make a swift run before the rust spreads", input_type="typed")
    assert "Go" not in res.text
    assert "Make" not in res.text
    assert "Swift" not in res.text
    assert "Run" not in res.text
    assert "Rust" not in res.text

    res_tech = pipe.run("build a fastapi service with postgresql and kubectl", input_type="typed")
    assert "FastAPI" in res_tech.text
    assert "PostgreSQL" in res_tech.text
    assert "kubectl" in res_tech.text


def test_vocab_prioritized_terms_places_user_terms_first(tmp_path: Path) -> None:
    user_vocab = tmp_path / "vocabulary.txt"
    user_vocab.write_text("MyCustomLib\nacme => AcmeCorp\n", encoding="utf-8")
    vocab = Vocabulary.from_file(user_vocab)
    prioritized = vocab.prioritized_terms()
    assert prioritized[:2] == ["MyCustomLib", "AcmeCorp"]


def test_spoken_syntax_guards_english_prose_while_preserving_cli_shorthand() -> None:
    # English prose with articles/stopwords must NOT be mangled
    assert convert_spoken_syntax("add a dash of salt") == "add a dash of salt"
    assert convert_spoken_syntax("the dash was fast") == "the dash was fast"
    assert convert_spoken_syntax("add an underscore between words") == "add an underscore between words"
    assert convert_spoken_syntax("either or slash and then stop") == "either or slash and then stop"

    # Valid developer shorthand still converts in both typed and transcript modes
    assert convert_spoken_syntax("fix app dot py") == "fix app.py"
    assert (
        convert_spoken_syntax("git checkout dash b feature slash login")
        == "`git checkout -b feature/login`"
    )
    assert convert_spoken_syntax("snake case user id") == "user_id"


def test_fillers_preserve_er_you_know_and_newlines() -> None:
    assert "ER" in strip_fillers("Take him to the ER immediately")
    assert "you know" in strip_fillers("Do you know how this endpoint works?").lower()
    assert strip_fillers("You know, fix the bug") == "fix the bug"

    multiline = strip_fillers("um first line\nuh second line")
    assert "\n" in multiline
    assert multiline == "first line\nsecond line"


def test_trailing_code_fence_gets_no_period_and_json_extract_handles_embedded_fences() -> None:
    pipe = RulePipeline(vocab=Vocabulary.from_file(None))
    sample = "Check this code:\n```python\nx = 1\n```"
    res = pipe.run(sample, input_type="typed")
    assert res.text.endswith("```")
    assert not res.text.endswith("```.")

    # Direct JSON containing a markdown code fence inside a string value
    raw = json.dumps({"clean": "hello", "enhanced": "Use ```json\n{\"a\": 1}\n``` here."})
    parsed = extract_json_object(raw)
    assert parsed["clean"] == "hello"
    assert "```json" in parsed["enhanced"]

    # Corrupt custom schema file falls back gracefully to default schema
    bad_schema_path = Path("/nonexistent/corrupt_schema_file.json")
    fallback = load_custom_schema(bad_schema_path)
    assert "properties" in fallback and "goal" in fallback["properties"]


def test_strip_output_tags_only_strips_outer_wrappers() -> None:
    assert _strip_output_tags("<output>Clean text.</output>") == "Clean text."
    assert _strip_output_tags("<output>Clean text.") == "Clean text."
    literal = "Use the <output> element in HTML forms."
    assert _strip_output_tags(literal) == literal


def test_masking_preserves_quoted_cli_flags_and_literal_user_placeholders() -> None:
    text = 'Run cli --format="json" and keep literal ⟦0⟧ intact'
    state = mask(text)
    assert any('--format="json"' in s for s in state.spans)
    assert unmask(state.text, state.spans) == text


def test_save_config_field_preserves_hash_in_quotes_and_cleans_block_lists(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        'ui:\n'
        '  color: "#10b981"  # emerald badge\n'
        'privacy:\n'
        '  excluded_apps:\n'
        '    - "KeePassXC.exe"\n'
        '    - "Bitwarden.exe"\n'
        '  allow_cloud_text: true\n',
        encoding="utf-8",
    )
    assert save_config_field(cfg, "ui", "color", "#3b82f6")
    assert save_config_field(cfg, "privacy", "excluded_apps", ["1Password.exe"])

    import yaml

    parsed = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert parsed["ui"]["color"] == "#3b82f6"
    assert parsed["privacy"]["excluded_apps"] == ["1Password.exe"]
    assert parsed["privacy"]["allow_cloud_text"] is True
    assert "# emerald badge" in cfg.read_text(encoding="utf-8")


def test_win32_clipboard_skip_formats_and_key_helpers() -> None:
    assert _is_skippable_clipboard_format(0x0080) is True   # CF_OWNERDISPLAY
    assert _is_skippable_clipboard_format(0x0081) is True   # CF_DSPTEXT
    assert _is_skippable_clipboard_format(0x0200) is True   # CF_PRIVATEFIRST
    assert _is_skippable_clipboard_format(0x0300) is True   # CF_GDIOBJFIRST
    assert _is_skippable_clipboard_format(CF_UNICODETEXT) is False
    assert _is_skippable_clipboard_format(CF_DIB) is False

    # Alt and Win are released before Ctrl to avoid menu-bar activation
    assert MODIFIER_VKS.index(VK_MENU) < MODIFIER_VKS.index(VK_CONTROL)
    assert MODIFIER_VKS.index(VK_LWIN) < MODIFIER_VKS.index(VK_CONTROL)

    mods, vk = parse_shortcut_vks("right_ctrl+space")
    assert mods == [VK_RCONTROL]
    assert vk == VK_SPACE
    win_mods, win_vk = shortcut_to_win32_modifiers_and_vk("rctrl+space")
    assert (win_mods & MOD_CONTROL) == MOD_CONTROL
    assert win_vk == VK_SPACE
    assert shortcut_to_pynput_format("right_ctrl+space") == "<ctrl_r>+<space>"


def test_router_ema_does_not_starve_unmeasured_primary(tmp_path: Path) -> None:
    settings = CoreSettings()
    settings.routing.clean_only.chain = ["groq.fast", "cerebras.fast", "gemini.fast"]
    limiter = RateLimiter(usage_file=tmp_path / "usage.json")
    router = LLMRouter(
        settings=settings,
        rate_limiter=limiter,
        key_getter=lambda _: "fake-key",
    )
    try:
        # Only fallbacks (cerebras, gemini) have >= 5 samples; primary (groq) is unmeasured
        for _ in range(5):
            router._record_latency("cerebras", True, 400.0)
            router._record_latency("gemini", True, 120.0)

        cands = router.get_candidates("clean_only")
        # Primary groq MUST stay at index 0; measured fallbacks re-rank with faster gemini ahead of cerebras
        assert [c.provider for c in cands] == ["groq", "gemini", "cerebras"]
    finally:
        router.close()


def test_router_hedge_continues_waiting_for_secondary_when_primary_fails_post_guard(
    tmp_path: Path,
) -> None:
    class _HedgeBackend:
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
            **kwargs: Any,
        ) -> LLMResult:
            if provider == "groq":
                # Trigger hedge by waiting > hedge.after_ms (50ms), then return guard-failing text
                time.sleep(0.10)
                return LLMResult(text="BAD_OUTPUT", provider=provider, model=model, ttft_ms=100.0, total_ms=100.0)
            time.sleep(0.12)
            return LLMResult(text="GOOD_OUTPUT", provider=provider, model=model, ttft_ms=120.0, total_ms=120.0)

    settings = CoreSettings()
    settings.routing.clean_only.chain = ["groq.fast", "cerebras.fast"]
    settings.routing.clean_only.hedge.enabled = True
    settings.routing.clean_only.hedge.after_ms = 50
    settings.routing.clean_only.hedge.trigger = "full_response"
    settings.routing.clean_only.timeout_ms = 2000

    limiter = RateLimiter(usage_file=tmp_path / "usage.json")
    router = LLMRouter(
        settings=settings,
        backend=_HedgeBackend(),
        rate_limiter=limiter,
        key_getter=lambda _: "fake-key",
    )
    try:
        res = router.route(
            "clean_only",
            "sys",
            "usr",
            post_guard=lambda r: r.text == "GOOD_OUTPUT",
        )
        assert res.provider == "cerebras"
        assert res.text == "GOOD_OUTPUT"
    finally:
        router.close()


def test_prompt_cache_keys_on_settings_and_mode2_rejects_empty_clean(tmp_path: Path) -> None:
    calls = 0

    class _Mode2Backend:
        def warmup(self, provider: str) -> bool:
            return True

        def healthy(self, provider: str) -> bool:
            return True

        def generate(self, system: str, user: str, *, provider: str, model: str, **kwargs: Any) -> LLMResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Invalid empty clean when fast_clean_ok=False
                return LLMResult(
                    text=json.dumps({"clean": "", "enhanced": "Enhanced prompt text here."}),
                    provider=provider,
                    model=model,
                )
            return LLMResult(
                text=json.dumps({"clean": "Fixed grammar.", "enhanced": "Enhanced prompt text here."}),
                provider=provider,
                model=model,
            )

    settings = CoreSettings()
    settings.routing.clean_plus_improved.chain = ["groq.quality", "gemini.quality"]
    settings.modes.fast_path = False  # Force fast_clean_ok=False
    limiter = RateLimiter(usage_file=tmp_path / "usage.json")
    engine = PromptEngine(
        settings=settings,
        backend=_Mode2Backend(),
        rate_limiter=limiter,
    )
    engine.router._key_getter = lambda _: "fake-key"

    try:
        # Mode 2 should reject call #1 (empty clean) and succeed on call #2
        res_m2 = engine.process("he don't like this", mode="clean_plus_improved")
        assert res_m2.path == "llm"
        assert calls == 2
        assert "Fixed grammar." in res_m2.output

        # Changing sentence_punctuation must miss the cache instead of returning stale output
        settings.modes.fast_path = True
        settings.modes.sentence_punctuation = "always"
        r1 = engine.process("check the logs", mode="clean_only")
        assert r1.output == "Check the logs."
        settings.modes.sentence_punctuation = "never"
        r2 = engine.process("check the logs", mode="clean_only")
        assert r2.path != "cache"
        assert r2.output == "Check the logs"
    finally:
        engine.router.close()


def test_secrets_redact_short_key_zero_leak_and_rate_limiter_rpd_header(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import promptcore.secrets as secrets_mod

    secrets_mod.clear_cache()
    monkeypatch.setattr(secrets_mod, "get", lambda p: "abcd" if p == "groq" else None)
    scrubbed = secrets_mod.redact_key("Token is abcd here")
    assert "abcd" not in scrubbed
    assert "[REDACTED:groq]" in scrubbed

    limiter = RateLimiter(
        limits_by_provider={"cerebras": ProviderLimits(rpm=30, rpd=14400, tpm=60000, tpd=1000000)},
        usage_file=tmp_path / "usage.json",
    )
    # 5 remaining requests with a 23h59m reset window is RPD (<= 10% of 14400 -> exhausted), NOT RPM
    limiter.record_usage(
        provider="cerebras",
        model="llama3.1-8b",
        input_tokens=50,
        output_tokens=20,
        headers={
            "x-ratelimit-remaining-requests": "5",
            "x-ratelimit-reset-requests": "23h59m",
        },
    )
    assert limiter.has_capacity("cerebras") is False


def test_unpunctuated_long_chunking_and_shorthand_newline() -> None:
    run_on = " ".join(["word"] * 320)
    chunks = split_into_chunks(run_on, trigger_words=150, max_chunk_words=130)
    assert len(chunks) >= 3
    assert all(len(c.split()) <= 150 for c, _ in chunks)
    assert "".join(f"{c}{sep}" for c, sep in chunks) == run_on

    expanded = expand_shorthand("Fix the bug\nthx")
    assert "\n" in expanded
    assert expanded.endswith("thanks")


def test_masking_literal_placeholders_code_fence_and_cli_flag_period() -> None:
    from promptcore.masking import verify

    s1 = "keep literal ⟦1⟧ and foo.py"
    m1 = mask(s1)
    assert verify(m1.text, m1.spans) is True
    assert unmask(m1.text, m1.spans) == s1

    fence_with_lit = 'Check this:\n```python\nx = "⟦0⟧"\n```'
    m2 = mask(fence_with_lit)
    assert verify(m2.text, m2.spans) is True
    assert len(m2.spans) == 1
    assert unmask(m2.text, m2.spans) == fence_with_lit

    pipe = RulePipeline(vocab=Vocabulary.from_file(None))
    res = pipe.run("run with --max-tokens=100.", input_type="typed")
    assert res.text == "Run with --max-tokens=100."


def test_fillers_indentation_spoken_syntax_prose_and_react_vocab() -> None:
    indented = "- Parent\n  - Child\n    - Grandchild"
    assert strip_fillers(indented) == indented
    assert strip_fillers("you know why this fails?") == "you know why this fails?"

    pipe = RulePipeline(vocab=Vocabulary.from_file(None))
    assert pipe.run("how will users react to this", input_type="typed").text == "How will users react to this?"
    assert (
        pipe.run("trailing slash breaks routing and leading underscore means private", input_type="typed").text
        == "Trailing slash breaks routing and leading underscore means private."
    )
    assert (
        pipe.run("double dash creates a flag and use hyphen key", input_type="typed").text
        == "Double dash creates a flag and use hyphen key."
    )


def test_config_io_empty_value_comment_and_commented_block_list(tmp_path: Path) -> None:
    import yaml

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "recording:\n"
        "  device:  # auto-detect\n"
        "  note: don't # keep comment\n"
        "privacy:\n"
        "  excluded_apps:\n"
        "    # password managers\n"
        '    - "KeePassXC.exe"\n'
        '    - "Bitwarden.exe"\n'
        "  allow_cloud_text: true\n",
        encoding="utf-8",
    )
    assert save_config_field(cfg, "recording", "device", 1)
    assert save_config_field(cfg, "recording", "note", "updated")
    assert save_config_field(cfg, "privacy", "excluded_apps", ["1Password.exe"])

    raw = cfg.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert parsed["recording"]["device"] == 1
    assert "# auto-detect" in raw
    assert parsed["recording"]["note"] == "updated"
    assert "# keep comment" in raw
    assert parsed["privacy"]["excluded_apps"] == ["1Password.exe"]
    assert parsed["privacy"]["allow_cloud_text"] is True


def test_corrupt_existing_schema_openai_strip_tags_and_multiline_chunking(tmp_path: Path) -> None:
    from promptcore.llm.openai_compat import _strip_output_tags as compat_strip
    from promptcore.llm.rate_limiter import _parse_duration_seconds
    from promptcore.prompts.schemas import load_custom_schema_with_flag

    corrupt = tmp_path / "bad_schema.json"
    corrupt.write_text("{invalid json", encoding="utf-8")
    schema, is_custom = load_custom_schema_with_flag(str(corrupt))
    assert is_custom is False
    assert "goal" in schema.get("properties", {})

    # Literal inner </output> must not truncate output when outer close tag was consumed by stop sequence
    assert (
        compat_strip("<output>In HTML, close with </output> at the end.")
        == "In HTML, close with </output> at the end."
    )

    # Numeric Unix-epoch reset header 45s in the future must parse as ~45s (RPM), not 1.7e9s (RPD)
    now_ts = 1_750_000_000.0
    assert _parse_duration_seconds(str(int(now_ts + 45)), now_ts=now_ts) == pytest.approx(45.0)
    assert _parse_duration_seconds("Thu, 21 Mar 2026 07:28:00 GMT") is None

    # Multi-line >150-word bullet list preserves single newline breaks during chunking
    lines = [f"- Check item {i} and verify config value" for i in range(30)]
    multiline = "\n".join(lines)
    chunks = split_into_chunks(multiline, trigger_words=150, max_chunk_words=130)
    rejoined = "".join(f"{c}{sep}" for c, sep in chunks)
    assert rejoined == multiline
    assert rejoined.count("\n") == 29

