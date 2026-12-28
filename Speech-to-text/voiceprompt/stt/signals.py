"""
Transcript confidence signal extraction for `FastPathSignals` (Task 2.3, §4.12).
- Computes `low_confidence_words` from word probabilities (local faster-whisper)
  or segment `avg_logprob` (Groq Whisper `verbose_json`; any segment with
  `avg_logprob < low_confidence_logprob` (-0.7) counts all its words).
- Also detects split phonetic technical terms (e.g. "fast a p i", "post gress", "cube control")
  so utterances with mis-heard tech terms are routed to the LLM rather than the fast path.
"""

from __future__ import annotations

import re
from typing import Final

from promptcore.signals import FastPathSignals
from voiceprompt.stt.base import TranscriptResult

# Spoken / mis-heard phonetic patterns that should trigger LLM refinement in Mode 1
_MISHEARD_TECH_PATTERNS: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"fast\s+a\s*p\s*i|fast\s+api|"
    r"post\s+gress|post\s+gre\s+s\s*q\s*l|post\s+gres|"
    r"cube\s+control|kube\s+control|cube\s+c\s*t\s*l|"
    r"pie\s+test|pi\s+test|pie\s+dantic|pi\s+dantic|pie\s+torch|"
    r"open\s+a\s*i|git\s+hub|type\s+script|java\s+script|"
    r"sql\s+alchemy|sequel\s+lite|redis\s+cache|graph\s+q\s*l"
    r")\b",
    re.IGNORECASE,
)


def compute_stt_signals(
    result: TranscriptResult,
    low_confidence_logprob: float = -0.7,
    low_confidence_prob: float = 0.65,
) -> FastPathSignals:
    """
    Build `FastPathSignals` from an STT `TranscriptResult` (Task 2.3):
      - `non_english` is always False (STT is English).
      - `unresolved_typos` is always 0 (speech transcripts don't have keyboard typos).
      - `low_confidence_words` counts words from low-probability words or low-`avg_logprob` segments.
    """
    words = re.findall(r"\S+", result.text)
    word_count = len(words)
    low_conf_count = 0

    word_low_count = sum(1 for wc in result.word_confidences if wc.probability < low_confidence_prob)
    seg_low_count = 0
    if result.segments:
        for seg in result.segments:
            if seg.avg_logprob < low_confidence_logprob:
                seg_words = re.findall(r"\S+", seg.text)
                seg_low_count += max(1, len(seg_words))

    if result.word_confidences and result.segments:
        # Mixed incremental backends (e.g. Groq segment logprobs + local word probs) have
        # word_confidences for only a subset of segments; combine both signals rather than
        # dropping Groq's avg_logprob when word_confidences is non-empty.
        total_seg_words = sum(len(re.findall(r"\S+", s.text)) for s in result.segments)
        if len(result.word_confidences) < total_seg_words:
            low_conf_count += word_low_count + seg_low_count
        else:
            low_conf_count += max(word_low_count, seg_low_count)
    elif result.word_confidences:
        low_conf_count += word_low_count
    elif result.segments:
        low_conf_count += seg_low_count

    # Also count split phonetic mis-hearings so >= 80% of mis-heard tech utterances hit the LLM
    misheard_matches = _MISHEARD_TECH_PATTERNS.findall(result.text)
    if misheard_matches:
        low_conf_count += len(misheard_matches)

    return FastPathSignals(
        word_count=word_count,
        has_correction_cue=False,
        has_grammar_risk=False,
        non_english=False,
        unresolved_typos=0,
        low_confidence_words=low_conf_count,
    )
