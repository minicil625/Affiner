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


def test_textprompt_config_partial_provider_override_and_fail_closed(tmp_path: Path) -> None:
    import textprompt.main as tp_main
    from textprompt.config import load_app_settings

    # Partial provider override merges cleanly on top of built-in provider defaults
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "providers:\n  groq:\n    enabled: false\nprivacy:\n  allow_cloud_text: false\n",
        encoding="utf-8",
    )
    loaded = load_app_settings(cfg, providers_override_path=tmp_path / "missing_providers.yaml")
    assert loaded.providers["groq"].enabled is False
    assert loaded.providers["groq"].models.fast != ""
    assert loaded.privacy.allow_cloud_text is False

    # Cold-start invalid YAML fails CLOSED (allow_cloud_text=False)
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("privacy: [unclosed\n", encoding="utf-8")
    cold_bad = load_app_settings(bad_cfg, providers_override_path=tmp_path / "missing_providers.yaml")
    assert cold_bad.privacy.allow_cloud_text is False

    # Hot-reload invalid YAML retains previous valid settings (privacy + excluded_apps preserved)
    orch = tp_main.TextPromptOrchestrator(project_dir=tmp_path)
    try:
        orch.settings.privacy.allow_cloud_text = False
        orch.settings.privacy.excluded_apps = ["MyVault.exe"]
        cfg.write_text("privacy: [broken yaml\n", encoding="utf-8")
        orch.reload_all()
        assert orch.settings.privacy.allow_cloud_text is False
        assert orch.settings.privacy.excluded_apps == ["MyVault.exe"]
    finally:
        orch.stop()


def test_typo_engine_preserves_accented_unicode_and_curly_apostrophes(
    shared_typo_engine: TypoEngine,
) -> None:
    # Accented words and curly apostrophes must never be sliced mid-word
    out1, sig1 = shared_typo_engine.process_masked_text(
        "We met at the café and couldn’t review the résumé"
    )
    assert sig1.non_english is False
    assert out1 == "We met at the café and couldn’t review the résumé"

    # Curly-apostrophe possessive typo fixes stem while preserving ’
    out2, sig2 = shared_typo_engine.process_masked_text("databse’s config didn’t load")
    assert sig2.non_english is False
    assert out2 == "database’s config didn’t load"

    # Pure accented foreign prompt triggers non_english=True without mutating words
    out3, sig3 = shared_typo_engine.process_masked_text("café résumé système problème")
    assert sig3.non_english is True
    assert out3 == "café résumé système problème"


def test_textprompt_clipboard_restored_on_process_error_and_seq_captured_before_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import textprompt.injector as injector_mod
    import textprompt.main as tp_main
    from promptcore.desktop.win32_process import ClipboardBackup
    from textprompt.config import AppSettings
    from textprompt.text_capture import CaptureResult

    # 1. Unhandled exception in engine.process() must still restore cap.backup
    orch = tp_main.TextPromptOrchestrator(project_dir=tmp_path)
    restored_on_err: list[ClipboardBackup] = []
    backup = ClipboardBackup(formats={13: "user-important-clipboard"}, backup_ok=True)
    try:
        monkeypatch.setattr(
            tp_main,
            "capture_selection",
            lambda _s: CaptureResult(
                text="selected",
                backup=backup,
                hwnd=100,
                process_name="notepad.exe",
                capture_ms=2.0,
            ),
        )
        monkeypatch.setattr(tp_main, "restore_clipboard", lambda b: restored_on_err.append(b) or True)
        monkeypatch.setattr(
            orch.engine,
            "process",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError, match="boom"):
            orch.handle_trigger_once("clean_only")
        assert restored_on_err == [backup]
    finally:
        orch.stop()

    # 2. seq_after_paste must be captured right after write_clipboard_unicode_text,
    #    NOT after send_shortcut (so a concurrent copy during modifier release is never blessed)
    seq = {"val": 100}
    monkeypatch.setattr(injector_mod, "write_clipboard_unicode_text", lambda _t: True)
    monkeypatch.setattr(injector_mod, "get_foreground_window_info", lambda: (555, "notepad.exe", False))
    monkeypatch.setattr(
        injector_mod,
        "release_modifiers",
        lambda **_: seq.__setitem__("val", 101),  # concurrent user copy during release_modifiers
    )
    monkeypatch.setattr(injector_mod, "send_shortcut", lambda _s: None)
    monkeypatch.setattr(injector_mod, "get_clipboard_sequence_number", lambda: seq["val"])
    monkeypatch.setattr(injector_mod, "schedule_clipboard_restore", lambda *_a, **_kw: None)

    b2 = ClipboardBackup(formats={13: "prior"}, backup_ok=True)
    ok, _ = injector_mod.replace_selection(
        text="refined",
        backup=b2,
        target_hwnd=555,
        process_name="notepad.exe",
        settings=AppSettings(),
    )
    assert ok is True
    assert b2.seq_after_paste == 100  # captured before concurrent copy bumped seq to 101

    # 3. Window change with local_only=True restores backup instead of leaving sensitive text on clipboard
    restored_local: list[ClipboardBackup] = []
    monkeypatch.setattr(injector_mod, "get_foreground_window_info", lambda: (999, "other.exe", False))
    monkeypatch.setattr(injector_mod, "restore_clipboard", lambda b: restored_local.append(b) or True)
    b3 = ClipboardBackup(formats={13: "prior"}, backup_ok=True)
    ok_local, _ = injector_mod.replace_selection(
        text="secret-passphrase",
        backup=b3,
        target_hwnd=555,
        process_name="KeePassXC.exe",
        settings=AppSettings(),
        local_only=True,
    )
    assert ok_local is False
    assert restored_local == [b3]


def test_textprompt_hotkey_manager_no_double_start_and_stop_flushes_pending_clipboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import textprompt.hotkeys as hk_mod
    import textprompt.main as tp_main
    from promptcore.desktop import win32_process as wp
    from promptcore.desktop.win32_process import ClipboardBackup
    from textprompt.config import HotkeysConfig

    # 1. Double-start on non-Windows must not spawn a second pynput listener
    created_listeners: list[object] = []

    class _FakeGlobalHotKeys:
        def __init__(self, _mapping: Any) -> None:
            self.daemon = False
            self.started = False
            self.stopped = False
            created_listeners.append(self)

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.stopped = True

    import sys
    from types import ModuleType, SimpleNamespace

    fake_pynput = ModuleType("pynput")
    fake_pynput.keyboard = SimpleNamespace(GlobalHotKeys=_FakeGlobalHotKeys)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pynput", fake_pynput)
    monkeypatch.setattr(hk_mod, "IS_WINDOWS", False)

    mgr = hk_mod.HotkeyManager(HotkeysConfig(), on_trigger=lambda _e: None)
    mgr.start()
    time.sleep(0.05)
    mgr.start()  # second start must be a no-op
    time.sleep(0.05)
    assert len(created_listeners) == 1
    mgr.stop()
    assert getattr(created_listeners[0], "stopped", False) is True

    # 2. TextPromptOrchestrator.stop() flushes pending delayed clipboard restore timer
    flushed: list[ClipboardBackup] = []
    monkeypatch.setattr(tp_main, "restore_clipboard", lambda b: flushed.append(b) or True)
    pending = ClipboardBackup(formats={13: "pending-user-clip"}, backup_ok=True)
    wp.schedule_clipboard_restore(pending, delay_s=5.0, restore_fn=lambda _b: True)

    orch = tp_main.TextPromptOrchestrator(project_dir=tmp_path)
    orch.stop()
    assert flushed == [pending]
    assert orch._stop_event.is_set() is True
    assert orch._shutdown_done.is_set() is True


def test_textprompt_tray_icons_and_setup_wizard_ui_runner_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import textprompt.tray_app as tray_mod
    from promptcore.desktop.tray import BaseTrayApp

    states: list[tray_mod.TrayState] = ["idle", "refining", "done", "error", "offline"]
    images = {s: tray_mod.create_tray_icon_image(s, size=64) for s in states}
    assert all(img.size == (64, 64) for img in images.values())
    assert len({img.tobytes() for img in images.values()}) == len(states)

    launched = threading.Event()
    monkeypatch.setattr(
        tray_mod,
        "run_first_run_wizard_if_needed",
        lambda **_kwargs: launched.set() or True,
    )

    tray = tray_mod.TrayApp(
        get_active_mode=lambda: "clean_only",
        set_active_mode=lambda _m: None,
        get_last_telemetry=dict,
        get_daily_usage=dict,
        get_privacy_flags=lambda: (True, False),
        toggle_allow_cloud=lambda: None,
        toggle_exclude_training=lambda: None,
        is_paused=lambda: False,
        toggle_pause=lambda: None,
        on_undo=lambda: None,
        on_reload=lambda: None,
        on_quit=lambda: None,
        config_path=tmp_path / "config.yaml",
        vocab_path=tmp_path / "vocabulary.txt",
        log_path=tmp_path / "textprompt.log",
        ui_runner=lambda _cb: False,  # Unavailable Tk runner must fall back to daemon thread
    )
    assert isinstance(tray, BaseTrayApp)
    tray._open_setup_wizard()
    assert launched.wait(timeout=1.5)
    tray.stop()


def test_textprompt_wizard_skips_when_configured_and_respects_ui_runner_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import textprompt.wizard as wiz_mod

    called: list[bool] = []
    monkeypatch.setattr(wiz_mod, "list_configured_providers", lambda: ["groq"])
    assert wiz_mod.run_first_run_wizard_if_needed(force=False, ui_runner=lambda _cb: called.append(True) or True) is True
    assert called == []

    # When forced and ui_runner refuses launch, returns False cleanly without blocking
    assert wiz_mod.run_first_run_wizard_if_needed(force=True, ui_runner=lambda _cb: False, wait=True) is False


def test_textprompt_config_merge_precedence_user_overrides_providers_yaml(tmp_path: Path) -> None:
    from textprompt.config import load_app_settings

    prov_file = tmp_path / "providers.yaml"
    prov_file.write_text(
        "modes:\n  default: clean_plus_improved\n  sentence_punctuation: never\n",
        encoding="utf-8",
    )
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "modes:\n  default: structured_json\n",
        encoding="utf-8",
    )
    settings = load_app_settings(config_path=cfg_file, providers_override_path=prov_file)
    assert settings.modes.default == "structured_json"
    assert settings.modes.sentence_punctuation == "never"


def test_phase4_textprompt_undo_newlines_case_insensitive_and_typo_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import textprompt.injector as inj_mod
    import textprompt.main as main_mod
    from promptcore.desktop.win32_process import ClipboardBackup
    from textprompt.config import AppSettings
    from textprompt.injector import UndoManager, perform_undo
    from textprompt.text_capture import CaptureResult
    from textprompt.typo import TypoEngine

    # 1. perform_undo treats "Ctrl+V" case-insensitively as standard GUI paste shortcut (sends ctrl+z)
    sent_shortcuts: list[str] = []
    monkeypatch.setattr(inj_mod, "get_foreground_window_info", lambda: (123, "notepad.exe", False))
    monkeypatch.setattr(inj_mod, "release_modifiers", lambda **_kw: None)
    monkeypatch.setattr(inj_mod, "send_shortcut", sent_shortcuts.append)
    undo_mgr = UndoManager()
    undo_mgr.record("original text", "replaced text", 123, "notepad.exe")
    settings_upper = AppSettings()
    settings_upper.paste.rules["notepad.exe"] = "Ctrl+V"
    assert perform_undo(undo_mgr, settings_upper) is True
    assert sent_shortcuts == ["ctrl+z"]

    # 2. TypoEngine set_enabled(False -> True) clears _ready Event cleanly before reload
    te = TypoEngine(enabled=False)
    assert te._ready.is_set() is True
    monkeypatch.setattr(te, "_start_loader", lambda *, lazy=True: None)
    te.set_enabled(True)
    assert te._ready.is_set() is False

    # 3. TextPromptOrchestrator forwards lazy_typo_load=False for --once mode
    #    AND preserves trailing newline in UndoRecord for multi-newline selections
    loader_lazy_args: list[bool] = []
    monkeypatch.setattr(
        TypoEngine,
        "_start_loader",
        lambda self, *, lazy=True: (loader_lazy_args.append(lazy), self._ready.set()),
    )
    def _offline_settings(*_a: Any, **_kw: Any) -> AppSettings:
        s = AppSettings()
        s.privacy.allow_cloud_text = False
        return s

    monkeypatch.setattr(main_mod, "setup_logging", lambda: tmp_path / "tp.log")
    monkeypatch.setattr(main_mod, "load_app_settings", _offline_settings)
    monkeypatch.setattr(
        main_mod,
        "capture_selection",
        lambda _s: CaptureResult(
            text="check logs pls\nsecond line",
            backup=ClipboardBackup(),
            hwnd=123,
            process_name="notepad.exe",
            local_only=False,
            had_trailing_newline=True,
        ),
    )
    monkeypatch.setattr(main_mod, "replace_selection", lambda **_kw: (True, 1.0))

    orch = main_mod.TextPromptOrchestrator(project_dir=tmp_path, lazy_typo_load=False)
    try:
        assert loader_lazy_args == [False]
        assert orch._get_last_telemetry_snapshot() == {}
        res = orch.handle_trigger_once("clean_only")
        assert res is not None
        last_undo = orch.undo_mgr.peek_last()
        assert last_undo is not None
        assert last_undo.original_text == "check logs pls\nsecond line\n"
    finally:
        orch.stop()


def test_secondary_textprompt_dynamic_tray_labels_and_symspell_public_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from symspellpy import SymSpell

    import textprompt.tray_app as tray_mod
    from textprompt.typo import TypoEngine

    # 1. TrayApp captions update dynamically when hotkeys change in config
    current_hotkeys = {"mode_1": "ctrl+alt+1", "undo_last": "ctrl+alt+z"}
    tray = tray_mod.TrayApp(
        get_active_mode=lambda: "clean_only",
        set_active_mode=lambda _m: None,
        get_last_telemetry=dict,
        get_daily_usage=dict,
        get_privacy_flags=lambda: (True, False),
        toggle_allow_cloud=lambda: None,
        toggle_exclude_training=lambda: None,
        is_paused=lambda: False,
        toggle_pause=lambda: None,
        on_undo=lambda: None,
        on_reload=lambda: None,
        on_quit=lambda: None,
        config_path=tmp_path / "config.yaml",
        vocab_path=tmp_path / "vocabulary.txt",
        log_path=tmp_path / "textprompt.log",
        get_hotkeys=lambda: dict(current_hotkeys),
    )
    assert tray._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+1") == "Mode 1: Clean Only (Ctrl+Alt+1)"
    current_hotkeys["mode_1"] = "ctrl+shift+f9"
    current_hotkeys["undo_last"] = "alt+shift+u"
    assert tray._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+1") == "Mode 1: Clean Only (Ctrl+Shift+F9)"
    assert tray._menu_caption("Undo Last Replace", "undo_last", "ctrl+alt+z") == "Undo Last Replace (Alt+Shift+U)"
    tray.stop()

    # 2. SymSpell JSON cache falls back cleanly to public words/create_dictionary_entry API
    sym = SymSpell(max_dictionary_edit_distance=2, prefix_length=7)
    sym.create_dictionary_entry("authentication", 500_000)
    sym.create_dictionary_entry("middleware", 400_000)
    cache_file = tmp_path / "symspell_public.json"
    sig = ["test_sig", 1]

    monkeypatch.setattr(TypoEngine, "_supports_symspell_fast_cache", staticmethod(lambda _s: False))
    TypoEngine._save_symspell_to_json(cache_file, sig, sym)
    loaded = TypoEngine._load_symspell_from_json(cache_file, sig)
    assert loaded is not None
    assert "authentication" in loaded.words
    assert "middleware" in loaded.words






