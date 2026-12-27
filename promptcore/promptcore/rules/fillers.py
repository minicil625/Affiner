"""
Filler removal and duplicate word collapsing (Task 2.2).
Always strips vocalized pauses (`um`, `uh`, `er`, `hmm`).
Strips discourse fillers (`like`, `basically`, `you know`, `I mean`, `sort of`, `kind of`)
only when they appear in filler positions (so "looks like a bug" is preserved).
"""

from __future__ import annotations

import re
from typing import Final

# Unconditional hesitation fillers (horizontal spaces only so newlines are preserved).
# Uppercase "ER" (e.g. "ER diagram") is excluded in `_strip_hesitation`.
_HESITATION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?<=^)|(?<=[\s,]))\b(um+|uh+|er+|erm+|hmm+|uhm+)\b[ \t]*,?[ \t]*",
    re.IGNORECASE,
)

# Discourse fillers at sentence/clause start or delimited by commas
_CLAUSE_START_FILLER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|(?<=[.!?][ \t]))[ \t]*(?:basically|you know|like|literally)[ \t]*,?[ \t]+",
    re.IGNORECASE,
)

# Comma-bracketed mid-sentence fillers: ", like, ", ", you know, ", ", basically, "
_COMMA_FILLER_RE: Final[re.Pattern[str]] = re.compile(
    r",[ \t]*(?:like|you know|basically|literally|sort of|kind of)[ \t]*,[ \t]*",
    re.IGNORECASE,
)

# Mid-sentence "basically" (note: "you know" is ONLY stripped at clause-start or comma-bracketed,
# never in valid clauses like "do you know why this fails")
_SAFE_MID_FILLERS_RE: Final[re.Pattern[str]] = re.compile(
    r"\bbasically\b[ \t]*,?[ \t]*",
    re.IGNORECASE,
)

# Immediate repeated single words on the same line: "the the", "in in", "we we"
_STUTTER_WORDS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(the|a|an|to|in|on|at|for|with|from|by|of|is|are|was|were|be|we|i|you|they|it|can|should|will|would|could|please)[ \t]+\1\b",
    re.IGNORECASE,
)


def _replace_hesitation(match: re.Match[str]) -> str:
    # Preserve uppercase acronym "ER" (e.g. "create an ER diagram")
    if match.group(1) == "ER":
        return match.group(0)
    return " "


def strip_fillers(text: str) -> str:
    """Remove hesitation sounds, discourse fillers in filler positions, and word stutters."""
    if not text:
        return text

    out = text

    # 1. Strip unconditional vocal pauses (um, uh, er, hmm) while preserving "ER" & newlines
    out = _HESITATION_RE.sub(_replace_hesitation, out)

    # 2. Strip comma-delimited fillers (", like, " -> " ")
    out = _COMMA_FILLER_RE.sub(" ", out)

    # 3. Strip clause-start discourse fillers (" basically, we need..." -> "we need...")
    out = _CLAUSE_START_FILLER_RE.sub("", out)

    # 4. Strip mid-sentence "basically"
    out = _SAFE_MID_FILLERS_RE.sub("", out)

    # 5. Collapse stuttered function words ("the the" -> "the")
    out = _STUTTER_WORDS_RE.sub(r"\1", out)

    # 6. Clean up stray horizontal spaces and orphaned leading commas without collapsing newlines
    out = re.sub(r"[ \t]+,", ",", out)
    out = re.sub(r"^,[ \t]*", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]*\n[ \t]*", "\n", out)
    return out.strip()