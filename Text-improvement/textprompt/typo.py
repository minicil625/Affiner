"""
SymSpell typo correction wrapper + non-English language guard (Task 2.3).
- Loads SymSpell(max_dictionary_edit_distance=2, prefix_length=7) lazily in a background thread
  and caches the built index as safe JSON (`symspell.json`).
- Exempts vocabulary terms and shorthand keys in `_is_known_word()` without polluting rankings.
- Skips tokens that are known, have digits or inner capitals, are <= 2 chars, or are `⟦n⟧` placeholders.
- Language guard: skips SymSpell and sets `FastPathSignals.non_english = True` when >40% of
  candidate words have no confident English fix, or when >=4 words have >=70% weak-English ratio
  (with >=2 unknown words).
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.resources
import json
import logging
import os
import re
import tempfile
import threading
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Final

from symspellpy import SymSpell, Verbosity

from promptcore.rules.shorthand import DEFAULT_SHORTHAND
from promptcore.signals import FastPathSignals
from promptcore.vocab import Vocabulary

logger = logging.getLogger(__name__)

HIGH_FREQ_THRESHOLD: Final[int] = 5_000

# Word tokenizer with Unicode-aware non-word boundaries so tokens like `http2`, `base64`, `llama3`,
# `snake_case`, accented Unicode words (`café`, `résumé`, `código`), and contractions with straight
# or curly apostrophes (`couldn't`, `couldn’t`) are never sliced mid-word.
_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![⟦\w])([A-Za-z]+(?:['’][A-Za-z]+)?)(?![⟧\w])"
)
# Non-ASCII alphabetic words (e.g., `café`, `système`, `código`, Cyrillic/CJK/etc.) counted as
# foreign candidates in the language guard without mutating them.
_NON_ASCII_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![⟦\w])([^\W\d_]*[^\x00-\x7F][^\W\d_]*)(?![⟧\w])"
)

# Common English contractions that do not appear with apostrophes in frequency_dictionary_en_82_765.txt
_COMMON_CONTRACTIONS: Final[frozenset[str]] = frozenset(
    {
        "ain't", "aren't", "can't", "couldn't", "didn't", "doesn't", "don't",
        "hadn't", "hasn't", "haven't", "he'd", "he'll", "he's", "here's",
        "how's", "i'd", "i'll", "i'm", "i've", "isn't", "it'd", "it'll", "it's",
        "let's", "mustn't", "shan't", "she'd", "she'll", "she's", "shouldn't",
        "that'd", "that'll", "that's", "there's", "they'd", "they'll", "they're",
        "they've", "wasn't", "we'd", "we'll", "we're", "we've", "weren't",
        "what's", "where's", "who's", "won't", "wouldn't", "you'd", "you'll",
        "you're", "you've",
    }
)

# High-frequency seed words & common developer vocabulary so tests work even before external dict download
_SEED_ENGLISH_FREQUENCIES: Final[dict[str, int]] = {
    "the": 23_135_851_162,
    "of": 13_151_942_776,
    "and": 12_997_637_966,
    "to": 12_136_980_858,
    "a": 9_081_174_698,
    "in": 8_469_404_971,
    "for": 5_933_321_709,
    "is": 4_705_743_816,
    "on": 3_750_423_199,
    "that": 3_400_031_103,
    "by": 3_350_048_871,
    "this": 3_228_469_771,
    "with": 3_183_110_675,
    "from": 2_275_595_356,
    "it": 2_813_163_874,
    "you": 2_996_181_025,
    "your": 2_062_066_547,
    "are": 2_493_409_912,
    "be": 2_398_724_162,
    "as": 2_247_431_740,
    "at": 2_272_272_772,
    "or": 2_259_908_836,
    "have": 1_564_202_750,
    "not": 1_633_356_692,
    "but": 1_363_218_000,
    "can": 1_242_323_499,
    "all": 1_396_658_219,
    "we": 1_357_823_100,
    "when": 950_122_000,
    "use": 920_000_000,
    "using": 650_000_000,
    "make": 680_000_000,
    "how": 780_000_000,
    "what": 890_000_000,
    "why": 450_000_000,
    "where": 510_000_000,
    "please": 420_000_000,
    "thanks": 380_000_000,
    "thank": 360_000_000,
    "fix": 280_000_000,
    "bug": 240_000_000,
    "code": 520_000_000,
    "file": 490_000_000,
    "files": 350_000_000,
    "function": 380_000_000,
    "functions": 220_000_000,
    "method": 310_000_000,
    "class": 340_000_000,
    "module": 210_000_000,
    "package": 260_000_000,
    "library": 290_000_000,
    "server": 410_000_000,
    "client": 390_000_000,
    "database": 430_000_000,
    "query": 290_000_000,
    "table": 360_000_000,
    "column": 210_000_000,
    "index": 280_000_000,
    "model": 390_000_000,
    "models": 260_000_000,
    "schema": 180_000_000,
    "request": 410_000_000,
    "response": 420_000_000,
    "error": 460_000_000,
    "errors": 280_000_000,
    "exception": 190_000_000,
    "return": 370_000_000,
    "returns": 210_000_000,
    "value": 450_000_000,
    "values": 290_000_000,
    "variable": 240_000_000,
    "variables": 180_000_000,
    "parameter": 210_000_000,
    "parameters": 195_000_000,
    "argument": 185_000_000,
    "arguments": 165_000_000,
    "string": 320_000_000,
    "number": 510_000_000,
    "list": 480_000_000,
    "array": 260_000_000,
    "object": 340_000_000,
    "dictionary": 190_000_000,
    "configuration": 260_000_000,
    "environment": 340_000_000,
    "authentication": 220_000_000,
    "authorization": 180_000_000,
    "implementation": 270_000_000,
    "application": 460_000_000,
    "performance": 380_000_000,
    "connection": 310_000_000,
    "endpoint": 210_000_000,
    "endpoints": 160_000_000,
    "component": 270_000_000,
    "components": 230_000_000,
    "interface": 280_000_000,
    "service": 520_000_000,
    "services": 430_000_000,
    "system": 690_000_000,
    "process": 470_000_000,
    "thread": 240_000_000,
    "async": 180_000_000,
    "asynchronous": 140_000_000,
    "synchronous": 120_000_000,
    "receive": 310_000_000,
    "separate": 290_000_000,
    "definitely": 210_000_000,
    "occurred": 230_000_000,
    "until": 410_000_000,
    "because": 590_000_000,
    "before": 610_000_000,
    "after": 680_000_000,
    "between": 540_000_000,
    "without": 490_000_000,
    "should": 720_000_000,
    "would": 810_000_000,
    "could": 690_000_000,
    "write": 390_000_000,
    "create": 440_000_000,
    "update": 460_000_000,
    "delete": 310_000_000,
    "remove": 320_000_000,
    "install": 280_000_000,
    "build": 390_000_000,
    "deploy": 190_000_000,
    "test": 480_000_000,
    "tests": 310_000_000,
    "check": 450_000_000,
    "verify": 210_000_000,
    "validate": 180_000_000,
    "parse": 170_000_000,
    "render": 190_000_000,
    "fetch": 180_000_000,
    "send": 380_000_000,
    "read": 470_000_000,
    "load": 320_000_000,
    "save": 350_000_000,
    "store": 370_000_000,
    "cache": 220_000_000,
    "memory": 310_000_000,
    "window": 360_000_000,
    "button": 280_000_000,
    "input": 340_000_000,
    "output": 330_000_000,
    "user": 560_000_000,
    "users": 410_000_000,
    "account": 380_000_000,
    "password": 290_000_000,
    "token": 240_000_000,
    "session": 260_000_000,
    "message": 420_000_000,
    "messages": 280_000_000,
    "channel": 250_000_000,
    "project": 490_000_000,
    "repository": 195_000_000,
    "branch": 230_000_000,
    "commit": 210_000_000,
    "merge": 185_000_000,
    "change": 510_000_000,
    "changes": 380_000_000,
    "default": 320_000_000,
    "example": 470_000_000,
    "simple": 360_000_000,
    "custom": 290_000_000,
    "local": 440_000_000,
    "global": 350_000_000,
    "wait": 280_000_000,
    "actually": 310_000_000,
    "set": 620_000_000,
    "up": 1_120_000_000,
    "setup": 290_000_000,
    "looks": 270_000_000,
    "like": 1_250_000_000,
    "need": 680_000_000,
    "want": 590_000_000,
    "help": 540_000_000,
    "explain": 240_000_000,
    "refactor": 140_000_000,
    "optimize": 160_000_000,
    "clean": 270_000_000,
    "improve": 260_000_000,
    "convert": 230_000_000,
    "generate": 280_000_000,
    "add": 610_000_000,
    "new": 1_450_000_000,
    "feature": 310_000_000,
    "login": 290_000_000,
    "logout": 140_000_000,
    "page": 890_000_000,
    "route": 240_000_000,
    "handler": 175_000_000,
    "middleware": 145_000_000,
    "script": 290_000_000,
    "command": 310_000_000,
    "terminal": 195_000_000,
    "clipboard": 120_000_000,
    "shortcut": 135_000_000,
    "hotkey": 95_000_000,
    "latency": 150_000_000,
    "timeout": 180_000_000,
    "provider": 260_000_000,
    "providers": 195_000_000,
    "fallback": 130_000_000,
    "necessary": 310_000_000,
    "calendar": 210_000_000,
    "weird": 165_000_000,
    "accommodate": 125_000_000,
    "maintenance": 265_000_000,
    "independent": 295_000_000,
    "existence": 215_000_000,
    "config": 240_000_000,
    "configs": 120_000_000,
    "params": 150_000_000,
    "args": 140_000_000,
    "kwargs": 95_000_000,
    "stdout": 110_000_000,
    "stderr": 110_000_000,
    "stdin": 100_000_000,
    "await": 150_000_000,
    "struct": 130_000_000,
    "enum": 120_000_000,
    "tuple": 110_000_000,
    "bool": 130_000_000,
    "mutex": 95_000_000,
    "hotkeys": 95_000_000,
    "regex": 140_000_000,
    "repo": 180_000_000,
    "repos": 130_000_000,
    "webhook": 110_000_000,
    "webhooks": 95_000_000,
}

# Explicit high-confidence typo overrides for very common 3-4 char transpositions
# where standard frequency dictionaries often have colliding acronyms (e.g., "teh" vs "ten"/"tea")
_EXACT_COMMON_TYPOS: Final[dict[str, str]] = {
    "teh": "the",
    "hte": "the",
    "taht": "that",
    "adn": "and",
    "nad": "and",
    "wiht": "with",
    "wtih": "with",
    "form": "form",  # valid word, never auto-flip
    "fomr": "from",
    "frmo": "from",
    "waht": "what",
    "hwat": "what",
    "whn": "when",
    "wehn": "when",
    "hwo": "how",
    "abotu": "about",
    "baout": "about",
    "shoudl": "should",
    "woudl": "would",
    "coudl": "could",
    "recieve": "receive",
    "seperate": "separate",
    "definately": "definitely",
    "occured": "occurred",
    "untill": "until",
    "enviroment": "environment",
    "responce": "response",
    "calender": "calendar",
    "necesary": "necessary",
    "wierd": "weird",
    "accomodate": "accommodate",
    "arguement": "argument",
    "maintainance": "maintenance",
    "independant": "independent",
    "existance": "existence",
    "implementaton": "implementation",
    "functon": "function",
    "varible": "variable",
    "databse": "database",
    "authantication": "authentication",
    "configuraton": "configuration",
    "connnection": "connection",
    "conection": "connection",
    "appliaction": "application",
    "applicaiton": "application",
    "performace": "performance",
    "perfromance": "performance",
    "paramter": "parameter",
    "parmeter": "parameter",
    "repostory": "repository",
    "repositry": "repository",
}


def _match_case(source: str, target: str) -> str:
    if not source or not target:
        return target
    if source.isupper() and len(source) > 1:
        return target.upper()
    if source[0].isupper():
        return target[0].upper() + target[1:]
    return target


class TypoEngine:
    """
    SymSpell typo corrector and language guard for TextPrompt AI (Task 2.3).
    """

    def __init__(
        self,
        dictionary_path: Path | str | None = None,
        extra_dictionaries: list[str] | None = None,
        vocab: Vocabulary | None = None,
        shorthand_keys: set[str] | None = None,
        enabled: bool = True,
        lazy_load: bool = True,
        pickle_cache_path: Path | str | None = None,
    ) -> None:
        self.enabled = enabled
        self.lazy_load = lazy_load
        self.dictionary_path = Path(dictionary_path) if dictionary_path else None
        self.extra_dictionaries: list[str] = list(extra_dictionaries) if extra_dictionaries else []
        self.vocab = vocab or Vocabulary.from_file()
        self.shorthand_keys = (
            {k.lower() for k in shorthand_keys}
            if shorthand_keys is not None
            else set(DEFAULT_SHORTHAND.keys())
        )
        self.pickle_cache_path = Path(pickle_cache_path) if pickle_cache_path else None

        self._symspell: SymSpell | None = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._loading = False
        self._load_generation: int = 0

        if self.enabled:
            self._start_loader(lazy=self.lazy_load)
        else:
            self._ready.set()

    def _start_loader(self, lazy: bool = True) -> None:
        with self._lock:
            if self._symspell is not None or self._loading:
                return
            self._loading = True
            self._ready.clear()
            gen = self._load_generation
        if lazy:
            t = threading.Thread(
                target=self._initialize_symspell,
                args=(gen,),
                daemon=True,
                name="symspell-loader",
            )
            t.start()
        else:
            self._initialize_symspell(gen)

    def set_enabled(self, enabled: bool, extra_dictionaries: list[str] | None = None) -> None:
        """Enable or disable the typo engine dynamically (e.g. on config.yaml hot-reload)."""
        need_start = False
        with self._lock:
            if extra_dictionaries is not None and extra_dictionaries != self.extra_dictionaries:
                self.extra_dictionaries = list(extra_dictionaries)
                self._load_generation += 1
                self._symspell = None
                self._loading = False
            self.enabled = enabled
            if self.enabled and self._symspell is None and not self._loading:
                # Clear _ready inside the lock so concurrent callers do not observe a stale ready flag
                self._ready.clear()
                need_start = True
            elif not self.enabled:
                self._ready.set()
        if need_start:
            self._start_loader(lazy=True)

    def wait_until_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout=timeout)

    def _resolve_dictionary_path(self, stack: ExitStack) -> Path | None:
        if self.dictionary_path and self.dictionary_path.exists():
            return self.dictionary_path

        # Check project data/ folder
        default_data_path = Path(__file__).resolve().parent.parent / "data" / "frequency_dictionary_en_82_765.txt"
        if default_data_path.exists():
            return default_data_path

        # Fallback: locate frequency_dictionary_en_82_765.txt bundled inside `symspellpy` package
        # Keep the context open in `stack` so zip/frozen extracted temp files stay alive while reading.
        try:
            ref = importlib.resources.files("symspellpy").joinpath("frequency_dictionary_en_82_765.txt")
            bundled_path = stack.enter_context(importlib.resources.as_file(ref))
            if bundled_path.exists():
                return Path(bundled_path)
        except Exception as exc:
            logger.debug("Could not locate bundled symspellpy dictionary: %s", exc)

        return None

    def _resolved_json_cache_path(self) -> Path | None:
        """Return a `.json` cache path (migrating legacy `.pkl` paths safely away from pickle)."""
        if not self.pickle_cache_path:
            return None
        if self.pickle_cache_path.suffix.lower() == ".pkl":
            return self.pickle_cache_path.with_suffix(".json")
        return self.pickle_cache_path

    def _cache_signature(
        self,
        dict_file: Path | None,
        extra_dicts: list[str] | None = None,
    ) -> list[Any]:
        main_mtime = dict_file.stat().st_mtime_ns if (dict_file and dict_file.exists()) else 0
        extra_list = extra_dicts if extra_dicts is not None else self.extra_dictionaries
        extra_sig: list[list[Any]] = []
        for ep in extra_list:
            p = Path(ep)
            extra_sig.append([str(p), p.stat().st_mtime_ns if p.exists() else 0])
        seed_digest = hashlib.sha256(
            json.dumps(sorted(_SEED_ENGLISH_FREQUENCIES.items())).encode("utf-8")
        ).hexdigest()[:16]
        return ["symspell_json_v3", str(dict_file or ""), main_mtime, extra_sig, seed_digest]

    @staticmethod
    def _supports_symspell_fast_cache(sym: SymSpell) -> bool:
        """Return True when `symspellpy` exposes the internal `_words`/`_deletes`/`_max_length` layout."""
        return (
            isinstance(getattr(sym, "_words", None), dict)
            and isinstance(getattr(sym, "_deletes", None), dict)
            and isinstance(getattr(sym, "_max_length", None), int)
        )

    @classmethod
    def _load_symspell_from_json(cls, cache_path: Path, expected_sig: list[Any]) -> SymSpell | None:
        """Safely hydrate a SymSpell index from pure JSON data (zero arbitrary code execution)."""
        with cache_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict) or raw.get("sig") != expected_sig:
            return None
        words = raw.get("words")
        deletes = raw.get("deletes")
        max_len = raw.get("max_length")
        if not isinstance(words, dict):
            return None

        sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
        if isinstance(deletes, dict) and isinstance(max_len, int) and cls._supports_symspell_fast_cache(sym):
            sym._words = {str(k): int(v) for k, v in words.items()}
            del_map: defaultdict[str, list[str]] = defaultdict(list)
            for k, v in deletes.items():
                if isinstance(v, list):
                    del_map[str(k)] = [str(item) for item in v]
            sym._deletes = del_map
            sym._max_length = max_len
            return sym

        # Public-API fallback when cache only stores words or a future symspellpy renames internals
        for word, freq in words.items():
            sym.create_dictionary_entry(str(word), int(freq))
        return sym

    @classmethod
    def _save_symspell_to_json(cls, cache_path: Path, expected_sig: list[Any], sym: SymSpell) -> None:
        """Atomically persist pure SymSpell dictionary data to JSON via a unique temp file."""
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if cls._supports_symspell_fast_cache(sym):
            # Pass underlying dicts directly to json.dump to avoid duplicating >1M delete entries in RAM
            payload: dict[str, Any] = {
                "sig": expected_sig,
                "max_length": int(sym._max_length),
                "words": sym._words,
                "deletes": sym._deletes,
            }
        else:
            payload = {
                "sig": expected_sig,
                "max_length": None,
                "words": dict(sym.words),
                "deletes": None,
            }
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(cache_path.parent),
                prefix=f".{cache_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                json.dump(payload, tmp, separators=(",", ":"))
                tmp.flush()
                tmp_path = Path(tmp.name)
            os.replace(tmp_path, cache_path)
        except Exception:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise

    def _initialize_symspell(self, expected_gen: int | None = None) -> None:
        gen = 0
        try:
            with self._lock:
                gen = self._load_generation if expected_gen is None else expected_gen
                if gen != self._load_generation or self._symspell is not None:
                    return
                extra_dicts = list(self.extra_dictionaries)

            # Perform all file I/O and SymSpell index construction OUTSIDE `self._lock` so
            # cold-start `process_masked_text()` never blocks past its 25 ms timeout.
            with ExitStack() as stack:
                sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
                loaded_from_cache = False
                dict_file = self._resolve_dictionary_path(stack)
                expected_sig = self._cache_signature(dict_file, extra_dicts=extra_dicts)
                json_cache_path = self._resolved_json_cache_path()

                if json_cache_path and json_cache_path.exists():
                    try:
                        loaded = self._load_symspell_from_json(json_cache_path, expected_sig)
                        if loaded is not None:
                            sym = loaded
                            loaded_from_cache = True
                    except Exception as exc:
                        logger.warning("Failed to load SymSpell JSON cache (%s), rebuilding.", exc)

                if not loaded_from_cache:
                    if dict_file and dict_file.exists():
                        sym.load_dictionary(str(dict_file), term_index=0, count_index=1, encoding="utf-8")

                    for extra_path_str in extra_dicts:
                        extra_path = Path(extra_path_str)
                        if extra_path.exists():
                            try:
                                sym.load_dictionary(str(extra_path), term_index=0, count_index=1, encoding="utf-8")
                            except Exception as exc:
                                logger.warning("Could not load extra dictionary %s: %s", extra_path, exc)

                    # Always seed core English words so the engine is 100% functional even without external files
                    for word, freq in _SEED_ENGLISH_FREQUENCIES.items():
                        sym.create_dictionary_entry(word, freq)

                    with self._lock:
                        still_current = gen == self._load_generation
                    if json_cache_path and still_current:
                        try:
                            self._save_symspell_to_json(json_cache_path, expected_sig, sym)
                        except Exception as exc:
                            logger.debug("Could not write SymSpell JSON cache: %s", exc)

            # Protected vocabulary & shorthand words are exempted in `_is_known_word()` rather
            # than inserted at 10B frequency, so they never poison normal English typo rankings.
            with self._lock:
                if gen == self._load_generation:
                    self._symspell = sym
        finally:
            with self._lock:
                if gen == self._load_generation:
                    self._loading = False
                    self._ready.set()

    def refresh_vocabulary(self, vocab: Vocabulary, shorthand_keys: set[str] | None = None) -> None:
        """Called on hot-reload of `vocabulary.txt` or `shorthand.txt` (Task 4.5)."""
        need_start = False
        with self._lock:
            self.vocab = vocab
            if shorthand_keys is not None:
                self.shorthand_keys = {k.lower() for k in shorthand_keys}
            if self._symspell is None and self.enabled:
                need_start = True
        if need_start:
            self._start_loader(lazy=True)

    def _is_known_word(
        self,
        low_word: str,
        sym: SymSpell | None = None,
        *,
        vocab_known: set[str] | frozenset[str] | None = None,
        shorthand_keys: set[str] | frozenset[str] | None = None,
    ) -> bool:
        vk = self.vocab.known_words if vocab_known is None else vocab_known
        sk = self.shorthand_keys if shorthand_keys is None else shorthand_keys
        if low_word in vk or low_word in sk:
            return True
        if low_word in _SEED_ENGLISH_FREQUENCIES or low_word in _COMMON_CONTRACTIONS:
            return True
        active_sym = sym if sym is not None else self._symspell
        if active_sym and low_word in active_sym.words:
            return True
        # Possessives like `user's`, `server's`, `FastAPI's` when stem is known
        if low_word.endswith("'s") and len(low_word) >= 4:
            stem = low_word[:-2]
            if (
                stem in vk
                or stem in sk
                or stem in _SEED_ENGLISH_FREQUENCIES
                or (active_sym and stem in active_sym.words)
            ):
                return True
        return False

    _COMMON_ENGLISH_FREQ: Final[int] = 25_000_000
    _STRONG_TYPO_TARGET_FREQ: Final[int] = 200_000_000

    def _process_cold_start(
        self,
        masked_text: str,
        matches: list[re.Match[str]],
        non_ascii_count: int,
        *,
        vocab_known: frozenset[str] | set[str],
        shorthand_keys: frozenset[str] | set[str],
    ) -> tuple[str, FastPathSignals]:
        """Cold-start fallback while background SymSpell loader is warming up."""
        pieces: list[str] = []
        unresolved = non_ascii_count
        last_i = 0
        for m in matches:
            s, e = m.span(1)
            tok = m.group(1)
            pieces.append(masked_text[last_i:s])
            last_i = e
            low = tok.lower().replace("’", "'")
            if len(tok) > 2 and not any(c.isupper() for c in tok[1:]):
                if low in _EXACT_COMMON_TYPOS:
                    rep = _match_case(tok, _EXACT_COMMON_TYPOS[low])
                    if "’" in tok:
                        rep = rep.replace("'", "’")
                    pieces.append(rep)
                    continue
                if not self._is_known_word(
                    low, sym=None, vocab_known=vocab_known, shorthand_keys=shorthand_keys
                ):
                    unresolved += 1
            pieces.append(tok)
        pieces.append(masked_text[last_i:])
        return "".join(pieces), FastPathSignals(
            word_count=len(matches) + non_ascii_count,
            unresolved_typos=unresolved,
        )

    def _is_weak_known_word(
        self,
        low: str,
        sym: SymSpell,
        *,
        vocab_known: frozenset[str] | set[str],
        shorthand_keys: frozenset[str] | set[str],
    ) -> bool:
        """Return True for rare corpus loanwords (freq < 25M) not in protected English/vocab lists."""
        return (
            low not in vocab_known
            and low not in shorthand_keys
            and low not in _SEED_ENGLISH_FREQUENCIES
            and low not in _COMMON_CONTRACTIONS
            and not low.endswith("'s")
            and sym.words.get(low, 0) < self._COMMON_ENGLISH_FREQ
        )

    def _lookup_apostrophe_token(
        self,
        tok: str,
        low: str,
        sym: SymSpell,
    ) -> tuple[str | None, bool, bool, bool]:
        """Resolve an unknown apostrophe token; returns `(replacement, is_unresolved, is_foreign, is_weak)`."""
        if not (low.endswith("'s") and len(low) >= 4):
            return None, True, True, True
        stem = low[:-2]
        if stem in _EXACT_COMMON_TYPOS:
            fixed_stem = _match_case(tok[:-2], _EXACT_COMMON_TYPOS[stem])
            return fixed_stem + tok[-2:], False, False, False
        stem_max = 1 if len(stem) <= 5 else 2
        stem_sugg = sym.lookup(stem, Verbosity.TOP, max_edit_distance=stem_max)
        if stem_sugg and stem_sugg[0].distance <= stem_max and stem_sugg[0].count >= HIGH_FREQ_THRESHOLD:
            fixed_stem = _match_case(tok[:-2], stem_sugg[0].term)
            is_strong = stem_sugg[0].distance == 1 and stem_sugg[0].count >= self._STRONG_TYPO_TARGET_FREQ
            return fixed_stem + tok[-2:], False, False, not is_strong
        return None, True, True, True

    def _lookup_plain_token(
        self,
        tok: str,
        low: str,
        sym: SymSpell,
    ) -> tuple[str | None, bool, bool, bool]:
        """Resolve an unknown plain alphabetic token; returns `(replacement, is_unresolved, is_foreign, is_weak)`."""
        max_dist = 1 if len(low) <= 5 else 2
        suggestions = sym.lookup(low, Verbosity.TOP, max_edit_distance=max_dist)
        if suggestions and suggestions[0].distance <= max_dist and suggestions[0].count >= HIGH_FREQ_THRESHOLD:
            is_strong = suggestions[0].distance == 1 and suggestions[0].count >= self._STRONG_TYPO_TARGET_FREQ
            return _match_case(tok, suggestions[0].term), False, False, not is_strong
        return None, True, True, True

    @staticmethod
    def _is_non_english(
        candidate_count: int,
        truly_foreign_count: int,
        raw_unknown_count: int,
        weak_english_count: int,
    ) -> bool:
        """Language guard: detect non-English inputs without tripping on typo-dense English."""
        if candidate_count < 3:
            return False
        foreign_ratio = truly_foreign_count / candidate_count
        weak_english_ratio = weak_english_count / candidate_count
        return foreign_ratio > 0.40 or (
            candidate_count >= 4 and raw_unknown_count >= 2 and weak_english_ratio >= 0.70
        )

    @staticmethod
    def _reassemble_text(
        masked_text: str,
        matches: list[re.Match[str]],
        decisions: dict[int, tuple[str | None, bool]],
    ) -> tuple[str, int]:
        """Apply single-pass token decisions and return `(corrected_text, unresolved_typos)`."""
        unresolved_typos = 0
        pieces: list[str] = []
        last_idx = 0

        for idx, m in enumerate(matches):
            start, end = m.span(1)
            tok = m.group(1)
            pieces.append(masked_text[last_idx:start])
            last_idx = end

            decision = decisions.get(idx)
            if decision is None:
                pieces.append(tok)
                continue
            replacement, is_unresolved = decision
            if replacement is not None:
                pieces.append(replacement)
            else:
                if is_unresolved:
                    unresolved_typos += 1
                pieces.append(tok)

        pieces.append(masked_text[last_idx:])
        return "".join(pieces), unresolved_typos

    def _evaluate_matches(
        self,
        matches: list[re.Match[str]],
        sym: SymSpell,
        non_ascii_count: int,
        *,
        vocab_known: frozenset[str] | set[str],
        shorthand_keys: frozenset[str] | set[str],
    ) -> tuple[dict[int, tuple[str | None, bool]], int, int, int, int]:
        """Classify each word match and return `(decisions, candidate, foreign, unknown, weak)`."""
        candidate_count = non_ascii_count
        truly_foreign_count = non_ascii_count
        raw_unknown_count = non_ascii_count
        weak_english_count = non_ascii_count
        decisions: dict[int, tuple[str | None, bool]] = {}

        for idx, m in enumerate(matches):
            tok = m.group(1)
            # Skip words with inner capitals (e.g. camelCase / PascalCase) or <= 2 chars
            if len(tok) <= 2 or any(c.isupper() for c in tok[1:]):
                continue
            candidate_count += 1
            low = tok.lower().replace("’", "'")
            if self._is_known_word(
                low, sym=sym, vocab_known=vocab_known, shorthand_keys=shorthand_keys
            ):
                if self._is_weak_known_word(
                    low, sym, vocab_known=vocab_known, shorthand_keys=shorthand_keys
                ):
                    weak_english_count += 1
                continue
            if low in _EXACT_COMMON_TYPOS:
                rep = _match_case(tok, _EXACT_COMMON_TYPOS[low])
                decisions[idx] = (rep.replace("'", "’") if "’" in tok else rep, False)
                continue

            raw_unknown_count += 1
            replacement, is_unresolved, is_foreign, is_weak = (
                self._lookup_apostrophe_token(tok, low, sym)
                if "'" in low
                else self._lookup_plain_token(tok, low, sym)
            )
            decisions[idx] = (replacement, is_unresolved)
            truly_foreign_count += int(is_foreign)
            weak_english_count += int(is_weak)

        return (
            decisions,
            candidate_count,
            truly_foreign_count,
            raw_unknown_count,
            weak_english_count,
        )

    def process_masked_text(
        self,
        masked_text: str,
        spans: list[str] | None = None,
    ) -> tuple[str, FastPathSignals]:
        """
        Run the language guard and SymSpell typo correction on `masked_text`.
        Compatible with `RulePipeline.run(..., typo_hook=typo_engine.process_masked_text)`.
        """
        if not self.enabled or not masked_text:
            return masked_text, FastPathSignals(word_count=0)

        if self._symspell is None and not self._loading:
            self._start_loader(lazy=self.lazy_load)

        # Avoid stalling the fast path for seconds on cold start if lazy_load is still warming up
        wait_timeout = 0.025 if self.lazy_load else 3.0
        self.wait_until_ready(timeout=wait_timeout)

        matches = list(_WORD_RE.finditer(masked_text))
        non_ascii_words = [w for w in _NON_ASCII_WORD_RE.findall(masked_text) if len(w) > 2]
        if not matches:
            return masked_text, FastPathSignals(
                word_count=len(non_ascii_words),
                non_english=len(non_ascii_words) >= 3,
                unresolved_typos=0,
            )

        with self._lock:
            sym = self._symspell
            vocab_known = self.vocab.known_words
            shorthand_keys = self.shorthand_keys

        if sym is None:
            return self._process_cold_start(
                masked_text,
                matches,
                len(non_ascii_words),
                vocab_known=vocab_known,
                shorthand_keys=shorthand_keys,
            )

        (
            decisions,
            candidate_count,
            truly_foreign_count,
            raw_unknown_count,
            weak_english_count,
        ) = self._evaluate_matches(
            matches,
            sym,
            len(non_ascii_words),
            vocab_known=vocab_known,
            shorthand_keys=shorthand_keys,
        )

        if self._is_non_english(
            candidate_count, truly_foreign_count, raw_unknown_count, weak_english_count
        ):
            return masked_text, FastPathSignals(
                word_count=len(matches) + len(non_ascii_words),
                non_english=True,
                unresolved_typos=0,
            )

        corrected_text, unresolved_typos = self._reassemble_text(masked_text, matches, decisions)
        return corrected_text, FastPathSignals(
            word_count=len(matches),
            non_english=False,
            unresolved_typos=unresolved_typos,
        )