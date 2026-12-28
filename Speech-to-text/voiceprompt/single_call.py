"""
Task 3.3 — Optional Single-Call Gemini mode (`stt.single_call: true`) extracted from
`voiceprompt.main` so the orchestrator stays focused and guard validation is directly testable.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

from promptcore.prompt_engine import (
    ProcessResult,
    PromptEngine,
    _strip_output_tags,
    check_clean_guard,
    is_answering_prefix,
)
from promptcore.prompts.builder import ModeName
from promptcore.prompts.schemas import (
    CleanImproved,
    StructuredPrompt,
    extract_json_object,
    render_mode2_output,
    render_mode3_output,
)
from voiceprompt.config import AppSettings
from voiceprompt.stt import STTError, STTRouter, TranscriptResult
from voiceprompt.stt.gemini_audio import GeminiAudioBackend
from voiceprompt.stt.guards import apply_stt_guards
from voiceprompt.vad import SAMPLE_RATE

logger = logging.getLogger("voiceprompt")


def _collect_json_strings(obj: object) -> str:
    """Recursively join unescaped string keys/values from parsed JSON for span preservation checks."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        return "\n".join(_collect_json_strings(item) for item in obj)
    if isinstance(obj, dict):
        return "\n".join(f"{k}\n{_collect_json_strings(v)}" for k, v in obj.items())
    return ""


def _validate_single_call_output(
    *,
    mode: ModeName,
    raw_output: str,
    pipe_res: Any,
    wrap_json_fence: bool,
) -> str | None:
    """Validate single-call Gemini output against `promptcore` guards; return rendered output or None."""
    if mode == "clean_only":
        final_output = _strip_output_tags(raw_output)
        if not check_clean_guard(final_output, pipe_res.text, []):
            return None
        if any(span not in final_output for span in pipe_res.spans):
            return None
        return final_output

    if mode == "clean_plus_improved":
        parsed_m2 = CleanImproved.model_validate(extract_json_object(raw_output))
        enh_words = len(parsed_m2.enhanced.split())
        if enh_words == 0 or enh_words > 150 or is_answering_prefix(parsed_m2.enhanced):
            return None
        clean_part = parsed_m2.clean.strip() or pipe_res.text
        if is_answering_prefix(clean_part):
            return None
        if any(span not in clean_part for span in pipe_res.spans):
            return None
        return render_mode2_output(clean_part, parsed_m2.enhanced)

    if mode == "structured_json":
        parsed_obj = extract_json_object(raw_output)
        validated = StructuredPrompt.model_validate(parsed_obj)
        if not validated.goal.strip() or is_answering_prefix(validated.goal):
            return None
        unescaped_leaves = _collect_json_strings(validated.model_dump())
        if any(span not in unescaped_leaves for span in pipe_res.spans):
            return None
        return render_mode3_output(validated, wrap_json_fence=wrap_json_fence)

    return raw_output


def try_single_call_gemini(
    *,
    trimmed_audio: np.ndarray,
    mode: ModeName,
    settings_snap: AppSettings,
    stt_router: STTRouter,
    engine: PromptEngine,
    vocab_terms: list[str],
) -> tuple[TranscriptResult, ProcessResult] | None:
    """
    Attempt Single-Call Gemini transcription + refinement (`stt.single_call: true`).
    Validates the output with `promptcore` guards against the returned transcript;
    returns `None` on any guard or network failure so the caller falls back to the 2-step pipeline.
    """
    if settings_snap.stt.profile not in ("stt_cloud", "stt_cloud_only"):
        return None
    if "gemini" not in [p.strip().lower() for p in settings_snap.stt.chain]:
        return None
    if (
        mode == "structured_json"
        and settings_snap.schemas.structured_json
        and settings_snap.schemas.structured_json != "default"
    ):
        # Custom Mode 3 JSON schemas are handled by the standard 2-step PromptEngine pipeline
        return None
    if settings_snap.privacy.exclude_training_providers:
        return None
    if not stt_router.is_provider_available("gemini"):
        return None
    if not engine.router.rate_limiter.has_capacity("gemini", estimated_tokens=200):
        return None

    gem_backend = stt_router.backends.get("gemini")
    if not isinstance(gem_backend, GeminiAudioBackend):
        return None

    try:
        sc_res = gem_backend.transcribe_and_refine(
            trimmed_audio,
            mode=mode,
            vocab_terms=vocab_terms,
            sample_rate=SAMPLE_RATE,
            sentence_punctuation=settings_snap.modes.sentence_punctuation,
        )
        engine.router.rate_limiter.record_usage(
            provider="gemini",
            model=sc_res.model,
            input_tokens=sc_res.input_tokens,
            output_tokens=sc_res.output_tokens,
            headers=sc_res.headers,
        )
        tr = apply_stt_guards(
            TranscriptResult(
                text=sc_res.transcript,
                backend="gemini",
                model=sc_res.model,
                ms=sc_res.ms,
                audio_seconds=float(trimmed_audio.size / SAMPLE_RATE),
            )
        )
        if not tr.text.strip() or not sc_res.output.strip():
            return None

        pipe_res = engine.pipeline.run(
            tr.text,
            input_type="transcript",
            sentence_punctuation=settings_snap.modes.sentence_punctuation,
        )
        final_output = _validate_single_call_output(
            mode=mode,
            raw_output=sc_res.output,
            pipe_res=pipe_res,
            wrap_json_fence=settings_snap.modes.wrap_json_fence,
        )
        if final_output is None:
            return None

        # Single-call latency is reported once in `stt_s` by the caller (avoid double-counting in `llm_s`)
        pr = ProcessResult(
            output=final_output,
            mode=mode,
            path="llm",
            provider="gemini",
            model=sc_res.model,
            timings={"rules_s": 0.0, "llm_s": 0.0},
        )
        return tr, pr
    except STTError as exc:
        stt_router.report_error("gemini", exc)
        logger.debug("Single-call Gemini mode STT error (%s); falling back to two-step path.", exc)
        return None
    except Exception as exc:
        logger.debug("Single-call Gemini mode failed (%s); falling back to two-step path.", exc)
        return None


__all__ = [
    "_collect_json_strings",
    "_validate_single_call_output",
    "try_single_call_gemini",
]
