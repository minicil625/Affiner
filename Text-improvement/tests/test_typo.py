"""
Unit tests for `textprompt/typo.py` and full integration with `promptcore.rules.pipeline` (Task 2.3 AC).
"""

from __future__ import annotations

from pathlib import Path

from promptcore.rules.pipeline import RulePipeline
from promptcore.vocab import Vocabulary

from textprompt.typo import TypoEngine


def test_full_pipeline_with_symspell_headline_ac(shared_typo_engine: TypoEngine) -> None:
    """
    Task 2.2 + 2.3 headline AC:
    "um pls fix teh bug in app dot py thx" -> "Please fix the bug in app.py, thanks."
    """
    vocab_file = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    shorthand_file = Path(__file__).resolve().parent.parent / "shorthand.txt"
    pipeline = RulePipeline.from_paths(vocab_file, shorthand_file, input_type="typed")

    res = pipeline.run(
        "um pls fix teh bug in app dot py thx",
        typo_hook=shared_typo_engine.process_masked_text,
    )
    assert res.text == "Please fix the bug in app.py, thanks."
    assert res.signals.can_take_fast_path() is True


def test_vocabulary_and_protected_spans_are_never_corrupted(shared_typo_engine: TypoEngine) -> None:
    vocab_file = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    pipeline = RulePipeline.from_paths(vocab_file, input_type="typed")

    raw = "use fastapi with pydantic, symspellpy, rapidfuzz, and `custom_var_xyz` in app.py"
    res = pipeline.run(raw, typo_hook=shared_typo_engine.process_masked_text)
    assert "FastAPI" in res.text
    assert "Pydantic" in res.text
    assert "symspellpy" in res.text
    assert "RapidFuzz" in res.text
    assert "`custom_var_xyz`" in res.text
    assert "app.py" in res.text
    assert res.signals.unresolved_typos == 0


def test_language_guard_skips_non_english_input(shared_typo_engine: TypoEngine) -> None:
    """
    Task 2.3 AC: If > 40% of words aren't English (e.g. Indonesian), SymSpell and
    English shorthand rules are skipped and `non_english=True` is set.
    """
    pipeline = RulePipeline(input_type="typed")

    indonesian_input = "tolong perbaiki kesalahan pada fungsi autentikasi pengguna sekarang"
    res = pipeline.run(indonesian_input, typo_hook=shared_typo_engine.process_masked_text)

    assert res.signals.non_english is True
    assert res.signals.can_take_fast_path() is False
    # Words should not be mangled into English words by SymSpell
    assert "tolong" in res.text.lower()
    assert "perbaiki" in res.text.lower()


def test_synthetic_typo_set_accuracy_over_95_percent(
    shared_typo_engine: TypoEngine,
    shared_symspell_cache_path: Path,
) -> None:
    """
    Task 2.3 AC: >= 95% of synthetic typos corrected, JSON cache hydrates cleanly.
    """
    assert shared_symspell_cache_path.exists()

    # Reload from the session JSON cache to verify safe cache hydration round-trip
    vocab_file = Path(__file__).resolve().parent.parent / "vocabulary.txt"
    cached_engine = TypoEngine(
        vocab=Vocabulary.from_file(vocab_file),
        lazy_load=False,
        pickle_cache_path=shared_symspell_cache_path,
    )

    typo_pairs = [
        ("teh", "the"),
        ("taht", "that"),
        ("wiht", "with"),
        ("recieve", "receive"),
        ("seperate", "separate"),
        ("definately", "definitely"),
        ("occured", "occurred"),
        ("untill", "until"),
        ("enviroment", "environment"),
        ("responce", "response"),
        ("calender", "calendar"),
        ("necesary", "necessary"),
        ("wierd", "weird"),
        ("accomodate", "accommodate"),
        ("arguement", "argument"),
        ("maintainance", "maintenance"),
        ("independant", "independent"),
        ("existance", "existence"),
        ("implementaton", "implementation"),
        ("functon", "function"),
        ("varible", "variable"),
        ("databse", "database"),
        ("authantication", "authentication"),
        ("configuraton", "configuration"),
        ("conection", "connection"),
        ("applicaiton", "application"),
        ("perfromance", "performance"),
        ("paramter", "parameter"),
        ("repositry", "repository"),
        ("mesage", "message"),
    ]

    corrected_count = 0
    for wrong, right in typo_pairs:
        out, _ = cached_engine.process_masked_text(f"please check {wrong} value")
        if f"please check {right} value" == out:
            corrected_count += 1

    accuracy = corrected_count / len(typo_pairs)
    assert accuracy >= 0.95, f"Expected >= 95% accuracy, got {accuracy:.1%}"


def test_typo_engine_uses_safe_json_cache_instead_of_pickle(tmp_path: Path) -> None:
    import json

    mini_dict = tmp_path / "mini_freq.txt"
    mini_dict.write_text("connection 310000000\nmessage 420000000\n", encoding="utf-8")

    legacy_pkl_path = tmp_path / "symspell.pkl"
    # Even if a legacy .pkl path is passed, TypoEngine writes a pure .json sibling and never unpickles
    legacy_pkl_path.write_bytes(b"NOT_A_PICKLE_AND_NEVER_LOADED")

    TypoEngine(dictionary_path=mini_dict, lazy_load=False, pickle_cache_path=legacy_pkl_path)
    json_cache = tmp_path / "symspell.json"
    assert json_cache.exists()
    data = json.loads(json_cache.read_text(encoding="utf-8"))
    assert data["sig"][0] == "symspell_json_v3"
    assert "connection" in data["words"]

    # Second instance hydrates cleanly from JSON cache and corrects typos identically
    e2 = TypoEngine(dictionary_path=mini_dict, lazy_load=False, pickle_cache_path=legacy_pkl_path)
    out, _ = e2.process_masked_text("fix teh conection bug")
    assert out == "fix the connection bug"