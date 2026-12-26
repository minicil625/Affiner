"""
Shared session-scoped SymSpell fixtures for `Text-improvement/tests` so the
82k-word English frequency dictionary is built once per pytest session instead of
being rebuilt from scratch in every test (~38s -> ~3-5s).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from promptcore.vocab import Vocabulary

from textprompt.typo import TypoEngine


@pytest.fixture(scope="session")
def shared_symspell_cache_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = tmp_path_factory.mktemp("symspell_cache")
    return cache_dir / "symspell.json"


@pytest.fixture(scope="session")
def shared_typo_engine(shared_symspell_cache_path: Path) -> TypoEngine:
    vocab_file = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    vocab = Vocabulary.from_file(vocab_file)
    return TypoEngine(
        vocab=vocab,
        lazy_load=False,
        pickle_cache_path=shared_symspell_cache_path,
    )
