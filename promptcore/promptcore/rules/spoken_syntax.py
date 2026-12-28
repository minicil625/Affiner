"""
Spoken syntax converter (Task 2.2):
- `app dot py` -> `app.py`
- `dash b` -> `-b`, `double dash force` -> `--force`
- `feature slash login` -> `feature/login`
- `user underscore id` -> `user_id`
- `camel case get user id` -> `getUserId`
- `pascal case user profile` -> `UserProfile`
- `snake case user id` -> `user_id`
- `kebab case my component` -> `my-component`
- Standalone CLI commands (`git checkout -b feature/login`) -> `` `git checkout -b feature/login` ``
"""

from __future__ import annotations

import re
from typing import Final

from promptcore.masking import KNOWN_EXTENSIONS

# 1. Explicit casing directives: "camel case X Y [Z]", "pascal case X Y", "snake case X Y", "kebab case X Y"
_CASE_DIRECTIVE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(camel|pascal|snake|kebab|screaming\s+snake)\s+case\s+([A-Za-z0-9]+(?:\s+[A-Za-z0-9]+){1,3})\b",
    re.IGNORECASE,
)

# Stopwords that shouldn't be absorbed into the tail of a casing directive
_CASE_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "from",
        "by",
        "and",
        "or",
        "but",
        "then",
        "please",
        "thanks",
        "is",
        "are",
        "was",
        "were",
        "right",
        "now",
        "here",
        "there",
        "today",
        "tomorrow",
        "immediately",
        "already",
        "instead",
        "asap",
        "quickly",
        "also",
        "too",
        "that",
        "this",
        "which",
        "when",
        "where",
        "so",
        "because",
        "if",
        "into",
        "using",
        "about",
    }
)

# 2. Spoken filenames: "app dot py" -> "app.py", "package dot json" -> "package.json"
_SPOKEN_FILE_RE: Final[re.Pattern[str]] = re.compile(
    rf"\b([A-Za-z0-9_-]+)\s+dot\s+({KNOWN_EXTENSIONS})\b",
    re.IGNORECASE,
)

# 3. Spoken flags: "double dash force" -> "--force", "double hyphen dry run" -> "--dry-run",
#    "double dash max tokens equals 200" -> "--max-tokens=200"
_DOUBLE_DASH_EQUALS_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:double\s+dash|double\s+hyphen|dash\s+dash)\s+"
    r"([A-Za-z0-9]+)(?:\s+(?:(?:dash|hyphen)\s+)?([A-Za-z0-9]+))?\s+equals\s+([A-Za-z0-9_.-]+)\b",
    re.IGNORECASE,
)

_DOUBLE_DASH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:double\s+dash|double\s+hyphen|dash\s+dash)\s+([A-Za-z0-9]+)(?:\s+(?:dash|hyphen)\s+([A-Za-z0-9]+))?\b",
    re.IGNORECASE,
)

# English stopwords, adjectives, and verbs that indicate prose (e.g. "add a hyphen in",
# "trailing slash breaks routing", "leading underscore means private", "double dash creates a flag")
# rather than spoken CLI flags or path/identifier tokens.
_PROSE_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a", "an", "the", "in", "on", "at", "to", "for", "with", "from", "by", "of",
        "and", "or", "but", "is", "are", "was", "were", "be", "as", "it", "if", "so",
        "no", "not", "do", "go", "up", "my", "we", "he", "me", "us", "you", "all",
        "can", "had", "has", "her", "his", "how", "its", "let", "may", "new", "now",
        "old", "one", "our", "out", "put", "say", "see", "she", "too", "two", "use",
        "way", "who", "did", "get", "that", "this", "your", "their", "any", "each",
        "every", "into", "onto", "over", "under", "after", "before", "between", "without",
        "trailing", "leading", "forward", "back", "extra", "single", "double",
        "breaks", "means", "creates", "causes", "makes", "allows", "needs", "takes",
        "gives", "shows", "indicates", "signals", "marks", "starts", "ends", "followed",
        "key", "keys", "char", "character", "symbol", "sign", "mark",
    }
)

# Articles preceding "dash"/"hyphen" in prose ("a hyphen in", "the dash from")
_PROSE_ARTICLES: Final[frozenset[str]] = frozenset({"a", "an", "the"})

# Single-letter or short CLI flag: "dash b" -> "-b", "dash rf" -> "-rf"
_SINGLE_DASH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:dash|hyphen)\s+([A-Za-z0-9]{1,3})\b",
    re.IGNORECASE,
)

# 4. Spoken slash paths: "feature slash login" -> "feature/login", "src slash main.py" -> "src/main.py"
_SPOKEN_SLASH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z0-9_.-]+)(?:\s+slash\s+([A-Za-z0-9_.-]+))+",
    re.IGNORECASE,
)

# 5. Spoken underscore identifiers: "user underscore id" -> "user_id"
_SPOKEN_UNDERSCORE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z0-9]+)(?:\s+underscore\s+([A-Za-z0-9]+))+",
    re.IGNORECASE,
)

# 6. Standalone CLI command detection (e.g., "git checkout -b feature/login")
_CLI_COMMAND_FULL_RE: Final[re.Pattern[str]] = re.compile(
    r"^((?:git|docker|kubectl|npm|pnpm|yarn|bun|uv|pip|pytest|ruff|cargo|go|python|node|npx|curl|ssh|chmod|chown|mkdir|rm|cp|mv)\s+"
    r"(?:checkout|commit|push|pull|merge|rebase|branch|status|log|diff|clone|init|add|reset|stash|tag|fetch|"
    r"run|build|compose|exec|ps|images|logs|apply|get|describe|delete|install|add|remove|test|sync|lock|venv|-[A-Za-z0-9-]+)"
    r"(?:\s+[^\s`]+)*)$"
)


def _format_cased_words(style: str, words: list[str]) -> str:
    low_words = [w.lower() for w in words]
    norm_style = re.sub(r"\s+", "_", style.lower())
    if norm_style == "camel":
        return low_words[0] + "".join(w.capitalize() for w in low_words[1:])
    if norm_style == "pascal":
        return "".join(w.capitalize() for w in low_words)
    if norm_style == "snake":
        return "_".join(low_words)
    if norm_style == "kebab":
        return "-".join(low_words)
    if norm_style == "screaming_snake":
        return "_".join(w.upper() for w in low_words)
    return " ".join(words)


_INTERNAL_CASE_CONNECTORS: Final[frozenset[str]] = frozenset({"by"})


def _replace_case_directive(match: re.Match[str]) -> str:
    style = match.group(1)
    raw_words = match.group(2).split()
    kept: list[str] = []
    trailing: list[str] = []
    for idx, w in enumerate(raw_words):
        lw = w.lower()
        if idx >= 2 and lw in _CASE_STOPWORDS:
            if (
                lw in _INTERNAL_CASE_CONNECTORS
                and idx + 1 < len(raw_words)
                and raw_words[idx + 1].lower() not in _CASE_STOPWORDS
            ):
                kept.append(w)
                continue
            trailing = raw_words[idx:]
            break
        kept.append(w)
    if len(kept) < 2:
        return match.group(0)
    formatted = _format_cased_words(style, kept)
    return f"{formatted} {' '.join(trailing)}" if trailing else formatted


def _replace_spoken_flags(text: str) -> str:
    """Convert spoken CLI flags (`double dash force`, `dash b`, `double dash max tokens equals 200`)."""
    def _double_dash_equals_repl(match: re.Match[str]) -> str:
        p1 = match.group(1).lower()
        p2 = match.group(2)
        val = match.group(3)
        return f"--{p1}-{p2.lower()}={val}" if p2 else f"--{p1}={val}"

    def _double_dash_repl(match: re.Match[str]) -> str:
        p1 = match.group(1).lower()
        p2 = match.group(2)
        if p1 in _PROSE_STOPWORDS and not p2:
            return match.group(0)
        return f"--{p1}-{p2.lower()}" if p2 else f"--{p1}"

    out = _DOUBLE_DASH_EQUALS_RE.sub(_double_dash_equals_repl, text)
    out = _DOUBLE_DASH_RE.sub(_double_dash_repl, out)

    def _single_dash_repl(match: re.Match[str]) -> str:
        flag = match.group(1)
        if flag.lower() in _PROSE_STOPWORDS and len(flag) >= 2:
            return match.group(0)
        before = out[: match.start()].rstrip()
        if before:
            prev_word = before.rsplit(None, 1)[-1].strip(".,;:!?()[]\"'").lower()
            if prev_word in _PROSE_ARTICLES:
                return match.group(0)
        return f"-{flag}"

    return _SINGLE_DASH_RE.sub(_single_dash_repl, out)


def _replace_joined_tokens(text: str, pattern: re.Pattern[str], keyword: str, sep: str) -> str:
    split_re = re.compile(rf"\s+{keyword}\s+", re.IGNORECASE)

    def _repl(match: re.Match[str]) -> str:
        full = match.group(0)
        parts = split_re.split(full)
        if any(p.lower() in _PROSE_STOPWORDS for p in parts):
            return full
        return sep.join(parts)

    return pattern.sub(_repl, text)


def _is_standalone_cli_command(stripped: str) -> bool:
    """Return True if `stripped` is a standalone CLI invocation, avoiding English prose like `go get the logs`."""
    if stripped.startswith("`") or not _CLI_COMMAND_FULL_RE.match(stripped):
        return False
    tokens = stripped.split()
    if len(tokens) >= 2 and tokens[0] == "go" and tokens[1] in ("get", "run", "build", "test", "install"):
        args = tokens[2:]
        if not args:
            return tokens[1] in ("build", "test")
        # Require at least one path/module/flag/version argument (e.g. `./...`, `github.com/a/b`, `-u`, `main.go`)
        if not any(any(ch in arg for ch in ("/", ".", "-", "@")) for arg in args):
            return False
    return True


def convert_spoken_syntax(text: str) -> str:
    """Convert spoken developer syntax into literal code/path/CLI tokens."""
    if not text:
        return text

    out = _CASE_DIRECTIVE_RE.sub(_replace_case_directive, text)
    out = _SPOKEN_FILE_RE.sub(lambda m: f"{m.group(1)}.{m.group(2).lower()}", out)
    out = _replace_spoken_flags(out)
    out = _replace_joined_tokens(out, _SPOKEN_SLASH_RE, "slash", "/")
    out = _replace_joined_tokens(out, _SPOKEN_UNDERSCORE_RE, "underscore", "_")

    stripped = out.strip()
    if _is_standalone_cli_command(stripped):
        out = f"`{stripped}`"

    return out