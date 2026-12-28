"""
Deterministic capitalization and sentence punctuation (Task 2.2):
- Applies canonical vocabulary casing (`fastapi` -> `FastAPI`, `postgres` -> `PostgreSQL`, `nextjs` -> `Next.js`)
- Uppercases standalone pronoun `i` -> `I` (and `i'm` -> `I'm`, `i've` -> `I've`, `i'll` -> `I'll`, `i'd` -> `I'd`)
- Applies sentence-initial capitalization (unless starting with a lowercase technical identifier like `npm` or `git` in a code-like command)
- Applies final sentence punctuation according to `sentence_punctuation: auto | always | never`
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Final, Literal

from promptcore.vocab import AMBIGUOUS_ENGLISH_TERMS, Vocabulary

PunctuationMode = Literal["auto", "always", "never"]

_STANDALONE_I_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_/.@-])\bi(?=('m|'ve|'ll|'d)\b|\b(?![A-Za-z0-9_/.@-]))"
)

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_/@\\-])([A-Za-z0-9]+(?:\.[A-Za-z0-9]+|/[A-Za-z0-9]+|#)?)(?![A-Za-z0-9_/@\\-])"
)

_FIRST_WORD_RE: Final[re.Pattern[str]] = re.compile(r"^(\s*)([A-Za-z][A-Za-z0-9._-]*)")
_SENTENCE_BREAK_WORD_RE: Final[re.Pattern[str]] = re.compile(r"([.!?]\s+)([A-Za-z][A-Za-z0-9._-]*)")

_QUESTION_STARTERS: Final[frozenset[str]] = frozenset(
    {
        "how",
        "what",
        "why",
        "when",
        "where",
        "who",
        "which",
        "can",
        "could",
        "would",
        "should",
        "is",
        "are",
        "do",
        "does",
        "did",
    }
)


@lru_cache(maxsize=256)
def _compile_multiword_alias_re(alias: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![A-Za-z0-9_/@\\-])\b{re.escape(alias)}\b(?![A-Za-z0-9_/@\\-])",
        re.IGNORECASE,
    )


def apply_vocabulary_casing(text: str, vocab: Vocabulary) -> str:
    """Replace vocabulary terms/aliases with their canonical casing outside placeholders."""
    if not text:
        return text

    # First handle multi-word aliases like "rest api" -> "REST API" or "tailwind css" -> "Tailwind CSS"
    out = text
    for alias, canon in vocab.canonical_map.items():
        if " " in alias:
            pattern = _compile_multiword_alias_re(alias)
            # Callable replacement prevents backslashes in custom canonicals from crashing re.sub
            def _replace_literal(_m: re.Match[str], rep: str = canon) -> str:
                return rep

            out = pattern.sub(_replace_literal, out)

    def _case_token(match: re.Match[str]) -> str:
        tok = match.group(1)
        if "⟦" in tok or "⟧" in tok:
            return tok
        low = tok.lower()
        if low in vocab.canonical_map:
            canon = vocab.canonical_map[low]
            # Do not auto-capitalize everyday lowercase English words (e.g. "go", "render",
            # "cursor", "resend") unless the user explicitly capitalized them or used an alias
            # whose canonical form differs from the word (e.g. `golang` -> `Go`).
            if low in AMBIGUOUS_ENGLISH_TERMS and low == canon.lower() and tok.islower():
                return tok
            return canon
        return tok

    return _TOKEN_RE.sub(_case_token, out)


_PYTHON_NONE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(returns?|returning|yields?|is|is\s+not|was|was\s+not|equals?)\s+none\b",
    re.IGNORECASE,
)

_TRAILING_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"⟦(\d+)⟧$")


def _capitalize_word_preserving_tech(word: str, vocabulary: Vocabulary) -> str:
    """Capitalize a sentence-initial word unless it is a lowercase-initial tech term or camelCase."""
    canon = vocabulary.get_canonical(word)
    if canon and canon[0].islower():
        return canon
    if word[0].islower() and not any(c.isupper() for c in word[1:]):
        return word[0].upper() + word[1:]
    return word


def apply_capitalization_and_punctuation(
    text: str,
    vocab: Vocabulary | None = None,
    sentence_punctuation: PunctuationMode = "auto",
    spans: list[str] | None = None,
) -> str:
    """
    Apply vocabulary casing, standalone `I`, sentence-start capitalization,
    and final punctuation (`auto` | `always` | `never`).
    """
    if not text or not text.strip():
        return text

    vocabulary = vocab or Vocabulary()
    out = text.strip()

    # If the entire input is a single backticked span or placeholder for a backticked command, leave untouched
    if out.startswith("`") and out.endswith("`") and out.count("`") == 2:
        return out

    # 1. Apply vocabulary canonical casing & contextual Python None literal casing
    out = apply_vocabulary_casing(out, vocabulary)
    out = _PYTHON_NONE_RE.sub(lambda m: f"{m.group(1)} None", out)

    # 2. Standalone pronoun "i" -> "I"
    out = _STANDALONE_I_RE.sub("I", out)

    # 3. Capitalize the start of sentences (first letter of text and after `. `, `! `, `? `)
    m_first = _FIRST_WORD_RE.match(out)
    if m_first:
        leading, first_word = m_first.group(1), m_first.group(2)
        out = leading + _capitalize_word_preserving_tech(first_word, vocabulary) + out[m_first.end() :]

    out = _SENTENCE_BREAK_WORD_RE.sub(
        lambda m: m.group(1) + _capitalize_word_preserving_tech(m.group(2), vocabulary),
        out,
    )

    # 4. Final punctuation handling
    if sentence_punctuation == "never":
        return out

    # Check if already ends with terminal punctuation or closing fence/backtick
    if out[-1] in ".!?:;`" or out.endswith("```"):
        return out

    # Check if text ends with a masked fenced code block (e.g. `Fix this:\n⟦0⟧` where spans[0] is ```...```)
    if spans:
        trail_ph = _TRAILING_PLACEHOLDER_RE.search(out)
        if trail_ph:
            ph_idx = int(trail_ph.group(1))
            if 0 <= ph_idx < len(spans):
                sp = spans[ph_idx].rstrip()
                if sp.startswith(("```", "~~~")) or sp.endswith(("```", "~~~")):
                    return out

    words = out.split()
    if sentence_punctuation == "auto":
        # Skip single words, pure placeholders, or multi-line bullet lists
        if len(words) <= 1:
            return out
        if "\n" in out and out.lstrip().startswith(("-", "*", "1.")):
            return out

    # Determine whether `.` or `?` is appropriate
    first_alpha = re.sub(r"[^A-Za-z]", "", words[0]).lower() if words else ""
    lower_out = out.lower()
    is_polite_request = any(tok in lower_out for tok in ("please", "thanks", "thank you"))
    if first_alpha in _QUESTION_STARTERS and len(words) >= 3 and not is_polite_request:
        return out + "?"

    return out + "."