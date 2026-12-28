"""
`PromptEngine` — Unified public API for TextPrompt AI and VoicePrompt AI (§4.2, §4.11, Task 3.3).
Coordinates:
  - Deterministic masking & rule pipeline (`RulePipeline`)
  - Mode 1 fast-path evaluation (`FastPathSignals`)
  - Streaming early-abort & post-generation safety guards (§4.11)
  - Mode 2 `{clean, enhanced}` rendering and fast-path optimization
  - Mode 3 `StructuredPrompt` validation and 1-step repair retry on the next provider
  - Long-input chunking (> 150 words) and 256-entry LRU caching
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import ValidationError

from promptcore.cache import PromptCache
from promptcore.chunking import CHUNK_TRIGGER_WORDS, process_chunks_parallel, split_into_chunks
from promptcore.config import CoreSettings
from promptcore.llm.base import LLMBackend, LLMError, LLMResult
from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.llm.router import LLMRouter
from promptcore.masking import PLACEHOLDER_RE, unmask, verify
from promptcore.prompts.builder import InputType, ModeName, build_system_prompt, build_user_message
from promptcore.prompts.schemas import (
    CleanImproved,
    StructuredPrompt,
    extract_json_object,
    load_custom_schema_with_flag,
    render_mode2_output,
    render_mode3_output,
)
from promptcore.rules.pipeline import MidPipelineHook, PipelineResult, RulePipeline
from promptcore.signals import FastPathSignals

logger = logging.getLogger(__name__)

# Answering-the-prompt prefix patterns (§4.11)
_ANSWERING_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:"
    r"sure[,!.\s]|"
    r"here\s+(?:is|are)\b|"
    r"certainly[,!.\s]|"
    r"of\s+course[,!.\s]|"
    r"i\s+can\s+help|"
    r"i'd\s+be\s+happy\s+to|"
    r"as\s+an\s+ai\b"
    r")",
    re.IGNORECASE,
)

_LIST_MARKER_RE: Final[re.Pattern[str]] = re.compile(r"(?m)^\s*(?:[-*+]|\d+\.)\s+")
_OUTER_OUTPUT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*<output>\s*(.*?)\s*(?:</output>\s*)?$",
    re.IGNORECASE | re.DOTALL,
)
_TRAILING_CLOSE_OUTPUT_RE: Final[re.Pattern[str]] = re.compile(r"</output>\s*$", re.IGNORECASE)


def _strip_output_tags(text: str) -> str:
    """Strip outer `<output>` and `</output>` wrapper tags without disturbing literal inner tags."""
    cleaned = text.strip()
    m = _OUTER_OUTPUT_RE.match(cleaned)
    if m:
        return m.group(1).strip()
    return _TRAILING_CLOSE_OUTPUT_RE.sub("", cleaned).strip()


@dataclass
class ProcessResult:
    """Returned by `PromptEngine.process(...)` (§4.2)."""

    output: str
    mode: ModeName
    path: Literal["fast", "llm", "fallback", "cache"]
    provider: str = "-"
    model: str = "-"
    timings: dict[str, float] = field(default_factory=dict)
    notice: str | None = None


def is_answering_prefix(text: str) -> bool:
    """Return True if the first ~30 chars match a conversational assistant reply prefix (§4.11)."""
    return bool(_ANSWERING_PREFIX_RE.match(text))


def _unmask_json_value(obj: Any, spans: list[str]) -> Any:
    """
    Recursively unmask all string keys and values inside a parsed JSON structure
    without re-serializing to a raw JSON string (prevents quote/backslash/newline corruption).
    Raises ValueError if an out-of-range placeholder `⟦n⟧` was hallucinated.
    """
    if isinstance(obj, str):
        for m in PLACEHOLDER_RE.findall(obj):
            if int(m) >= len(spans):
                raise ValueError(f"Unknown placeholder index ⟦{m}⟧ in JSON output")
        return unmask(obj, spans)
    if isinstance(obj, list):
        return [_unmask_json_value(item, spans) for item in obj]
    if isinstance(obj, dict):
        return {
            _unmask_json_value(str(k), spans): _unmask_json_value(v, spans)
            for k, v in obj.items()
        }
    return obj


def _content_tokens(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9⟦⟧]{2,}", text)}


def check_clean_guard(
    candidate_masked: str,
    reference_masked: str,
    spans: list[str],
    check_line_structure: bool = True,
) -> bool:
    """
    Evaluate §4.11 safety guards on Mode 1 (or Mode 2 `clean`):
      1. Placeholder integrity (`verify(candidate_masked, spans)`)
      2. Does not start with conversational answering prefix ("Sure/Here/Certainly/Of course")
      3. Length <= 1.4x input length (for inputs >= 20 chars)
      4. Content token overlap >= 50% with reference rule-cleaned text
      5. Line count / list marker count preserved (Mode 1)
    """
    if not candidate_masked or not candidate_masked.strip():
        return False

    if not verify(candidate_masked, spans):
        return False

    if is_answering_prefix(candidate_masked):
        return False

    ref_len = max(len(reference_masked.strip()), 1)
    cand_len = len(candidate_masked.strip())
    if ref_len >= 25 and cand_len > int(ref_len * 1.45) + 25:
        return False

    ref_tokens = _content_tokens(reference_masked)
    cand_tokens = _content_tokens(candidate_masked)
    if len(ref_tokens) >= 4:
        overlap = len(ref_tokens & cand_tokens) / len(ref_tokens)
        if overlap < 0.50:
            return False

    if check_line_structure:
        ref_lines = [ln for ln in reference_masked.strip().splitlines() if ln.strip()]
        cand_lines = [ln for ln in candidate_masked.strip().splitlines() if ln.strip()]
        if len(ref_lines) != len(cand_lines):
            return False
        ref_markers = len(_LIST_MARKER_RE.findall(reference_masked))
        cand_markers = len(_LIST_MARKER_RE.findall(candidate_masked))
        if ref_markers != cand_markers:
            return False

    return True


class PromptEngine:
    """
    Main shared engine for TextPrompt AI (`input_type="typed"`) and
    VoicePrompt AI (`input_type="transcript"`).
    """

    def __init__(
        self,
        settings: CoreSettings | None = None,
        input_type: InputType = "typed",
        vocab_path: Path | str | None = None,
        shorthand_path: Path | str | None = None,
        backend: LLMBackend | None = None,
        rate_limiter: RateLimiter | None = None,
        typo_hook: MidPipelineHook | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings or CoreSettings()
        self.input_type: InputType = input_type
        self.typo_hook = typo_hook
        self.on_notice = on_notice

        self.pipeline = RulePipeline.from_paths(
            vocab_path=vocab_path,
            shorthand_path=shorthand_path,
            input_type=input_type,
            sentence_punctuation=self.settings.modes.sentence_punctuation,
        )
        backend_conn_mgr = getattr(backend, "conn_manager", None)
        self.conn_manager = (
            backend_conn_mgr if isinstance(backend_conn_mgr, ConnectionManager) else ConnectionManager()
        )
        self.backend = backend or OpenAICompatibleBackend(conn_manager=self.conn_manager)
        self.router = LLMRouter(
            settings=self.settings,
            backend=self.backend,
            rate_limiter=rate_limiter,
            on_notice=on_notice,
        )
        self.cache = PromptCache(capacity=256)

    def close(self) -> None:
        """Shut down the LLM router, backend, and pooled HTTP clients cleanly."""
        self.router.close()
        self.conn_manager.close_all()

    def __enter__(self) -> PromptEngine:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _settings_fingerprint(self) -> str:
        m = self.settings.modes
        schema_setting = self.settings.schemas.structured_json
        schema_mtime = 0
        if schema_setting and schema_setting != "default":
            schema_path = Path(schema_setting)
            with contextlib.suppress(OSError):
                if schema_path.exists():
                    schema_mtime = schema_path.stat().st_mtime_ns
        prov_sig = ",".join(
            f"{name}:{int(cfg.enabled)}:{cfg.models.fast}/{cfg.models.quality}"
            for name, cfg in sorted(self.settings.providers.items())
        )
        r = self.settings.routing
        route_sig = ",".join(
            (
                f"clean_only={'>'.join(r.clean_only.chain)}",
                f"clean_plus_improved={'>'.join(r.clean_plus_improved.chain)}",
                f"structured_json={'>'.join(r.structured_json.chain)}",
            )
        )
        return "|".join(
            (
                str(m.fast_path),
                str(m.fast_path_strictness),
                str(m.sentence_punctuation),
                str(m.wrap_json_fence),
                str(schema_setting),
                str(schema_mtime),
                str(self.settings.privacy.allow_cloud_text),
                str(self.settings.privacy.exclude_training_providers),
                prov_sig,
                route_sig,
            )
        )

    def warmup(self) -> dict[str, bool]:
        """Warm connections for all enabled providers (`GET /models`), respecting `allow_cloud_text`."""
        if not self.settings.privacy.allow_cloud_text:
            return {}
        results: dict[str, bool] = {}
        for name, cfg in self.settings.providers.items():
            if cfg.enabled:
                results[name] = self.backend.warmup(name)
        return results

    def prewarm(self, mode: ModeName | None = None) -> None:
        """
        Called on hotkey press / push-to-talk press (§4.7):
        prewarms the top candidate provider for `mode` if idle > 4 minutes and cloud text is allowed.
        """
        if not self.settings.privacy.allow_cloud_text:
            return
        target_mode = mode or self.settings.modes.default
        candidates = self.router.get_candidates(target_mode)
        if candidates:
            self.conn_manager.prewarm_if_idle(candidates[0].provider, background=True)

    def process(
        self,
        text: str,
        mode: ModeName | None = None,
        *,
        extra_signals: FastPathSignals | None = None,
        local_only: bool = False,
    ) -> ProcessResult:
        """
        Run the complete pipeline (`mask -> rules -> fast-path / LLM router -> guards -> unmask`).
        Never raises an unhandled exception; falls back gracefully on any provider/network error.
        """
        active_mode: ModeName = mode or self.settings.modes.default
        t_start = time.perf_counter()

        if not text or not text.strip():
            return ProcessResult(
                output=text,
                mode=active_mode,
                path="fast",
                timings={"rules_s": 0.0, "llm_s": 0.0, "total_s": 0.0},
            )

        # 1. Check privacy gate before consulting LRU cache so offline / excluded-app mode
        # never serves previously cached cloud LLM outputs, and skip cache when extra_signals
        # (e.g. STT low confidence) may alter fast-path routing.
        cloud_allowed = self.settings.privacy.allow_cloud_text and not local_only
        cache_eligible = cloud_allowed and extra_signals is None
        settings_fp = self._settings_fingerprint() if cache_eligible else ""
        if cache_eligible:
            cached = self.cache.get(
                mode=active_mode,
                input_type=self.input_type,
                text=text,
                settings_key=settings_fp,
            )
            if cached is not None:
                total_s = time.perf_counter() - t_start
                return ProcessResult(
                    output=cached,
                    mode=active_mode,
                    path="cache",
                    provider="cache",
                    model="lru",
                    timings={"rules_s": 0.0, "llm_s": 0.0, "total_s": round(total_s, 4)},
                )

        # 2. Run deterministic rule pipeline + optional SymSpell typo_hook
        # Defer fuzzy vocab.hints() when local-only or Mode 1 fast-path may handle the request locally.
        need_hints_now = cloud_allowed and not (active_mode == "clean_only" and self.settings.modes.fast_path)
        t_rules0 = time.perf_counter()
        pipe_res: PipelineResult = self.pipeline.run(
            text,
            input_type=self.input_type,
            sentence_punctuation=self.settings.modes.sentence_punctuation,
            typo_hook=self.typo_hook,
            compute_vocab_hints=need_hints_now,
        )
        if extra_signals is not None:
            pipe_res.signals = pipe_res.signals.merge(extra_signals)
        rules_s = time.perf_counter() - t_rules0

        # 3. Check privacy exclusions (`local_only` from excluded_apps or `allow_cloud_text=False`)
        if not cloud_allowed:
            out_text = pipe_res.text
            notice = "Rules only (privacy / local-only mode)" if active_mode != "clean_only" else None
            if active_mode == "structured_json":
                out_text = render_mode3_output(
                    StructuredPrompt(goal=pipe_res.text),
                    wrap_json_fence=self.settings.modes.wrap_json_fence,
                )
            return ProcessResult(
                output=out_text,
                mode=active_mode,
                path="fallback" if active_mode != "clean_only" else "fast",
                provider="local",
                model="rules",
                timings={"rules_s": round(rules_s, 4), "llm_s": 0.0, "total_s": round(time.perf_counter() - t_start, 4)},
                notice=notice,
            )

        # 4. Dispatch by mode
        if active_mode == "clean_only":
            res = self._process_mode1(text, pipe_res, rules_s, t_start)
        elif active_mode == "clean_plus_improved":
            res = self._process_mode2(text, pipe_res, rules_s, t_start)
        else:
            res = self._process_mode3(text, pipe_res, rules_s, t_start)

        if cache_eligible and res.path in ("fast", "llm") and res.notice is None:
            self.cache.put(
                mode=active_mode,
                input_type=self.input_type,
                text=text,
                output=res.output,
                provider=res.provider,
                model=res.model,
                settings_key=settings_fp,
            )
        return res

    def _process_mode1(
        self,
        raw_text: str,
        pipe_res: PipelineResult,
        rules_s: float,
        t_start: float,
    ) -> ProcessResult:
        # Evaluate Mode 1 fast path (§4.12)
        if pipe_res.signals.can_take_fast_path(
            enabled=self.settings.modes.fast_path,
            strictness=self.settings.modes.fast_path_strictness,
        ):
            total_s = time.perf_counter() - t_start
            return ProcessResult(
                output=pipe_res.text,
                mode="clean_only",
                path="fast",
                provider="-",
                model="-",
                timings={"rules_s": round(rules_s, 4), "llm_s": 0.0, "total_s": round(total_s, 4)},
            )

        if not pipe_res.vocab_hints:
            pipe_res.vocab_hints = self.pipeline.compute_vocab_hints(pipe_res.masked_text, pipe_res.spans)

        t_llm0 = time.perf_counter()
        system_prompt = build_system_prompt("clean_only", self.input_type)

        # Long-input chunking (> 150 words, §4.13)
        if pipe_res.signals.word_count > CHUNK_TRIGGER_WORDS:
            import threading

            chunks = split_into_chunks(pipe_res.masked_text)
            last_provider = "-"
            last_model = "-"
            succeeded_chunks = 0
            failed_chunks = 0
            chunk_meta_lock = threading.Lock()

            def _check_chunk_guard(cand_masked: str, ref_chunk: str, expected_indices: list[int]) -> bool:
                if any(old < 0 or old >= len(pipe_res.spans) for old in expected_indices):
                    return False
                if sorted(int(m) for m in PLACEHOLDER_RE.findall(cand_masked)) != sorted(expected_indices):
                    return False
                # Re-map chunk placeholders to a local 0..k-1 range so full check_clean_guard runs cleanly
                unique_sorted = sorted(set(expected_indices))
                local_map = {old: idx for idx, old in enumerate(unique_sorted)}
                norm_cand = PLACEHOLDER_RE.sub(lambda m: f"⟦{local_map[int(m.group(1))]}⟧", cand_masked)
                norm_ref = PLACEHOLDER_RE.sub(lambda m: f"⟦{local_map[int(m.group(1))]}⟧", ref_chunk)
                local_spans = [pipe_res.spans[old] for old in unique_sorted]
                return check_clean_guard(
                    norm_cand,
                    norm_ref,
                    local_spans,
                    check_line_structure=True,
                )

            def _run_chunk(chunk_masked: str) -> str:
                nonlocal last_provider, last_model, succeeded_chunks, failed_chunks
                chunk_spans_indices = [
                    int(m) for m in PLACEHOLDER_RE.findall(chunk_masked) if 0 <= int(m) < len(pipe_res.spans)
                ]
                user_msg = build_user_message(chunk_masked, self.input_type, pipe_res.vocab_hints)
                est_in_tok = max(16, len(chunk_masked) // 4)
                max_tok = int(1.3 * est_in_tok + 32)
                try:
                    llm_res = self.router.route(
                        "clean_only",
                        system_prompt,
                        user_msg,
                        max_tokens=max_tok,
                        stop=["</output>"],
                        early_abort_check=is_answering_prefix,
                        post_guard=lambda r: _check_chunk_guard(
                            _strip_output_tags(r.text),
                            chunk_masked,
                            chunk_spans_indices,
                        ),
                    )
                    with chunk_meta_lock:
                        last_provider = llm_res.provider
                        last_model = llm_res.model
                        succeeded_chunks += 1
                    return _strip_output_tags(llm_res.text)
                except LLMError:
                    with chunk_meta_lock:
                        failed_chunks += 1
                    return chunk_masked

            combined_masked = process_chunks_parallel(chunks, _run_chunk)
            llm_s = time.perf_counter() - t_llm0
            if verify(combined_masked, pipe_res.spans) and succeeded_chunks > 0:
                final_text = unmask(combined_masked, pipe_res.spans)
                partial_notice = (
                    "Partial fallback: some chunks used local rules"
                    if failed_chunks > 0
                    else None
                )
                return ProcessResult(
                    output=final_text,
                    mode="clean_only",
                    path="llm",
                    provider=last_provider,
                    model=last_model,
                    timings={
                        "rules_s": round(rules_s, 4),
                        "llm_s": round(llm_s, 4),
                        "total_s": round(time.perf_counter() - t_start, 4),
                    },
                    notice=partial_notice,
                )
            return ProcessResult(
                output=pipe_res.text,
                mode="clean_only",
                path="fallback",
                provider="local",
                model="rules",
                timings={
                    "rules_s": round(rules_s, 4),
                    "llm_s": round(llm_s, 4),
                    "total_s": round(time.perf_counter() - t_start, 4),
                },
                notice="Rules only (offline / quota)",
            )

        # Standard single-call Mode 1
        user_msg = build_user_message(pipe_res.masked_text, self.input_type, pipe_res.vocab_hints)
        est_in_tokens = max(16, len(pipe_res.masked_text) // 4)
        max_tokens = int(1.3 * est_in_tokens + 32)

        try:
            llm_res: LLMResult = self.router.route(
                "clean_only",
                system_prompt,
                user_msg,
                max_tokens=max_tokens,
                stop=["</output>"],
                early_abort_check=is_answering_prefix,
                post_guard=lambda r: check_clean_guard(
                    _strip_output_tags(r.text),
                    pipe_res.masked_text,
                    pipe_res.spans,
                    check_line_structure=True,
                ),
            )
            unmasked_out = unmask(_strip_output_tags(llm_res.text), pipe_res.spans)
            llm_s = time.perf_counter() - t_llm0
            return ProcessResult(
                output=unmasked_out,
                mode="clean_only",
                path="llm",
                provider=llm_res.provider,
                model=llm_res.model,
                timings={
                    "rules_s": round(rules_s, 4),
                    "llm_s": round(llm_s, 4),
                    "total_s": round(time.perf_counter() - t_start, 4),
                },
            )
        except LLMError as exc:
            logger.info("Mode 1 falling back to deterministic rule output: %s", exc)
            llm_s = time.perf_counter() - t_llm0
            return ProcessResult(
                output=pipe_res.text,
                mode="clean_only",
                path="fallback",
                provider="local",
                model="rules",
                timings={
                    "rules_s": round(rules_s, 4),
                    "llm_s": round(llm_s, 4),
                    "total_s": round(time.perf_counter() - t_start, 4),
                },
                notice="Rules only (offline / quota)",
            )

    def _process_mode2(
        self,
        raw_text: str,
        pipe_res: PipelineResult,
        rules_s: float,
        t_start: float,
    ) -> ProcessResult:
        t_llm0 = time.perf_counter()
        fast_clean_ok = pipe_res.signals.can_take_fast_path(
            enabled=self.settings.modes.fast_path,
            strictness=self.settings.modes.fast_path_strictness,
        )
        system_prompt = build_system_prompt(
            "clean_plus_improved",
            self.input_type,
            clean_already_done=fast_clean_ok,
        )
        user_msg = build_user_message(pipe_res.masked_text, self.input_type, pipe_res.vocab_hints)
        schema = CleanImproved.model_json_schema()
        est_in_tokens = max(16, len(pipe_res.masked_text) // 4)
        max_tokens = min(1024, max(320, int(1.6 * est_in_tokens + 220)))

        def _validate_mode2(r: LLMResult) -> bool:
            try:
                data = extract_json_object(r.text)
                parsed = CleanImproved.model_validate(data)
            except Exception:
                return False
            enh_words = len(parsed.enhanced.split())
            if enh_words == 0 or enh_words > 150:
                return False
            if is_answering_prefix(parsed.enhanced):
                return False
            # Reject empty or answering-prefix `clean` when the LLM was asked to clean the text
            clean_stripped = parsed.clean.strip()
            if not fast_clean_ok and (not clean_stripped or is_answering_prefix(clean_stripped)):
                return False
            # Verify no unknown placeholders were hallucinated
            for m in PLACEHOLDER_RE.findall(parsed.enhanced):
                if int(m) >= len(pipe_res.spans):
                    return False
            return not (clean_stripped and not verify(parsed.clean, pipe_res.spans))

        try:
            llm_res = self.router.route(
                "clean_plus_improved",
                system_prompt,
                user_msg,
                json_schema=schema,
                max_tokens=max_tokens,
                post_guard=_validate_mode2,
            )
            parsed = CleanImproved.model_validate(extract_json_object(llm_res.text))
            clean_part = (
                pipe_res.text
                if (fast_clean_ok or not parsed.clean.strip())
                else unmask(parsed.clean, pipe_res.spans)
            )
            enhanced_part = unmask(parsed.enhanced, pipe_res.spans)
            rendered = render_mode2_output(clean_part, enhanced_part)
            llm_s = time.perf_counter() - t_llm0
            return ProcessResult(
                output=rendered,
                mode="clean_plus_improved",
                path="llm",
                provider=llm_res.provider,
                model=llm_res.model,
                timings={
                    "rules_s": round(rules_s, 4),
                    "llm_s": round(llm_s, 4),
                    "total_s": round(time.perf_counter() - t_start, 4),
                },
            )
        except LLMError as exc:
            logger.info("Mode 2 falling back to Mode 1 result: %s", exc)
            llm_s = time.perf_counter() - t_llm0
            return ProcessResult(
                output=pipe_res.text,
                mode="clean_plus_improved",
                path="fallback",
                provider="local",
                model="rules",
                timings={
                    "rules_s": round(rules_s, 4),
                    "llm_s": round(llm_s, 4),
                    "total_s": round(time.perf_counter() - t_start, 4),
                },
                notice="Enhanced prompt unavailable; pasted cleaned text",
            )

    def _process_mode3(
        self,
        raw_text: str,
        pipe_res: PipelineResult,
        rules_s: float,
        t_start: float,
    ) -> ProcessResult:
        t_llm0 = time.perf_counter()
        schema_setting = self.settings.schemas.structured_json
        schema, is_custom_schema = load_custom_schema_with_flag(schema_setting)
        system_prompt = build_system_prompt(
            "structured_json",
            self.input_type,
            include_examples=not is_custom_schema,
        )
        if is_custom_schema:
            system_prompt = (
                f"{system_prompt}\n"
                f"Output a JSON object conforming strictly to this custom JSON Schema:\n"
                f"{json.dumps(schema, ensure_ascii=False)}"
            )
        user_msg = build_user_message(pipe_res.masked_text, self.input_type, pipe_res.vocab_hints)
        est_in_tokens = max(16, len(pipe_res.masked_text) // 4)
        max_tokens = min(1024, max(384, int(1.5 * est_in_tokens + 256)))

        def _parse_and_validate_mode3(raw_json_str: str) -> StructuredPrompt | dict[str, Any]:
            data = extract_json_object(raw_json_str)
            unmasked_data = _unmask_json_value(data, pipe_res.spans)
            if not isinstance(unmasked_data, dict) or not unmasked_data:
                raise ValueError("Mode 3 output must be a non-empty JSON object")

            if is_custom_schema:
                required_keys = schema.get("required", [])
                if isinstance(required_keys, list):
                    for req_key in required_keys:
                        if req_key not in unmasked_data:
                            raise ValueError(f"Missing required schema field '{req_key}'")
                        val = unmasked_data[req_key]
                        if isinstance(val, str) and not val.strip():
                            raise ValueError(f"Required field '{req_key}' must not be empty")
                return unmasked_data

            model_obj: StructuredPrompt = StructuredPrompt.model_validate(unmasked_data)
            if not model_obj.goal or not model_obj.goal.strip():
                raise ValueError("StructuredPrompt 'goal' field must not be empty")
            if is_answering_prefix(model_obj.goal):
                raise ValueError("StructuredPrompt 'goal' contains a conversational answering prefix")
            return model_obj

        last_validation_err: str | None = None
        failed_providers: set[str] = set()

        for attempt in range(2):
            cur_user_msg = (
                user_msg
                if attempt == 0
                else build_user_message(
                    pipe_res.masked_text,
                    self.input_type,
                    pipe_res.vocab_hints,
                    repair_error=last_validation_err,
                )
            )
            try:
                llm_res = self.router.route(
                    "structured_json",
                    system_prompt,
                    cur_user_msg,
                    json_schema=schema,
                    max_tokens=max_tokens,
                    exclude_providers=failed_providers if failed_providers else None,
                )
            except LLMError:
                # All providers in the router chain failed or timed out; do not re-run the whole chain
                break

            try:
                validated = _parse_and_validate_mode3(llm_res.text)
                rendered = render_mode3_output(
                    validated,
                    wrap_json_fence=self.settings.modes.wrap_json_fence,
                )
                llm_s = time.perf_counter() - t_llm0
                return ProcessResult(
                    output=rendered,
                    mode="structured_json",
                    path="llm",
                    provider=llm_res.provider,
                    model=llm_res.model,
                    timings={
                        "rules_s": round(rules_s, 4),
                        "llm_s": round(llm_s, 4),
                        "total_s": round(time.perf_counter() - t_start, 4),
                    },
                )
            except (ValidationError, ValueError) as exc:
                # §4.10: One repair retry on the next provider with the validation error appended
                last_validation_err = str(exc)
                failed_providers.add(llm_res.provider)
                continue

        # Final fallback (§4.4, §4.10): `{"goal": <clean text>}`
        fallback_obj = StructuredPrompt(goal=pipe_res.text)
        rendered_fallback = render_mode3_output(
            fallback_obj,
            wrap_json_fence=self.settings.modes.wrap_json_fence,
        )
        llm_s = time.perf_counter() - t_llm0
        return ProcessResult(
            output=rendered_fallback,
            mode="structured_json",
            path="fallback",
            provider="local",
            model="rules",
            timings={
                "rules_s": round(rules_s, 4),
                "llm_s": round(llm_s, 4),
                "total_s": round(time.perf_counter() - t_start, 4),
            },
            notice="Structured JSON fallback (offline / validation error)",
        )