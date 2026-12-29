"""
Unified quality regression tests for Affiner covering both Text and Voice subsystems:
  - TypoEngine: alphanumerics/contractions/quotes, no vocab poisoning, non-blocking cold start,
    non-English language guard, generation-guarded reload, accented unicode, public SymSpell fallback
  - Capture/Inject/Undo: trailing newline preservation, elevated-window pending restore safety,
    undo retention on clipboard failure, excluded-app omission, process-error clipboard restore,
    seq_after_paste timing, tray focus restore
  - Hotkeys: pause/resume/reload lifecycle, synthetic 0xE8 mask key ignored in Ctrl+Win PTT,
    PTT generation race guard, right_ctrl & mouse_x1 PTT listeners
  - Audio/VAD/STT: AudioRecorder session_id isolation & delta slicing, Silero v4 ONNX & O(N)
    IncrementalVADTracker, pre-onset frame preservation, Groq retry-after & HTTP error mapping,
    LocalWhisper resampling & initial_prompt, Gemini audio null usage & HTTP/2 fallback,
    STT guards word-confidence alignment & mixed-provider signals, partial incremental recovery
  - Config/Tray/Wizard: partial provider merge, fail-closed invalid YAML, atomic last-transcript state,
    unified 'A'/'X' tray icons, dynamic captions, setup dialog runner fallback
"""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from affiner.audio_recorder import AudioRecorder
from affiner.capture_inject import CaptureResult, UndoManager, capture_selection, perform_undo
from affiner.config import AppSettings, HotkeysConfig, PasteConfig, RecordingConfig, STTConfig
from affiner.hotkeys import AffinerHotkeyManager, HotkeyEvent
from affiner.stt.base import SegmentInfo, TranscriptResult, WordConfidence
from affiner.stt.gemini_audio import GeminiAudioBackend
from affiner.stt.groq_whisper import _parse_retry_after
from affiner.stt.guards import apply_stt_guards
from affiner.stt.local_light import LocalWhisperBackend
from affiner.typo import TypoEngine
from affiner.vad import FRAME_SAMPLES, SAMPLE_RATE, IncrementalVADTracker, VADProcessor
from promptcore.desktop.win32_process import (
    ClipboardBackup,
    cancel_pending_clipboard_restore,
    schedule_clipboard_restore,
)
from promptcore.vocab import Vocabulary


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
        assert out == "pls fix the bug"
        assert elapsed_ms < 250.0
    finally:
        release.set()


def test_typo_engine_spanish_and_typo_dense_english_and_unicode(
    shared_typo_engine: TypoEngine,
) -> None:
    spanish = "hola necesito ayuda con este codigo por favor"
    out, signals = shared_typo_engine.process_masked_text(spanish)
    assert out == spanish
    assert signals.non_english is True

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

    out_uni, sig_uni = shared_typo_engine.process_masked_text(
        "We met at the café and couldn’t review the résumé"
    )
    assert sig_uni.non_english is False
    assert out_uni == "We met at the café and couldn’t review the résumé"

    out_pos, sig_pos = shared_typo_engine.process_masked_text("databse’s config didn’t load")
    assert sig_pos.non_english is False
    assert out_pos == "database’s config didn’t load"

    out_fr, sig_fr = shared_typo_engine.process_masked_text("café résumé système problème")
    assert sig_fr.non_english is True
    assert out_fr == "café résumé système problème"


def test_typo_engine_generation_reload_and_public_json_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from symspellpy import SymSpell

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

    te = TypoEngine(enabled=False)
    assert te._ready.is_set() is True
    monkeypatch.setattr(te, "_start_loader", lambda *, lazy=True: None)
    te.set_enabled(True)
    assert te._ready.is_set() is False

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


def test_hotkey_manager_pause_stops_and_resumes_listeners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    starts = 0
    stops = 0

    mgr = AffinerHotkeyManager(hotkeys_cfg=HotkeysConfig(), on_trigger=lambda _: None)

    def _fake_start() -> None:
        nonlocal starts
        starts += 1

    def _fake_stop() -> bool:
        nonlocal stops
        stops += 1
        return False

    monkeypatch.setattr(mgr, "_start_listeners", _fake_start)
    monkeypatch.setattr(mgr, "_stop_listeners_only", _fake_stop)

    mgr.start()
    assert starts == 1

    mgr.set_paused(True)
    assert mgr.paused is True
    assert stops == 1

    # Reload while paused must NOT restart the listener
    mgr.reload(HotkeysConfig(refine_selection="ctrl+alt+p"))
    assert starts == 1

    mgr.set_paused(False)
    assert mgr.paused is False
    assert starts == 2


def test_capture_preserves_trailing_newline_and_elevated_leaves_pending_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.capture_inject as ci_mod

    restored = threading.Event()
    backup = ClipboardBackup(formats={13: "prior"}, backup_ok=True, seq_after_paste=10)
    schedule_clipboard_restore(backup, 0.05, restore_fn=lambda _: (restored.set() or True))
    try:
        monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (555, "Taskmgr.exe", True))
        monkeypatch.setattr(ci_mod, "backup_clipboard", lambda mode="all": ClipboardBackup(formats={13: "cur"}))
        res_elev = capture_selection(AppSettings())
        assert res_elev.is_elevated is True
        assert restored.wait(timeout=0.5)
    finally:
        cancel_pending_clipboard_restore()

    seq_calls = iter([1, 1, 2])
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (100, "notepad.exe", False))
    monkeypatch.setattr(ci_mod, "backup_clipboard", lambda mode="all": ClipboardBackup(formats={13: "orig"}))
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: next(seq_calls, 2))
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _: None)
    monkeypatch.setattr(ci_mod, "read_clipboard_unicode_text", lambda: "pls fix teh bug\r\n")

    res = capture_selection(AppSettings())
    assert res.empty is False
    assert res.text == "pls fix teh bug"
    assert res.had_trailing_newline is True


def test_undo_preserves_record_on_failure_case_insensitive_and_omits_excluded_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.capture_inject as ci_mod
    import affiner.main as af_main

    mgr = UndoManager()
    mgr.record("original secret", "refined", hwnd=101, process_name="WindowsTerminal.exe")

    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (101, "WindowsTerminal.exe", False))
    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda _: False)

    notices: list[str] = []
    ok = perform_undo(mgr, AppSettings(), on_notice=notices.append)
    assert ok is False
    assert mgr.has_undo() is True
    assert any("preserved" in n.lower() for n in notices)

    # Case-insensitive "Ctrl+V" still dispatches ctrl+z
    sent_shortcuts: list[str] = []
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (123, "notepad.exe", False))
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_kw: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", sent_shortcuts.append)
    undo_mgr2 = UndoManager()
    undo_mgr2.record("original text", "replaced text", 123, "notepad.exe")
    settings_upper = AppSettings()
    settings_upper.paste.rules["notepad.exe"] = "Ctrl+V"
    assert perform_undo(undo_mgr2, settings_upper) is True
    assert sent_shortcuts == ["ctrl+z"]

    # Excluded app (local_only=True) must NOT record text in UndoManager
    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        monkeypatch.setattr(
            af_main,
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
        monkeypatch.setattr(af_main, "inject_text", lambda **_k: (True, 5.0))
        res = orch.handle_text_trigger("clean_only")
        assert res is not None
        assert orch.undo_mgr.has_undo() is False
    finally:
        orch.stop()


def test_affiner_config_partial_provider_merge_state_overlay_and_fail_closed(tmp_path: Path) -> None:
    import affiner.main as af_main
    from affiner.config import load_app_settings, save_state_field

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "providers:\n  groq:\n    enabled: false\nstt:\n  allow_cloud_audio: false\n"
        "privacy:\n  allow_cloud_text: false\nmodes:\n  default: clean_plus_improved\n  sentence_punctuation: never\n",
        encoding="utf-8",
    )
    state_file = tmp_path / "state.json"
    assert save_state_field(state_file, "modes", "default", "structured_json") is True

    loaded = load_app_settings(cfg, state_path=state_file)
    assert loaded.providers["groq"].enabled is False
    assert loaded.providers["groq"].models.fast != ""
    assert loaded.stt.allow_cloud_audio is False
    assert loaded.privacy.allow_cloud_text is False
    assert loaded.modes.default == "structured_json"
    assert loaded.modes.sentence_punctuation == "never"

    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("stt: [broken\n", encoding="utf-8")
    cold_bad = load_app_settings(bad_cfg, state_path=tmp_path / "missing_state.json")
    assert cold_bad.stt.allow_cloud_audio is False
    assert cold_bad.privacy.allow_cloud_text is False

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        orch.settings.stt.allow_cloud_audio = False
        orch.settings.privacy.allow_cloud_text = False
        orch.settings.privacy.excluded_apps = ["Vault.exe"]
        cfg.write_text("stt: [broken yaml\n", encoding="utf-8")
        orch.reload_all()
        assert orch.settings.stt.allow_cloud_audio is False
        assert orch.settings.privacy.allow_cloud_text is False
        assert orch.settings.privacy.excluded_apps == ["Vault.exe"]
    finally:
        orch.stop()


def test_clipboard_restored_on_process_error_seq_timing_and_tray_focus_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.capture_inject as ci_mod
    import affiner.main as af_main
    from promptcore.desktop import win32_process as wp

    # 1. Unhandled exception in text_engine.process() still restores cap.backup
    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    restored_on_err: list[ClipboardBackup] = []
    backup = ClipboardBackup(formats={13: "user-important-clipboard"}, backup_ok=True)
    try:
        monkeypatch.setattr(
            af_main,
            "capture_selection",
            lambda _s: CaptureResult(
                text="selected",
                backup=backup,
                hwnd=100,
                process_name="notepad.exe",
                capture_ms=2.0,
            ),
        )
        monkeypatch.setattr(af_main, "restore_clipboard", lambda b: restored_on_err.append(b) or True)
        monkeypatch.setattr(
            orch.text_engine,
            "process",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError, match="boom"):
            orch.handle_text_trigger("clean_only")
        assert restored_on_err == [backup]
    finally:
        orch.stop()

    # 2. seq_after_paste is captured right after write_clipboard_unicode_text
    seq = {"val": 100}
    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda _t: True)
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (555, "notepad.exe", False))
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: seq.__setitem__("val", 101))
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _s: None)
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: seq["val"])
    monkeypatch.setattr(ci_mod, "schedule_clipboard_restore", lambda *_a, **_kw: None)

    b2 = ClipboardBackup(formats={13: "prior"}, backup_ok=True)
    ok, _ = ci_mod.inject_text(
        text="refined",
        target_hwnd=555,
        process_name="notepad.exe",
        settings=AppSettings(),
        backup=b2,
    )
    assert ok is True
    assert b2.seq_after_paste == 100

    # 3. Window change with local_only=True restores backup instead of leaving sensitive text on clipboard
    restored_local: list[ClipboardBackup] = []
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (999, "other.exe", False))
    monkeypatch.setattr(ci_mod, "restore_clipboard", lambda b: restored_local.append(b) or True)
    b3 = ClipboardBackup(formats={13: "prior"}, backup_ok=True)
    ok_local, _ = ci_mod.inject_text(
        text="secret-passphrase",
        target_hwnd=555,
        process_name="KeePassXC.exe",
        settings=AppSettings(),
        backup=b3,
        local_only=True,
    )
    assert ok_local is False
    assert restored_local == [b3]

    # 4. allow_focus_restore=True refocuses target_hwnd when tray menu had explorer.exe focused
    refocused: list[int] = []
    fg_state = {"hwnd": 1111}
    monkeypatch.setattr(ci_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(
        ci_mod,
        "win32gui",
        SimpleNamespace(
            SetForegroundWindow=lambda h: (refocused.append(h), fg_state.__setitem__("hwnd", h))
        ),
        raising=False,
    )
    monkeypatch.setattr(
        ci_mod,
        "get_foreground_window_info",
        lambda: (fg_state["hwnd"], "notepad.exe" if fg_state["hwnd"] == 4242 else "explorer.exe", False),
    )
    monkeypatch.setattr(ci_mod, "backup_clipboard", lambda mode="all": ClipboardBackup(formats={13: "orig"}))
    pasted_tray, _ = ci_mod.inject_text(
        text="rerun output",
        target_hwnd=4242,
        process_name="notepad.exe",
        settings=AppSettings(),
        allow_focus_restore=True,
    )
    assert refocused == [4242]
    assert pasted_tray is True

    # 5. Orchestrator.stop() flushes pending delayed clipboard restore timer
    flushed: list[ClipboardBackup] = []
    monkeypatch.setattr(af_main, "restore_clipboard", lambda b: flushed.append(b) or True)
    pending = ClipboardBackup(formats={13: "pending-user-clip"}, backup_ok=True)
    wp.schedule_clipboard_restore(pending, delay_s=5.0, restore_fn=lambda _b: True)
    orch2 = af_main.AffinerOrchestrator(project_dir=tmp_path)
    orch2.stop()
    assert flushed == [pending]
    assert orch2._stop_event.is_set() is True
    assert orch2._shutdown_done.is_set() is True


def test_orchestrator_lazy_typo_load_and_trailing_newline_undo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import affiner.main as af_main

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

    monkeypatch.setattr(af_main, "setup_logging", lambda: tmp_path / "af.log")
    monkeypatch.setattr(af_main, "load_app_settings", _offline_settings)
    monkeypatch.setattr(
        af_main,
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
    monkeypatch.setattr(af_main, "inject_text", lambda **_kw: (True, 1.0))

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path, lazy_typo_load=False)
    try:
        assert loader_lazy_args == [False]
        assert orch._get_last_telemetry_snapshot() == {}
        res = orch.handle_text_trigger("clean_only")
        assert res is not None
        last_undo = orch.undo_mgr.peek_last()
        assert last_undo is not None
        assert last_undo.original_text == "check logs pls\nsecond line\n"
    finally:
        orch.stop()


def test_ptt_ignores_synthetic_vk_unassigned_mask_key() -> None:
    events: list[HotkeyEvent] = []
    mgr = AffinerHotkeyManager(
        hotkeys_cfg=HotkeysConfig(push_to_talk="ctrl+win"),
        on_trigger=events.append,
    )
    on_press, on_release = mgr._make_kb_ptt_handlers("ctrl+win")

    ctrl_key = SimpleNamespace(name="ctrl_l", vk=0xA2)
    win_key = SimpleNamespace(name="cmd_l", vk=0x5B)
    mask_key = SimpleNamespace(vk=0xE8)

    on_press(ctrl_key)
    on_press(win_key)
    mgr._on_ptt_hold_confirmed()
    assert any(ev.action == "ptt_start" for ev in events)

    on_press(mask_key)
    on_release(mask_key)
    assert not any(ev.action == "ptt_cancel" for ev in events)

    on_release(win_key)
    assert any(ev.action == "ptt_stop" for ev in events)
    assert not any(ev.action == "ptt_cancel" for ev in events)

    events.clear()
    on_press(ctrl_key)
    on_press(win_key)
    mgr._on_ptt_hold_confirmed()
    on_press(SimpleNamespace(char="d", vk=0x44))
    assert any(ev.action == "ptt_cancel" for ev in events)


def test_audio_recorder_session_id_and_incremental_vad_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = AudioRecorder(config=RecordingConfig(pre_roll_ms=64, post_roll_ms=0, min_seconds=0.1))
    monkeypatch.setattr(rec, "ensure_stream", lambda: True)

    assert rec.start(require_stream=True) is True
    sess1 = rec.current_session_id
    rec.feed_block(np.ones(FRAME_SAMPLES * 4, dtype=np.float32) * 0.2)
    assert rec.peek_active_audio(expected_session_id=sess1).size == FRAME_SAMPLES * 4

    _ = rec.stop(apply_post_roll=False)
    assert rec.start(require_stream=True) is True
    sess2 = rec.current_session_id
    assert sess2 > sess1
    rec.feed_block(np.ones(FRAME_SAMPLES * 6, dtype=np.float32) * 0.5)

    assert rec.peek_active_audio(expected_session_id=sess1).size == 0
    assert rec.pop_prefix_samples(FRAME_SAMPLES * 2, expected_session_id=sess1).size == 0
    popped = rec.pop_prefix_samples(FRAME_SAMPLES * 2, expected_session_id=sess2)
    assert popped.size == FRAME_SAMPLES * 2
    rec.cancel()

    # Incremental delta slicing matches full buffer
    rec2 = AudioRecorder()
    rec2.ensure_stream = lambda: True  # type: ignore[method-assign]
    assert rec2.start(require_stream=False) is True
    sid = rec2.current_session_id

    vad = VADProcessor(use_silero=False)
    tracker = IncrementalVADTracker(vad, sample_rate=SAMPLE_RATE)
    speech_block = (0.25 * np.sin(2 * np.pi * 300 * np.arange(FRAME_SAMPLES) / SAMPLE_RATE)).astype(np.float32)
    silence_block = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    split_idx: int | None = None
    for i in range(525):
        rec2.feed_block(speech_block if i < 500 else silence_block)
        if (i + 1) % 8 == 0:
            delta, total = rec2.peek_active_slice(tracker.processed_samples, expected_session_id=sid)
            assert delta.size == total - tracker.processed_samples
            split_idx = tracker.find_split_delta(delta, total, min_speech_s=15.0, min_pause_ms=500)
            if split_idx is not None:
                break
    assert split_idx is not None
    assert 15 * SAMPLE_RATE <= split_idx <= 525 * FRAME_SAMPLES
    rec2.cancel()


def test_rerun_last_preserves_local_only_pin_explorer_fallback_and_busy_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.main as af_main

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        orch._set_last_transcript_state(
            TranscriptResult(text="secret password note", backend="local_light"),
            local_only=True,
            target_hwnd=4242,
            target_proc_name="KeePassXC.exe",
        )

        # Case 1: User switches to non-excluded notepad.exe -> local_only MUST remain True
        monkeypatch.setattr(af_main, "get_foreground_window_info", lambda: (9999, "notepad.exe", False))
        orch.trigger_rerun_last()
        assert orch._work_queue.qsize() == 1

        # While job 1 is still pending, a second trigger is ignored cleanly
        orch.trigger_rerun_last()
        assert orch._work_queue.qsize() == 1

        job1 = orch._work_queue.get_nowait()
        assert job1.kind == "rerun"
        assert job1.target_local_only is True
        assert job1.target_hwnd == 9999

        # Release the busy reservation (as worker loop does in finally)
        with orch._busy_lock:
            orch._pending_jobs = 0

        # Case 2: Triggered via tray menu (explorer.exe focused) -> restores original target HWND
        monkeypatch.setattr(af_main, "get_foreground_window_info", lambda: (1111, "explorer.exe", False))
        orch.trigger_rerun_last(from_tray=True)
        job2 = orch._work_queue.get_nowait()
        assert job2.from_tray is True
        assert job2.target_hwnd == 4242
        assert job2.target_proc_name == "KeePassXC.exe"
        assert job2.target_local_only is True

        with orch._busy_lock:
            orch._pending_jobs = 0

        # Case 3: Triggered via hotkey while focused in File Explorer -> keeps explorer target
        orch.trigger_rerun_last(from_tray=False)
        job3 = orch._work_queue.get_nowait()
        assert job3.target_hwnd == 1111
        assert job3.target_proc_name == "explorer.exe"
        assert job3.target_local_only is True
    finally:
        orch.stop()


def test_atomic_last_transcript_state_prevents_torn_reads(tmp_path: Path) -> None:
    import affiner.main as af_main

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        torn_detected = False
        stop = threading.Event()
        secret_tr = TranscriptResult(text="SECRET_VAULT_NOTE", backend="local_light")
        public_tr = TranscriptResult(text="PUBLIC_NOTE", backend="groq")

        def _writer() -> None:
            for _ in range(300):
                orch._set_last_transcript_state(
                    secret_tr, local_only=True, target_hwnd=111, target_proc_name="KeePassXC.exe"
                )
                orch._set_last_transcript_state(
                    public_tr, local_only=False, target_hwnd=222, target_proc_name="notepad.exe"
                )
            stop.set()

        t = threading.Thread(target=_writer)
        t.start()
        while not stop.is_set():
            st = orch._get_last_transcript_state()
            if (st.transcript is secret_tr and not st.local_only) or (st.transcript is public_tr and st.local_only):
                torn_detected = True
                break
        t.join()
        assert torn_detected is False
    finally:
        orch.stop()


def test_ptt_generation_prevents_wedged_recording_and_reload_cancels_ptt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.hotkeys as hk_mod
    import affiner.main as af_main

    events: list[hk_mod.HotkeyEvent] = []
    mgr = hk_mod.AffinerHotkeyManager(HotkeysConfig(), on_trigger=events.append)

    def _release_during_mask() -> None:
        mgr.handle_ptt_combo_state(combo_active=False)

    monkeypatch.setattr(hk_mod, "send_start_menu_mask_key", _release_during_mask)
    with mgr._lock:
        mgr._ptt_combo_down = True
        mgr._ptt_generation = 1
    mgr._on_ptt_hold_confirmed(expected_gen=1)

    assert "ptt_start" not in [e.action for e in events]
    assert mgr.is_ptt_generation_active(1) is False

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        started: list[bool] = []
        monkeypatch.setattr(orch.recorder, "start", lambda **_k: started.append(True) or True)
        orch.start_recording_session(ptt_generation=1)
        assert started == []
    finally:
        orch.stop()

    reload_events: list[hk_mod.HotkeyEvent] = []
    mgr2 = hk_mod.AffinerHotkeyManager(HotkeysConfig(), on_trigger=reload_events.append)
    with mgr2._lock:
        mgr2._ptt_recording_started = True
        mgr2._active_ptt_gen = 2
    mgr2.reload(HotkeysConfig())
    assert [e.action for e in reload_events] == ["ptt_cancel"]


def test_stt_backends_groq_local_gemini_and_guards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import affiner.main as af_main
    import affiner.stt.gemini_audio as ga_mod
    import affiner.stt.groq_whisper as groq_mod
    from affiner.stt.base import STTAuthError, STTRateLimitError, STTUnavailableError
    from affiner.stt.signals import compute_stt_signals
    from promptcore.llm.net import ConnectionManager

    # 1. Groq retry-after parsing
    assert _parse_retry_after({"retry-after": "14.2s"}) == pytest.approx(14.2)
    assert _parse_retry_after({"x-ratelimit-reset-requests": "1m30s"}) == pytest.approx(90.0)
    assert _parse_retry_after({"retry-after": "2500ms"}) == pytest.approx(2.5)
    assert _parse_retry_after({"retry-after": "0.2s"}) == pytest.approx(1.0)
    assert _parse_retry_after({"retry-after": "Thu, 21 Mar 2026 07:28:00 GMT"}) == 60.0
    assert _parse_retry_after({}) == pytest.approx(60.0)

    # 2. Groq HTTP error mapping
    monkeypatch.setattr(groq_mod, "get_secret", lambda p: "gsk_test_key_123456" if p == "groq" else None)

    def _run_groq(resp: httpx.Response) -> None:
        cm = ConnectionManager(key_getter=lambda _: "gsk_test_key_123456")
        cm._clients["groq"] = httpx.Client(
            base_url="https://api.groq.com/openai/v1",
            transport=httpx.MockTransport(lambda _req: resp),
        )
        cm._client_urls["groq"] = "https://api.groq.com/openai/v1"
        try:
            groq_mod.GroqWhisperBackend(conn_manager=cm).transcribe(b"fLaC0000")
        finally:
            cm.close_all()

    with pytest.raises(STTAuthError):
        _run_groq(httpx.Response(401, text="Unauthorized"))
    with pytest.raises(STTRateLimitError) as rl_inf:
        _run_groq(httpx.Response(429, headers={"retry-after": "inf"}, text="Too Many Requests"))
    assert rl_inf.value.retry_after_s == 60.0
    with pytest.raises(STTRateLimitError) as rl_dur:
        _run_groq(httpx.Response(429, headers={"x-ratelimit-reset-requests": "14.5s"}, text="Rate limited"))
    assert rl_dur.value.retry_after_s == pytest.approx(14.5)
    with pytest.raises(STTUnavailableError):
        _run_groq(httpx.Response(503, text="Service Unavailable"))

    # 3. LocalWhisper resamples 48k -> 16k and uses initial_prompt
    captured: dict[str, Any] = {}

    class _FakeModel:
        def transcribe(self, audio: np.ndarray, **kwargs: Any) -> tuple[list[Any], Any]:
            captured["len"] = audio.size
            captured["kwargs"] = kwargs
            seg = SimpleNamespace(text="hello fastapi", start=0.0, end=1.0, avg_logprob=-0.1, no_speech_prob=0.0, words=[])
            return [seg], None

    local_b = LocalWhisperBackend(model_name="base.en", device="cpu")
    monkeypatch.setattr(local_b, "_ensure_model", lambda: _FakeModel())
    audio_48k = np.sin(np.linspace(0, 20, 48000)).astype(np.float32)
    res_loc = local_b.transcribe(audio_48k, vocab_prompt="FastAPI, PostgreSQL", sample_rate=48000)
    assert res_loc.text == "hello fastapi"
    assert captured["len"] == SAMPLE_RATE
    assert captured["kwargs"]["initial_prompt"] == "FastAPI, PostgreSQL"

    # 4. Gemini Audio null usageMetadata + HTTP/2 ImportError fallback
    calls: list[bool] = []
    real_client = httpx.Client

    def _mock_client(*args: Any, **kwargs: Any) -> httpx.Client:
        calls.append(bool(kwargs.get("http2", False)))
        if kwargs.get("http2"):
            raise ImportError("h2 not installed")
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    c = ga_mod._build_gemini_http_client(timeout_s=5.0)
    try:
        assert calls == [True, False]
    finally:
        c.close()

    def _gem_null_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "fix bug"}]}}],
                "usageMetadata": {"promptTokenCount": None, "candidatesTokenCount": None},
            },
        )

    monkeypatch.setattr(ga_mod, "get_secret", lambda _: "AIzaSyTestKey1234567890")
    gem = GeminiAudioBackend(
        http_client=real_client(base_url=ga_mod.GEMINI_API_BASE, transport=httpx.MockTransport(_gem_null_handler))
    )
    try:
        tr = gem.transcribe(np.ones(1600, dtype=np.float32) * 0.1)
        assert tr.text == "fix bug"
        assert tr.input_tokens > 0 and tr.output_tokens > 0
    finally:
        gem.close()

    # 5. Guards alignment & mixed Groq+local signals
    tr_g = TranscriptResult(
        text="Thank you for watching you fixed main.py",
        segments=[
            SegmentInfo(text="Thank you for watching", start=0.0, end=1.0, avg_logprob=-0.2, no_speech_prob=0.1),
            SegmentInfo(text="you fixed main.py", start=1.0, end=2.0, avg_logprob=-0.1, no_speech_prob=0.05),
        ],
        word_confidences=[
            WordConfidence("Thank", 0.10),
            WordConfidence("you", 0.11),
            WordConfidence("for", 0.12),
            WordConfidence("watching", 0.13),
            WordConfidence("you", 0.95),
            WordConfidence("fixed", 0.98),
            WordConfidence("main", 0.91),
            WordConfidence(".py", 0.92),
        ],
        backend="local_light",
        audio_seconds=2.0,
        input_tokens=50,
        output_tokens=10,
    )
    guarded = apply_stt_guards(tr_g)
    assert guarded.text == "you fixed main.py"
    assert [w.word for w in guarded.word_confidences] == ["you", "fixed", "main", ".py"]

    mixed = TranscriptResult(
        text="first groq segment second local segment",
        segments=[
            SegmentInfo(text="first groq segment", avg_logprob=-0.95),
            SegmentInfo(text="second local segment", avg_logprob=-0.15),
        ],
        word_confidences=[WordConfidence("second", 0.99), WordConfidence("local", 0.99), WordConfidence("segment", 0.99)],
        backend="local_light",
    )
    assert compute_stt_signals(mixed, low_confidence_logprob=-0.7).low_confidence_words >= 3

    # 6. Partial incremental transcript survives when final tail STT fails transiently
    notices: list[str] = []
    monkeypatch.setattr(af_main, "setup_logging", lambda: tmp_path / "af.log")
    monkeypatch.setattr(af_main, "load_app_settings", lambda *_a, **_kw: AppSettings())
    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        orch._notify_user = lambda msg, color="#f59e0b": notices.append(msg)  # type: ignore[method-assign]
        orch.stt_router.transcribe = lambda *_a, **_kw: (_ for _ in ()).throw(
            STTUnavailableError("tail failed", backend="groq")
        )  # type: ignore[method-assign]
        monkeypatch.setattr(af_main, "inject_text", lambda **_kw: (True, 1.0))

        prior_seg = TranscriptResult(text="check auth.py please", backend="groq", audio_seconds=2.0)
        tail_audio = np.full(SAMPLE_RATE, 0.25, dtype=np.float32)
        res_p = orch.process_utterance(
            audio=tail_audio,
            mode="clean_only",
            prior_segments=[prior_seg],
            target_hwnd=1,
            target_proc_name="notepad.exe",
            target_local_only=True,
        )
        assert res_p is not None
        assert "auth.py" in res_p.output
        assert any("partial transcript" in n.lower() for n in notices)
    finally:
        orch.stop()


def test_vad_silero_v4_preonset_ptt_modes_and_unified_tray_wizard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import affiner.hotkeys as hk_mod
    import affiner.tray_app as tray_mod
    import affiner.wizard as wiz_mod
    from promptcore.desktop.tray import BaseTrayApp

    # 1. Silero VAD v4 ONNX path (`input`, `h`, `c`, `sr`)
    v4_calls: list[set[str]] = []

    class _FakeSileroV4Session:
        def run(self, _outputs: Any, feeds: dict[str, Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
            v4_calls.append(set(feeds.keys()))
            return np.array([[0.85]], dtype=np.float32), feeds["h"], feeds["c"]

    vad = VADProcessor(use_silero=True)
    vad._ort_session = _FakeSileroV4Session()
    vad._ort_input_names = {"input", "h", "c", "sr"}

    probs = vad.frame_speech_probabilities(np.zeros(FRAME_SAMPLES * 3, dtype=np.float32), sample_rate=SAMPLE_RATE)
    assert len(probs) == 3 and all(p == pytest.approx(0.85) for p in probs)
    assert v4_calls and all(keys == {"input", "h", "c", "sr"} for keys in v4_calls)

    v4_calls.clear()
    tracker = IncrementalVADTracker(vad, sample_rate=SAMPLE_RATE)
    tracker.find_split(np.zeros(FRAME_SAMPLES * 2, dtype=np.float32), min_speech_s=1.0, min_pause_ms=200)
    assert len(v4_calls) == 2 and tracker.processed_samples == FRAME_SAMPLES * 2

    # 2. VAD pause compression preserves pre-onset frame right before next speech burst
    vad_e = VADProcessor(
        use_silero=False, threshold=0.45, energy_threshold=0.05, max_pause_ms=320, target_pause_ms=192, pad_ms=64
    )
    speech1 = np.full(FRAME_SAMPLES * 4, 0.25, dtype=np.float32)
    silence = np.zeros(FRAME_SAMPLES * 20, dtype=np.float32)
    pre_onset_marker = 0.005
    silence[-FRAME_SAMPLES:] = pre_onset_marker
    speech2 = np.full(FRAME_SAMPLES * 4, 0.25, dtype=np.float32)
    trimmed = vad_e.trim(np.concatenate([speech1, silence, speech2]), sample_rate=SAMPLE_RATE)
    assert np.any(np.isclose(trimmed, pre_onset_marker))

    # 3. `right_ctrl` & `mouse_x1` PTT listeners
    events: list[hk_mod.HotkeyEvent] = []
    kb_started = threading.Event()
    monkeypatch.setattr(hk_mod, "PTT_HOLD_DELAY_S", 0.01)
    monkeypatch.setattr(hk_mod, "IS_WINDOWS", False)

    def _on_kb_event(ev: hk_mod.HotkeyEvent) -> None:
        events.append(ev)
        if ev.action == "ptt_start":
            kb_started.set()

    mgr_rctrl = hk_mod.AffinerHotkeyManager(HotkeysConfig(push_to_talk="right_ctrl"), on_trigger=_on_kb_event)
    on_press, on_release = mgr_rctrl._make_kb_ptt_handlers("right_ctrl")
    on_press(types.SimpleNamespace(name="ctrl_r"))
    assert kb_started.wait(timeout=1.0)
    on_release(types.SimpleNamespace(name="ctrl_r"))
    assert [e.action for e in events] == ["ptt_start", "ptt_stop"]

    mouse_events: list[hk_mod.HotkeyEvent] = []
    mouse_started = threading.Event()
    captured_click: list[Any] = []

    class _FakeMouseListener:
        def __init__(self, *, on_click: Any) -> None:
            self.daemon = False
            captured_click.append(on_click)

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

    fake_pynput = types.ModuleType("pynput")
    fake_pynput.mouse = types.SimpleNamespace(Listener=_FakeMouseListener)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pynput", fake_pynput)

    def _on_mouse_event(ev: hk_mod.HotkeyEvent) -> None:
        mouse_events.append(ev)
        if ev.action == "ptt_start":
            mouse_started.set()

    mgr_mouse = hk_mod.AffinerHotkeyManager(HotkeysConfig(push_to_talk="mouse_x1"), on_trigger=_on_mouse_event)
    mgr_mouse._start_ptt_listener()
    assert len(captured_click) == 1
    btn_x1 = types.SimpleNamespace(name="x1")
    captured_click[0](0, 0, btn_x1, True)
    assert mouse_started.wait(timeout=1.0)
    captured_click[0](0, 0, btn_x1, False)
    assert [e.action for e in mouse_events] == ["ptt_start", "ptt_stop"]

    # 4. STT profile & PasteConfig helpers
    assert STTConfig(profile="stt_cloud").resolved_chain() == ["groq", "gemini", "local_light"]
    assert STTConfig(profile="stt_cloud_only").resolved_chain() == ["groq", "gemini"]
    assert STTConfig(profile="stt_local_light").resolved_local_model() == "base.en"
    assert STTConfig(profile="stt_local_accurate").resolved_local_model() == "small.en"
    assert PasteConfig().get_paste_shortcut("windowsterminal.exe") == "ctrl+shift+v"

    # 5. Unified TrayApp icons ('A' vs 'X'), dynamic captions, and setup dialog runner fallback
    states: list[tray_mod.TrayState] = ["idle", "recording", "processing", "done", "error", "offline"]
    images = {s: tray_mod.create_tray_icon_image(s, size=64) for s in states}
    assert all(img.size == (64, 64) for img in images.values())
    assert len({img.tobytes() for img in images.values()}) == len(states)

    launched = threading.Event()
    monkeypatch.setattr(tray_mod, "run_setup_dialog_if_needed", lambda **_kwargs: launched.set() or True)

    current_hotkeys = {"mode_1": "ctrl+alt+1", "undo_last": "ctrl+alt+z", "rerun_last": "ctrl+alt+r"}
    tray = tray_mod.TrayApp(
        get_active_mode=lambda: "clean_only",
        set_active_mode=lambda _m: None,
        is_voice_enabled=lambda: True,
        toggle_voice_enabled=lambda: None,
        get_stt_profile=lambda: "stt_cloud",
        set_stt_profile=lambda _p: None,
        get_last_telemetry=dict,
        get_daily_usage=dict,
        get_privacy_flags=lambda: (True, True),
        toggle_allow_cloud_text=lambda: None,
        toggle_allow_cloud_audio=lambda: None,
        is_paused=lambda: False,
        toggle_pause=lambda: None,
        on_undo=lambda: None,
        on_rerun_last=lambda: None,
        on_reload=lambda: None,
        on_quit=lambda: None,
        config_path=tmp_path / "config.yaml",
        vocab_path=tmp_path / "vocabulary.txt",
        log_path=tmp_path / "affiner.log",
        ui_runner=lambda _cb: False,
        get_hotkeys=lambda: dict(current_hotkeys),
    )
    assert isinstance(tray, BaseTrayApp)
    assert tray._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+1") == "Mode 1: Clean Only (Ctrl+Alt+1)"
    current_hotkeys["mode_1"] = "ctrl+shift+f9"
    current_hotkeys["rerun_last"] = "ctrl+alt+f8"
    assert tray._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+1") == "Mode 1: Clean Only (Ctrl+Shift+F9)"
    assert tray._menu_caption("Re-run Last Voice Transcript", "rerun_last", "ctrl+alt+r") == (
        "Re-run Last Voice Transcript (Ctrl+Alt+F8)"
    )
    tray._open_setup_dialog()
    assert launched.wait(timeout=1.5)
    tray.stop()

    # 6. Setup dialog skips when keys exist and handles ui_runner failure cleanly
    called: list[bool] = []
    monkeypatch.setattr(wiz_mod, "list_configured_providers", lambda: ["groq"])
    assert wiz_mod.run_setup_dialog_if_needed(force=False, ui_runner=lambda _cb: called.append(True) or True) is True
    assert called == []
    assert wiz_mod.run_setup_dialog_if_needed(force=True, ui_runner=lambda _cb: False, wait=True) is False
