"""
Vocabulary loading, canonical casing map, and per-input LLM hint matching (exact + fuzzy).
Implements §4.9 and Task 2.2.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

from rapidfuzz import fuzz

WORD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+#._/-]+")
DEFAULT_VOCAB_PATH: Final[Path] = Path(__file__).resolve().parent / "data" / "vocabulary.txt"

# Common everyday English words that also appear as product/tool names in vocabulary.txt.
# They remain available for `<vocabulary>` LLM hints and explicit alias mapping (e.g. `golang => Go`),
# but are NOT unconditionally auto-capitalized in `apply_vocabulary_casing()` when written in lowercase.
AMBIGUOUS_ENGLISH_TERMS: Final[frozenset[str]] = frozenset(
    {
        "go",
        "render",
        "resend",
        "cursor",
        "lambda",
        "clerk",
        "stripe",
        "swift",
        "rust",
        "flask",
        "pillow",
        "yarn",
        "helm",
        "linear",
        "notion",
        "make",
        "hatch",
        "ruff",
        "click",
        "rich",
        "black",
        "poetry",
        "ray",
        "spark",
        "vault",
        "atlas",
        "aurora",
        "dart",
        "elixir",
        "ruby",
        "express",
        "echo",
        "fiber",
        "gin",
        "rocket",
        "warp",
        "spring",
        "rails",
        "celery",
        "temporal",
        "fly",
        "surge",
        "railway",
        "modal",
        "edge",
        "brave",
        "arc",
        "slack",
        "discord",
        "zoom",
        "teams",
        "bun",
        "solid",
        "ember",
        "next",
        "remix",
        "astro",
        "react",
        "cargo",
        "sentry",
        "tornado",
        "convex",
        "electron",
        "drizzle",
        "alpine",
        "envoy",
        "rollup",
        "scoop",
        "quart",
        "playwright",
        "sass",
        "watchdog",
        "angular",
    }
)


class Vocabulary:
    """
    Manages technical terms and alias -> Canonical mappings from the canonical
    `promptcore/data/vocabulary.txt` base dictionary plus optional per-app user overrides.
    Used by:
      1. `rules/capitalization.py` for deterministic casing
      2. `vocab.hints(text)` for exact + fuzzy `<vocabulary>` hints in the LLM user message
      3. `textprompt/typo.py` to exempt tech terms from SymSpell correction
    """

    def __init__(self, terms_map: dict[str, str] | None = None) -> None:
        # Maps lowercase alias/term -> Canonical form (e.g. "postgres" -> "PostgreSQL")
        self.canonical_map: dict[str, str] = {}
        # Maps space-collapsed lowercase key -> Canonical form (e.g. "fastapi" -> "FastAPI")
        self.collapsed_map: dict[str, str] = {}
        # Set of all lowercase single-word tokens belonging to the vocabulary
        self.known_words: set[str] = set()
        # User-added canonical terms (prioritized first in STT prompts so they aren't truncated)
        self.user_terms: list[str] = []

        if terms_map:
            for k, v in terms_map.items():
                self.add_entry(k, v)

    def add_entry(self, alias: str, canonical: str | None = None, *, is_user: bool = False) -> None:
        clean_alias = alias.strip()
        if not clean_alias or clean_alias.startswith("#"):
            return
        clean_canonical = (canonical or clean_alias).strip()
        low_alias = clean_alias.lower()
        low_canon = clean_canonical.lower()

        self.canonical_map[low_alias] = clean_canonical
        self.canonical_map.setdefault(low_canon, clean_canonical)

        if is_user and clean_canonical not in self.user_terms:
            self.user_terms.append(clean_canonical)

        collapsed_alias = re.sub(r"[\s._-]+", "", low_alias)
        if len(collapsed_alias) >= 3:
            self.collapsed_map[collapsed_alias] = clean_canonical

        collapsed_canon = re.sub(r"[\s._-]+", "", low_canon)
        if len(collapsed_canon) >= 3:
            self.collapsed_map.setdefault(collapsed_canon, clean_canonical)

        for part in re.findall(r"[A-Za-z0-9]+", low_alias):
            self.known_words.add(part)
        for part in re.findall(r"[A-Za-z0-9]+", low_canon):
            self.known_words.add(part)

    def _merge_file(self, file_path: Path, *, is_user: bool = False) -> None:
        if not file_path.exists():
            return
        for raw_line in file_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=>" in line:
                left, right = line.split("=>", 1)
                self.add_entry(left.strip(), right.strip(), is_user=is_user)
            else:
                self.add_entry(line, line, is_user=is_user)

    @classmethod
    def from_file(cls, path: Path | str | None = None) -> Vocabulary:
        vocab = cls(_DEFAULT_BUILTIN_VOCAB)
        vocab._merge_file(DEFAULT_VOCAB_PATH, is_user=False)
        if path is not None:
            vocab._merge_file(Path(path), is_user=True)
        return vocab

    def prioritized_terms(self) -> list[str]:
        """Return deduplicated canonical terms with user-defined entries first."""
        ordered: list[str] = []
        seen: set[str] = set()
        for term in self.user_terms:
            if term not in seen:
                seen.add(term)
                ordered.append(term)
        for term in self.canonical_map.values():
            if term not in seen:
                seen.add(term)
                ordered.append(term)
        return ordered

    def is_vocab_term(self, text: str) -> bool:
        low = text.strip().lower()
        return low in self.canonical_map or re.sub(r"[\s._-]+", "", low) in self.collapsed_map

    def get_canonical(self, text: str) -> str | None:
        low = text.strip().lower()
        if low in self.canonical_map:
            return self.canonical_map[low]
        collapsed = re.sub(r"[\s._-]+", "", low)
        return self.collapsed_map.get(collapsed)

    @staticmethod
    def _record_hint(
        canon: str,
        matched: list[str],
        seen: set[str],
        max_terms: int,
    ) -> None:
        if canon not in seen and len(matched) < max_terms:
            seen.add(canon)
            matched.append(canon)

    def _collect_exact_hints(
        self,
        words: list[str],
        matched: list[str],
        seen: set[str],
        max_terms: int,
    ) -> None:
        n = len(words)
        for i in range(n):
            for width in (1, 2, 3):
                if i + width > n:
                    continue
                phrase = " ".join(words[i : i + width])
                exact = self.canonical_map.get(phrase)
                if exact is not None:
                    self._record_hint(exact, matched, seen, max_terms)
                    continue
                collapsed = re.sub(r"[\s._-]+", "", phrase)
                if len(collapsed) >= 4 and collapsed in self.collapsed_map:
                    self._record_hint(self.collapsed_map[collapsed], matched, seen, max_terms)

    def _best_fuzzy_canon(self, win: str, fuzzy_threshold: float) -> str | None:
        best_score = 0.0
        best_canon: str | None = None
        for key, canon in self.collapsed_map.items():
            if len(key) < 5 or abs(len(key) - len(win)) > 2 or key[0] != win[0]:
                continue
            score = fuzz.ratio(win, key)
            if score >= fuzzy_threshold and score > best_score:
                best_score = score
                best_canon = canon
        return best_canon

    def _collect_fuzzy_hints(
        self,
        words: list[str],
        matched: list[str],
        seen: set[str],
        max_terms: int,
        fuzzy_threshold: float,
    ) -> None:
        n = len(words)
        candidate_windows = [
            collapsed_win
            for i in range(n)
            for width in (1, 2, 3)
            if i + width <= n
            and len(collapsed_win := re.sub(r"[\s._-]+", "", "".join(words[i : i + width]))) >= 5
        ]
        for win in candidate_windows:
            if len(matched) >= max_terms:
                break
            direct = self.collapsed_map.get(win)
            if direct is not None:
                self._record_hint(direct, matched, seen, max_terms)
                continue
            best_canon = self._best_fuzzy_canon(win, fuzzy_threshold)
            if best_canon is not None:
                self._record_hint(best_canon, matched, seen, max_terms)

    def hints(
        self,
        text: str,
        max_terms: int = 30,
        fuzzy_threshold: float = 85.0,
    ) -> list[str]:
        """
        Return up to `max_terms` canonical vocabulary terms matched in `text`
        via exact case-insensitive lookup OR fuzzy matching (rapidfuzz >= 85
        on space-collapsed 1-3-word windows, catching "fast api" -> "FastAPI"
        and "post gress" -> "PostgreSQL").
        """
        if not text or not text.strip():
            return []

        words = WORD_TOKEN_RE.findall(text.lower())
        if not words:
            return []

        matched: list[str] = []
        seen: set[str] = set()
        self._collect_exact_hints(words, matched, seen, max_terms)
        if len(matched) < max_terms:
            self._collect_fuzzy_hints(words, matched, seen, max_terms, fuzzy_threshold)
        return matched

    def format_user_tag(self, text: str, max_terms: int = 30) -> str:
        """Format matched terms as `<vocabulary>Term1, Term2</vocabulary>` or empty string."""
        found = self.hints(text, max_terms=max_terms)
        if not found:
            return ""
        return f"<vocabulary>{', '.join(found)}</vocabulary>"


_DEFAULT_BUILTIN_VOCAB: Final[dict[str, str]] = {
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "fastapi": "FastAPI",
    "pydantic": "Pydantic",
    "nextjs": "Next.js",
    "next.js": "Next.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "vuejs": "Vue.js",
    "vue.js": "Vue.js",
    "reactjs": "React",
    "react": "React",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "python": "Python",
    "pytorch": "PyTorch",
    "tensorflow": "TensorFlow",
    "sqlite": "SQLite",
    "mongodb": "MongoDB",
    "dynamodb": "DynamoDB",
    "redis": "Redis",
    "graphql": "GraphQL",
    "grpc": "gRPC",
    "trpc": "tRPC",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "k8s": "K8s",
    "kubectl": "kubectl",
    "cube control": "kubectl",
    "kube control": "kubectl",
    "github": "GitHub",
    "gitlab": "GitLab",
    "heroku": "Heroku",
    "fly.io": "Fly.io",
    "vscode": "VS Code",
    "tailwind": "Tailwind CSS",
    "tailwindcss": "Tailwind CSS",
    "supabase": "Supabase",
    "prisma": "Prisma",
    "sqlalchemy": "SQLAlchemy",
    "pytest": "pytest",
    "symspell": "SymSpell",
    "rapidfuzz": "RapidFuzz",
    "pyinstaller": "PyInstaller",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "groq": "Groq",
    "cerebras": "Cerebras",
    "openrouter": "OpenRouter",
    "mistral": "Mistral",
    "json": "JSON",
    "yaml": "YAML",
    "toml": "TOML",
    "jwt": "JWT",
    "oauth": "OAuth",
    "api": "API",
    "apis": "APIs",
    "cli": "CLI",
    "sdk": "SDK",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
    "url": "URL",
    "urls": "URLs",
    "llm": "LLM",
    "llms": "LLMs",
}