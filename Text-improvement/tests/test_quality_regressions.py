"""
Comprehensive regression tests covering P0/P1/P2 fixes across Text-improvement (TextPrompt AI):
  - Critical #2: TypoEngine preserves alphanumerics (utf8/v2/http2), contractions, possessives, and quotes
  - High #7: TypoEngine does not poison English typos with 10B-boosted tech vocab (e.g. 'grop' != 'groq')
  - High #8: TypoEngine cold-start initialization does not stall process_masked_text() on self._lock
  - Med #26: Short-word Spanish triggers language guard (non_english=True) without mangling
  - High #13: HotkeyManager.set_paused(True) actually unregisters/stops the listener and resumes cleanly
  - Med #23-#25: Trailing newline preservation, elevated-window pending restore safety, undo retention on
    clipboard failure, and excluded-app text omission from UndoManager
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from promptcore.desktop.win32_process import (
    ClipboardBackup,
    cancel_pending_clipboard_restore,
    schedule_clipboard_restore,
)
from promptcore.vocab import Vocabulary

from textprompt.config import AppSettings, HotkeysConfig
from textprompt.hotkeys import HotkeyManager
from textprompt.injector import UndoManager, perform_undo
from textprompt.text_capture import capture_selection
from textprompt.typo import TypoEngine


def test_typo_engine_preserves_alphanumerics_contractions_possessives_and_quotes(
    shared_typo_engine: TypoEngine,
) -> None:
    text, _ = shared_typo_engine.process_masked_text(
        "Use utf8 with http2 on v2 and sha256; don't break user's 'config' or \"conection\"."
    )
    assert "utf8" in text
    assert "http2" in text
    assert "v2" in text
    assert "sha256" in text
    assert "don't" in text
    assert "user's" in text
    assert "'config'" in text
    assert '"connection"' in text


def test_typo_engine_does_not_poison_english_with_vocab_boost(
    shared_typo_engine: TypoEngine,
) -> None:
    # 'grop' / 'wnt' / 'thn' must NEVER be hijacked into 'groq' or other tech vocab terms
    text, _ = shared_typo_engine.process_masked_text("thn wnt grop")
    assert "groq" not in text.lower()


def test_typo_engine_cold_start_does_not_block_on_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def _slow_resolve(self: TypoEngine, stack: Any) -> Path | None:
        started.set()
        release.wait(timeout=2.0)
        return None

    monkeypatch.setattr(TypoEngine, "_resolve_dictionary_path", _slow_resolve)
    eng = TypoEngine(
        vocab=Vocabulary.from_file(None),
        lazy_load=True,
        pickle_cache_path=tmp_path / "symspell.json",
    )
    try:
        assert started.wait(timeout=1.0)
        t0 = time.perf_counter()
        out, _ = eng.process_masked_text("pls fix teh bug")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Cold-start fallback applies exact common transpositions without deadlocking on self._lock
        assert out == "pls fix the bug"
        assert elapsed_ms < 250.0
    finally:
        release.set()


def test_typo_engine_spanish_short_words_trigger_language_guard(
    shared_typo_engine: TypoEngine,
) -> None:
    spanish = "hola necesito ayuda con este codigo por favor"
    out, signals = shared_typo_engine.process_masked_text(spanish)
    assert out == spanish
    assert signals.non_english is True


def test_hotkey_manager_pause_actually_stops_and_resumes_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts = 0
    stops = 0

    mgr = HotkeyManager(hotkeys_cfg=HotkeysConfig(), on_trigger=lambda _: None)

    def _fake_start() -> None:
        nonlocal starts
        starts += 1

    def _fake_stop() -> None:
        nonlocal stops
        stops += 1

    monkeypatch.setattr(mgr, "_start_listener", _fake_start)
    monkeypatch.setattr(mgr, "_stop_listener_only", _fake_stop)

    mgr.start()
    assert starts == 1

    mgr.set_paused(True)
    assert mgr.paused is True
    assert stops == 1

    # Reload while paused must NOT restart the listener
    mgr.reload(HotkeysConfig(run_active="ctrl+alt+p"))
    assert starts == 1

    mgr.set_paused(False)
    assert mgr.paused is False
    assert starts == 2


def test_capture_preserves_trailing_newline_and_elevated_leaves_pending_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import textprompt.text_capture as cap_mod

    # 1. Elevated window must NOT cancel a pending clipboard restore timer from a prior trigger
    restored = threading.Event()
    backup = ClipboardBackup(formats={13: "prior"}, backup_ok=True, seq_after_paste=10)
    schedule_clipboard_restore(backup, 0.05, restore_fn=lambda _: (restored.set() or True))
    try:
        monkeypatch.setattr(cap_mod, "get_foreground_window_info", lambda: (555, "Taskmgr.exe", True))
        monkeypatch.setattr(cap_mod, "backup_clipboard", lambda mode="all": ClipboardBackup(formats={13: "cur"}))
        res_elev = capture_selection(AppSettings())
        assert res_elev.is_elevated is True
        assert restored.wait(timeout=0.5)
    finally:
        cancel_pending_clipboard_restore()

    # 2. Full-line selection with trailing CRLF sets had_trailing_newline=True
    seq_calls = iter([1, 1, 2])
    monkeypatch.setattr(cap_mod, "get_foreground_window_info", lambda: (100, "notepad.exe", False))
    monkeypatch.setattr(cap_mod, "backup_clipboard", lambda mode="all": ClipboardBackup(formats={13: "orig"}))
    monkeypatch.setattr(cap_mod, "get_clipboard_sequence_number", lambda: next(seq_calls, 2))
    monkeypatch.setattr(cap_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(cap_mod, "send_shortcut", lambda _: None)
    monkeypatch.setattr(cap_mod, "read_clipboard_unicode_text", lambda: "pls fix teh bug\r\n")

    res = capture_selection(AppSettings())
    assert res.empty is False
    assert res.text == "pls fix teh bug"
    assert res.had_trailing_newline is True


def test_undo_preserves_record_on_clipboard_failure_and_omits_excluded_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import textprompt.injector as inj_mod
    import textprompt.main as tp_main

    mgr = UndoManager()
    mgr.record("original secret", "refined", hwnd=101, process_name="WindowsTerminal.exe")

    monkeypatch.setattr(inj_mod, "get_foreground_window_info", lambda: (101, "WindowsTerminal.exe", False))
    monkeypatch.setattr(inj_mod, "write_clipboard_unicode_text", lambda _: False)

    notices: list[str] = []
    ok = perform_undo(mgr, AppSettings(), on_notice=notices.append)
    assert ok is False
    assert mgr.has_undo() is True
    assert any("preserved" in n.lower() for n in notices)

    # Excluded app (local_only=True) must NOT record text in UndoManager
    orch = tp_main.TextPromptOrchestrator(project_dir=tmp_path)
    try:
        from textprompt.text_capture import CaptureResult

        monkeypatch.setattr(
            tp_main,
            "capture_selection",
            lambda _s: CaptureResult(
                text="pls fix teh password note",
                backup=ClipboardBackup(formats={13: "orig"}),
                hwnd=202,
                process_name="KeePassXC.exe",
                local_only=True,
                empty=False,
            ),
        )
        monkeypatch.setattr(tp_main, "replace_selection", lambda **_k: (True, 5.0))
        res = orch.handle_trigger_once("clean_only")
        assert res is not None
        assert orch.undo_mgr.has_undo() is False
    finally:
        orch.stop()


def test_typo_engine_corrects_typo_dense_english_without_non_english_false_positive(
    shared_typo_engine: TypoEngine,
) -> None:
    out1, sig1 = shared_typo_engine.process_masked_text("wnt to chek teh servr")
    assert sig1.non_english is False
    assert out1 == "want to check the server"

    out2, sig2 = shared_typo_engine.process_masked_text("plz chek teh confg fil")
    assert sig2.non_english is False
    assert out2 == "plz check the config file"

    out3, sig3 = shared_typo_engine.process_masked_text("thn wnt grop fix")
    assert sig3.non_english is False
    assert out3 == "the want group fix"

    out_es, sig_es = shared_typo_engine.process_masked_text("como esta para todo bien")
    assert sig_es.non_english is True
    assert out_es == "como esta para todo bien"


def test_typo_engine_generation_guards_extra_dictionary_reload(tmp_path: Path) -> None:
    extra = tmp_path / "custom_dict.txt"
    extra.write_text("mycustomdomainword 500000000\n", encoding="utf-8")
    eng = TypoEngine(
        vocab=Vocabulary.from_file(None),
        shorthand_keys=set(),
        enabled=True,
        lazy_load=False,
        pickle_cache_path=tmp_path / "symspell.json",
    )
    gen_before = eng._load_generation
    eng.set_enabled(True, extra_dictionaries=[str(extra)])
    assert eng._load_generation == gen_before + 1
    assert eng.wait_until_ready(timeout=15.0)
    assert eng._is_known_word("mycustomdomainword") is True

