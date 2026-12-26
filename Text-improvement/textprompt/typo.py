"""
SymSpell typo correction wrapper + non-English language guard (Task 2.3).
- Loads SymSpell(max_dictionary_edit_distance=2, prefix_length=7) lazily in a background thread
  and caches the built index as a pickle.
- Boosts vocabulary terms and shorthand keys with very high frequency so they are never "corrected".
- Skips tokens that are known, have digits or inner capitals, are <= 2 chars, or are `⟦n⟧` placeholders.
- Language guard: if `unknown_ratio > 0.4`, skips SymSpell and sets `FastPathSignals.non_english = True`.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import logging
import re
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

VOCAB_BOOST_FREQ: Final[int] = 10_000_000_000
HIGH_FREQ_THRESHOLD: Final[int] = 5_000

# Word tokenizer that captures words along with their character spans
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"(?<![⟦\d])([A-Za-z']{2,})(?![⟧\d])")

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
        if lazy:
            t = threading.Thread(target=self._initialize_symspell, daemon=True, name="symspell-loader")
            t.start()
        else:
            self._initialize_symspell()

    def set_enabled(self, enabled: bool, extra_dictionaries: list[str] | None = None) -> None:
        """Enable or disable the typo engine dynamically (e.g. on config.yaml hot-reload)."""
        if extra_dictionaries is not None and extra_dictionaries != self.extra_dictionaries:
            self.extra_dictionaries = list(extra_dictionaries)
            with self._lock:
                self._symspell = None
                self._loading = False
        self.enabled = enabled
        if self.enabled and self._symspell is None:
            self._start_loader(lazy=True)
        elif not self.enabled:
            self._ready.set()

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
        except Exception:
            pass

        return None

    def _resolved_json_cache_path(self) -> Path | None:
        """Return a `.json` cache path (migrating legacy `.pkl` paths safely away from pickle)."""
        if not self.pickle_cache_path:
            return None
        if self.pickle_cache_path.suffix.lower() == ".pkl":
            return self.pickle_cache_path.with_suffix(".json")
        return self.pickle_cache_path

    def _cache_signature(self, dict_file: Path | None) -> list[Any]:
        main_mtime = dict_file.stat().st_mtime_ns if (dict_file and dict_file.exists()) else 0
        extra_sig: list[list[Any]] = []
        for ep in self.extra_dictionaries:
            p = Path(ep)
            extra_sig.append([str(p), p.stat().st_mtime_ns if p.exists() else 0])
        seed_digest = hashlib.sha256(
            json.dumps(sorted(_SEED_ENGLISH_FREQUENCIES.items())).encode("utf-8")
        ).hexdigest()[:16]
        return ["symspell_json_v3", str(dict_file or ""), main_mtime, extra_sig, seed_digest]

    @staticmethod
    def _load_symspell_from_json(cache_path: Path, expected_sig: list[Any]) -> SymSpell | None:
        """Safely hydrate a SymSpell index from pure JSON data (zero arbitrary code execution)."""
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("sig") != expected_sig:
            return None
        words = raw.get("words")
        deletes = raw.get("deletes")
        max_len = raw.get("max_length")
        if not isinstance(words, dict) or not isinstance(deletes, dict) or not isinstance(max_len, int):
            return None

        sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
        sym._words = {str(k): int(v) for k, v in words.items()}
        del_map: defaultdict[str, list[str]] = defaultdict(list)
        for k, v in deletes.items():
            if isinstance(v, list):
                del_map[str(k)] = [str(item) for item in v]
        sym._deletes = del_map
        sym._max_length = max_len
        return sym

    @staticmethod
    def _save_symspell_to_json(cache_path: Path, expected_sig: list[Any], sym: SymSpell) -> None:
        """Atomically persist pure SymSpell dictionary data to JSON."""
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "sig": expected_sig,
            "max_length": int(sym._max_length),
            "words": dict(sym._words),
            "deletes": {k: list(v) for k, v in sym._deletes.items()},
        }
        tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp_path.replace(cache_path)

    def _initialize_symspell(self) -> None:
        try:
            with ExitStack() as stack:
                with self._lock:
                    if self._symspell is not None:
                        return

                    sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
                    loaded_from_cache = False
                    dict_file = self._resolve_dictionary_path(stack)
                    expected_sig = self._cache_signature(dict_file)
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

                        for extra_path_str in self.extra_dictionaries:
                            extra_path = Path(extra_path_str)
                            if extra_path.exists():
                                try:
                                    sym.load_dictionary(str(extra_path), term_index=0, count_index=1, encoding="utf-8")
                                except Exception as exc:
                                    logger.warning("Could not load extra dictionary %s: %s", extra_path, exc)

                        # Always seed core English words so the engine is 100% functional even without external files
                        for word, freq in _SEED_ENGLISH_FREQUENCIES.items():
                            sym.create_dictionary_entry(word, freq)

                        if json_cache_path:
                            try:
                                self._save_symspell_to_json(json_cache_path, expected_sig, sym)
                            except Exception as exc:
                                logger.debug("Could not write SymSpell JSON cache: %s", exc)

                    # Boost all vocabulary terms and shorthand keys so they are never treated as typos
                    self._boost_protected_words(sym)
                    self._symspell = sym
        finally:
            with self._lock:
                self._loading = False
            self._ready.set()

    def _boost_protected_words(self, sym: SymSpell) -> None:
        for word in self.vocab.known_words:
            if len(word) >= 2:
                sym.create_dictionary_entry(word.lower(), VOCAB_BOOST_FREQ)
        for key in self.shorthand_keys:
            clean = re.sub(r"[^a-z]", "", key.lower())
            if len(clean) >= 2:
                sym.create_dictionary_entry(clean, VOCAB_BOOST_FREQ)

    def refresh_vocabulary(self, vocab: Vocabulary, shorthand_keys: set[str] | None = None) -> None:
        """Called on hot-reload of `vocabulary.txt` or `shorthand.txt` (Task 4.5)."""
        need_start = False
        with self._lock:
            self.vocab = vocab
            if shorthand_keys is not None:
                self.shorthand_keys = {k.lower() for k in shorthand_keys}
            if self._symspell is not None:
                self._boost_protected_words(self._symspell)
            elif self.enabled:
                need_start = True
        if need_start:
            self._start_loader(lazy=True)

    def _is_known_word(self, low_word: str, sym: SymSpell | None = None) -> bool:
        if low_word in self.vocab.known_words or low_word in self.shorthand_keys:
            return True
        if low_word in _SEED_ENGLISH_FREQUENCIES:
            return True
        active_sym = sym if sym is not None else self._symspell
        if active_sym and low_word in active_sym.words:
            return True
        return False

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
        if not matches:
            return masked_text, FastPathSignals(word_count=0)

        with self._lock:
            sym = self._symspell

        if sym is None:
            # Cold-start fallback while background dictionary loader is still running:
            # apply deterministic common transposition fixes and mark unknown words as unresolved
            # so non-English prompts or rare typos safely escalate to LLM instead of fast-pathing.
            pieces_fast: list[str] = []
            unresolved_cold = 0
            last_i = 0
            for m in matches:
                s, e = m.span(1)
                tok = m.group(1)
                pieces_fast.append(masked_text[last_i:s])
                last_i = e
                low = tok.lower()
                if len(tok) > 2 and not any(c.isupper() for c in tok[1:]):
                    if low in _EXACT_COMMON_TYPOS:
                        pieces_fast.append(_match_case(tok, _EXACT_COMMON_TYPOS[low]))
                        continue
                    if not self._is_known_word(low, sym=None):
                        unresolved_cold += 1
                pieces_fast.append(tok)
            pieces_fast.append(masked_text[last_i:])
            return "".join(pieces_fast), FastPathSignals(
                word_count=len(matches),
                unresolved_typos=unresolved_cold,
            )

        # Evaluate tokens for the non-English language guard (> 40% unknown ratio)
        # Note: words that are within edit distance <= 2 of a known English word (or in _EXACT_COMMON_TYPOS)
        # are counted as English typos, NOT foreign-language words!
        candidate_tokens: list[re.Match[str]] = []
        truly_foreign_count = 0

        for m in matches:
            tok = m.group(1)
            # Skip words with inner capitals (e.g. camelCase / PascalCase) or <= 2 chars
            if len(tok) <= 2 or any(c.isupper() for c in tok[1:]):
                continue
            candidate_tokens.append(m)
            low = tok.lower()
            if self._is_known_word(low, sym=sym) or low in _EXACT_COMMON_TYPOS:
                continue
            suggestions = sym.lookup(low, Verbosity.TOP, max_edit_distance=2)
            if not suggestions or suggestions[0].count < HIGH_FREQ_THRESHOLD:
                truly_foreign_count += 1

        if len(candidate_tokens) >= 3:
            unknown_ratio = truly_foreign_count / len(candidate_tokens)
            if unknown_ratio > 0.40:
                return masked_text, FastPathSignals(
                    word_count=len(matches),
                    non_english=True,
                    unresolved_typos=0,
                )

        # Perform typo correction
        unresolved_typos = 0
        pieces: list[str] = []
        last_idx = 0

        for m in matches:
            start, end = m.span(1)
            tok = m.group(1)
            pieces.append(masked_text[last_idx:start])
            last_idx = end

            # Skip rule: <= 2 chars, inner capitals, or already known
            if len(tok) <= 2 or any(c.isupper() for c in tok[1:]):
                pieces.append(tok)
                continue

            low = tok.lower()
            if self._is_known_word(low, sym=sym):
                pieces.append(tok)
                continue

            # Check deterministic common transposition table first
            if low in _EXACT_COMMON_TYPOS:
                pieces.append(_match_case(tok, _EXACT_COMMON_TYPOS[low]))
                continue

            max_dist = 1 if len(low) <= 5 else 2
            suggestions = sym.lookup(low, Verbosity.TOP, max_edit_distance=max_dist)
            if suggestions and suggestions[0].distance <= max_dist and suggestions[0].count >= HIGH_FREQ_THRESHOLD:
                pieces.append(_match_case(tok, suggestions[0].term))
            else:
                unresolved_typos += 1
                pieces.append(tok)

        pieces.append(masked_text[last_idx:])
        corrected_text = "".join(pieces)

        return corrected_text, FastPathSignals(
            word_count=len(matches),
            non_english=False,
            unresolved_typos=unresolved_typos,
        )