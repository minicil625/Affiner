"""
Hallucination & segment quality guards for Whisper and cloud STT outputs (Task 1.3).
- Drops segments with `no_speech_prob > 0.6` or `avg_logprob < -1.0`.
- Filters out known Whisper silence/noise hallucinations ("Thank you for watching", etc.).
- Collapses pathological repeated n-gram phrases caused by Whisper decoder loops.
"""

from __future__ import annotations

import re
from typing import Final

from voiceprompt.stt.base import SegmentInfo, TranscriptResult, WordConfidence

MAX_NO_SPEECH_PROB: Final[float] = 0.60
MIN_AVG_LOGPROB: Final[float] = -1.00

# Known Whisper silence/noise hallucinations (normalized lowercase, stripped of punctuation)
HALLUCINATION_BLACKLIST: Final[frozenset[str]] = frozenset(
    {
        "thank you for watching",
        "thanks for watching",
        "thank you for listening",
        "thanks for listening",
        "please subscribe",
        "like and subscribe",
        "don't forget to subscribe",
        "subtitles by the amara org community",
        "subtitles by amara org",
        "transcribed by https otter ai",
        "copyright",
        "all rights reserved",
        "music",
        "applause",
        "laughter",
        "silence",
        "you",
        "bye",
        "thank you",
    }
)

# Regex for 3+ consecutive identical multi-word phrases (e.g. "in the file in the file in the file")
_REPEATED_PHRASE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\S+(?:\s+\S+){1,5})(?:\s+\1){2,}\b",
    re.IGNORECASE,
)

# Regex for 4+ consecutive identical single words (e.g. "the the the the")
_REPEATED_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z0-9']+)(\s+\1){3,}\b",
    re.IGNORECASE,
)


def _normalize_for_blacklist(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s']", " ", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def is_hallucinated_phrase(text: str, audio_seconds: float = 0.0) -> bool:
    """
    Return True if `text` matches a known Whisper silence/noise hallucination.
    Single-word `"you"` or `"thank you"` are treated as hallucinations when the segment
    comes from silence or a very short/noisy clip, whereas multi-word blacklist phrases
    ("thank you for watching", "subtitles by...") are always filtered.
    """
    norm = _normalize_for_blacklist(text)
    if not norm:
        return True
    if norm in ("you", "bye", "thank you"):
        return audio_seconds <= 1.5
    return norm in HALLUCINATION_BLACKLIST


def collapse_repeated_phrases(text: str) -> str:
    """Collapse pathological Whisper decoder loops of 3+ repeated phrases or 4+ repeated words."""
    if not text:
        return text
    out = _REPEATED_PHRASE_RE.sub(r"\1", text)
    out = _REPEATED_WORD_RE.sub(r"\1", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def apply_stt_guards(
    result: TranscriptResult,
    max_no_speech_prob: float = MAX_NO_SPEECH_PROB,
    min_avg_logprob: float = MIN_AVG_LOGPROB,
) -> TranscriptResult:
    """
    Filter `result.segments` by `no_speech_prob` and `avg_logprob`, apply the hallucination
    blacklist, and collapse repeated phrases (Task 1.3).
    """
    if result.segments:
        kept_segments: list[SegmentInfo] = []
        for seg in result.segments:
            if seg.no_speech_prob > max_no_speech_prob:
                continue
            if seg.avg_logprob < min_avg_logprob:
                continue
            seg_text = seg.text.strip()
            if not seg_text:
                continue
            seg_dur = max(0.0, seg.end - seg.start) if seg.end > seg.start else result.audio_seconds
            if is_hallucinated_phrase(seg_text, audio_seconds=seg_dur):
                continue
            kept_segments.append(seg)

        if not kept_segments:
            return TranscriptResult(
                text="",
                segments=[],
                word_confidences=[],
                backend=result.backend,
                model=result.model,
                ms=result.ms,
                audio_seconds=result.audio_seconds,
                headers=result.headers,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )

        joined_text = " ".join(s.text.strip() for s in kept_segments if s.text.strip())
    else:
        joined_text = result.text.strip()
        if is_hallucinated_phrase(joined_text, audio_seconds=result.audio_seconds):
            return TranscriptResult(
                text="",
                segments=[],
                word_confidences=[],
                backend=result.backend,
                model=result.model,
                ms=result.ms,
                audio_seconds=result.audio_seconds,
                headers=result.headers,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )
        kept_segments = []

    cleaned_text = collapse_repeated_phrases(joined_text)
    if is_hallucinated_phrase(cleaned_text, audio_seconds=result.audio_seconds):
        cleaned_text = ""

    kept_words: list[WordConfidence] = []
    if cleaned_text and result.word_confidences:
        segments_dropped = bool(result.segments) and len(kept_segments) < len(result.segments)
        text_collapsed = cleaned_text != joined_text
        if segments_dropped or text_collapsed:
            kept_set = {id(s) for s in kept_segments}
            seg_word_counts = [len(s.text.split()) for s in result.segments]
            if (
                segments_dropped
                and not text_collapsed
                and sum(seg_word_counts) == len(result.word_confidences)
            ):
                # Exact segment-aligned slicing preserves both order and technical tokens (e.g. main.py)
                cursor = 0
                for seg, count in zip(result.segments, seg_word_counts, strict=True):
                    seg_words = result.word_confidences[cursor : cursor + count]
                    cursor += count
                    if id(seg) in kept_set:
                        kept_words.extend(seg_words)
            else:
                from difflib import SequenceMatcher

                indexed_tokens: list[tuple[int, str]] = [
                    (idx, tok)
                    for idx, wc in enumerate(result.word_confidences)
                    for tok in re.findall(r"[a-z0-9]+", wc.word.lower())
                ]
                kept_tokens = re.findall(r"[a-z0-9]+", cleaned_text.lower())
                if indexed_tokens and kept_tokens:
                    matcher = SequenceMatcher(
                        None,
                        [tok for _, tok in indexed_tokens],
                        kept_tokens,
                        autojunk=False,
                    )
                    kept_indices: set[int] = set()
                    for tag, i1, i2, _j1, _j2 in matcher.get_opcodes():
                        if tag == "equal":
                            for k in range(i1, i2):
                                kept_indices.add(indexed_tokens[k][0])
                    kept_words = [result.word_confidences[i] for i in sorted(kept_indices)]
        else:
            kept_words = list(result.word_confidences)

    return TranscriptResult(
        text=cleaned_text,
        segments=kept_segments,
        word_confidences=kept_words,
        backend=result.backend,
        model=result.model,
        ms=result.ms,
        audio_seconds=result.audio_seconds,
        headers=result.headers,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
