"""
Shared session-scoped SymSpell fixtures for `affiner/tests` so the
82k-word English frequency dictionary is built once per pytest session instead of
being rebuilt from scratch in every test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from affiner.typo import TypoEngine
from promptcore.vocab import Vocabulary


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


@pytest.fixture(autouse=True)
def _isolate_affiner_appdata(
    monkeypatch: pytest.MonkeyPatch,
    shared_symspell_cache_path: Path,
    shared_typo_engine: TypoEngine,
) -> None:
    """Keep test runs isolated from host AppData and share the prebuilt symspell.json cache."""
    import affiner.main as af_main

    _ = shared_typo_engine  # ensure symspell.json exists before any orchestrator starts
    monkeypatch.setattr(af_main, "get_affiner_appdata_dir", lambda: shared_symspell_cache_path.parent)
