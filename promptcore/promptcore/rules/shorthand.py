"""
Whole-word, case-preserving shorthand expansion for typed inputs (Task 2.2).
Only runs when `input_type == "typed"`.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Final

# Default built-in shorthand dictionary (supplemented by shorthand.txt when provided)
DEFAULT_SHORTHAND: Final[dict[str, str]] = {
    "pls": "please",
    "plz": "please",
    "thx": "thanks",
    "ty": "thank you",
    "tysm": "thank you so much",
    "u": "you",
    "ur": "your",
    "r": "are",
    "bc": "because",
    "cuz": "because",
    "b/c": "because",
    "w/": "with",
    "w/o": "without",
    "b4": "before",
    "rn": "right now",
    "idk": "I don't know",
    "imo": "in my opinion",
    "imho": "in my humble opinion",
    "tbh": "to be honest",
    "fyi": "for your information",
    "asap": "as soon as possible",
    "btw": "by the way",
    "afaik": "as far as I know",
    "iirc": "if I recall correctly",
    "tldr": "TL;DR",
    "tl;dr": "TL;DR",
    "msg": "message",
    "msgs": "messages",
    "repo": "repository",
    "repos": "repositories",
    "auth": "authentication",
    "db": "database",
    "env": "environment",
    "envs": "environments",
    "param": "parameter",
    "params": "parameters",
    "fn": "function",
    "funcs": "functions",
    "dep": "dependency",
    "deps": "dependencies",
    "pkg": "package",
    "pkgs": "packages",
    "dir": "directory",
    "dirs": "directories",
    "approx": "approximately",
    "esp": "especially",
    "wanna": "want to",
    "gonna": "going to",
    "gotta": "got to",
    "kinda": "kind of",
    "sorta": "sort of",
    "dont": "don't",
    "cant": "can't",
    "wont": "won't",
    "shouldnt": "shouldn't",
    "couldnt": "couldn't",
    "wouldnt": "wouldn't",
    "doesnt": "doesn't",
    "didnt": "didn't",
    "isnt": "isn't",
    "arent": "aren't",
    "wasnt": "wasn't",
    "werent": "weren't",
    "hasnt": "hasn't",
    "havent": "haven't",
    "hadnt": "hadn't",
    "im": "I'm",
    "ive": "I've",
    "youre": "you're",
    "youve": "you've",
    "theyre": "they're",
    "weve": "we've",
    "lets": "let's",
    "thats": "that's",
    "whats": "what's",
    "heres": "here's",
    "theres": "there's",
}

# Phrasal verb compound fixes at the start of an imperative or after "please"/"to"/"let's"
_SETUP_VERB_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?<=^)|(?<=\bplease\s)|(?<=\bto\s)|(?<=\blet's\s))\b(setup)\b(?=\s+(?:a|an|the|[A-Za-z0-9_⟦]))",
    re.IGNORECASE,
)

# Trailing courtesy "thanks" or "thank you" after a clause of >= 3 words on the same line
_TRAILING_THANKS_RE: Final[re.Pattern[str]] = re.compile(
    r"^([^\n]+?[ \t]+\S+[ \t]+\S+?)[ \t]+(thanks|thank you)([.!?]*)$",
    re.IGNORECASE,
)

# Words before which "lets" is a 3rd-person singular verb ("this lets you") rather than imperative "let's"
_LETS_SUBJECT_WORDS: Final[frozenset[str]] = frozenset(
    {
        "it",
        "this",
        "that",
        "which",
        "what",
        "who",
        "he",
        "she",
        "one",
        "only",
        "also",
        "never",
        "always",
        "still",
        "just",
    }
)

# Words before which "lets" is imperative ("let's") even mid-sentence
_LETS_CLAUSE_OPENERS: Final[frozenset[str]] = frozenset(
    {"and", "but", "so", "then", "or", "ok", "okay", "hey", "now", "first", "next", "please", "pls", "plz"}
)

# Pronouns / question words adjacent to which lowercase "r" means "are" ("we r", "u r", "r u")
_R_PRONOUN_CONTEXT: Final[frozenset[str]] = frozenset(
    {"u", "you", "we", "they", "there", "these", "those", "who", "what", "where", "why", "how"}
)

# Prepositions before which "R" / "r" is likely the R language or a variable ("in R", "using R")
_R_PREPOSITIONS: Final[frozenset[str]] = frozenset(
    {"in", "using", "with", "for", "from", "to", "into", "of", "on", "like", "language", "version", "type", "variable"}
)


def _prev_next_words(text: str, start: int, end: int) -> tuple[str, str, str]:
    """Return `(prev_punct_or_boundary, prev_word_lower, next_word_lower)` around `[start:end]`."""
    before = text[:start]
    after = text[end:]
    stripped_before = before.rstrip()
    boundary_char = stripped_before[-1] if stripped_before else "^"
    m_prev = re.search(r"([A-Za-z0-9']+)\s*$", before)
    prev_w = m_prev.group(1).lower() if m_prev else ""
    m_next = re.match(r"\s*([A-Za-z0-9']+)", after)
    next_w = m_next.group(1).lower() if m_next else ""
    return boundary_char, prev_w, next_w


def _is_safe_contextual_shorthand(text: str, match: re.Match[str], low: str) -> bool:
    """
    Guard ambiguous shorthand tokens (`lets`, `r`, `u`, `id`) against false-positive expansions
    in technical prose while keeping chat-shorthand expansions intact.
    """
    word = match.group(1)
    start, end = match.span(1)
    boundary_char, prev_w, next_w = _prev_next_words(text, start, end)

    if low == "id":
        # Never expand `id` -> `I'd` in technical prompts (always collides with identifier "ID")
        return False

    if low == "lets":
        # Imperative "lets" ("let's") occurs at sentence/clause boundaries or after conjunctions,
        # never after a singular subject pronoun/noun ("this lets you", "it lets the user", "function lets us").
        if prev_w in _LETS_SUBJECT_WORDS:
            return False
        if boundary_char in ("^", ".", "!", "?", ";", ":", ",", "-", "(", "[") or not prev_w:
            return True
        return prev_w in _LETS_CLAUSE_OPENERS

    if low == "r":
        # Never expand uppercase `R` (the R programming language) unless the entire sentence is uppercase
        if word == "R":
            return False
        if prev_w in _R_PREPOSITIONS:
            return False
        return bool(prev_w in _R_PRONOUN_CONTEXT or next_w in _R_PRONOUN_CONTEXT)

    if low == "u":
        # Only expand lowercase `u` (never uppercase `U` which is often a generic type parameter or unit)
        return word != "U"

    return True


def load_shorthand_file(path: Path | str | None = None) -> dict[str, str]:
    mapping = dict(DEFAULT_SHORTHAND)
    if path is None:
        return mapping
    file_path = Path(path)
    if not file_path.exists():
        return mapping
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=>" not in line:
            continue
        k, v = line.split("=>", 1)
        k_clean = k.strip().lower()
        v_clean = v.strip()
        if k_clean and v_clean:
            mapping[k_clean] = v_clean
    return mapping


def _apply_case(source: str, replacement: str) -> str:
    """Preserve initial capitalization or ALL-CAPS if source had it."""
    if not source or not replacement:
        return replacement
    if replacement.startswith(("I'", "I ", "TL;DR")):
        return replacement
    if source.isupper() and len(source) > 1:
        return replacement.upper()
    if source[0].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement


_WORD_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_/.@-])\b([A-Za-z0-9']+)\b(?![A-Za-z0-9_/.@-])"
)
_NON_ALNUM_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9']")


@lru_cache(maxsize=256)
def _compile_special_shorthand_re(special: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?:(?<=^)|(?<=[\s(\[\"']))({re.escape(special)})(?=\s|$|[.,;!?)\"'])",
        re.IGNORECASE,
    )


def expand_shorthand(
    text: str,
    mapping: dict[str, str] | None = None,
) -> str:
    """
    Expand whole-word shorthand tokens in `text`, skipping any `⟦n⟧` placeholders.
    Also normalizes imperative `setup <noun>` -> `set up <noun>` and adds a comma
    before a trailing `thanks` / `thank you` at the end of a request sentence.
    """
    if not text:
        return text

    shorthand_map = mapping or DEFAULT_SHORTHAND

    # 1. Handle slash/punctuation abbreviations first (e.g. `w/o`, `w/`, `b/c`, `tl;dr`, custom `r/w`)
    out = text
    special_keys = sorted(
        (k for k in shorthand_map if _NON_ALNUM_RE.search(k)),
        key=len,
        reverse=True,
    )
    for special in special_keys:
        pattern = _compile_special_shorthand_re(special)
        rep = shorthand_map[special]

        def _replace_special(match: re.Match[str], replacement: str = rep) -> str:
            return _apply_case(match.group(1), replacement)

        out = pattern.sub(_replace_special, out)

    # 2. Whole-word token expansion (ignoring tokens adjacent to `⟦`, `⟧`, `/`, `.`, `-`, `_`)
    def _replace_word(match: re.Match[str]) -> str:
        word = match.group(1)
        low = word.lower()
        if low in shorthand_map and _is_safe_contextual_shorthand(out, match, low):
            return _apply_case(word, shorthand_map[low])
        return word

    out = _WORD_PATTERN.sub(_replace_word, out)

    # 3. Imperative "setup <target>" -> "set up <target>"
    out = _SETUP_VERB_RE.sub(
        lambda m: "Set up" if m.group(1)[0].isupper() else "set up",
        out,
    )

    # 4. Add comma before trailing "thanks" / "thank you" on multi-word requests
    m_thanks = _TRAILING_THANKS_RE.match(out.strip())
    if m_thanks:
        prefix, thanks_word, punct = m_thanks.groups()
        if not prefix.endswith((",", ".", "!", "?", ";", ":")):
            out = f"{prefix}, {thanks_word.lower()}{punct}"

    return out