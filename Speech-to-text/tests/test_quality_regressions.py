"""
Comprehensive regression tests covering P0/P1/P2 fixes across Speech-to-text (VoicePrompt AI):
  - Critical #1: Synthetic VK_UNASSIGNED_MASK (0xE8) ignored in Ctrl+Win PTT handler
  - High #10: AudioRecorder monotonic session_id prevents cross-session peek/pop corruption
  - High #11: Re-run Last preserves excluded_apps local_only privacy pin & tray target window
  - Med #16: Go-style duration parsing in GroqWhisperBackend _parse_retry_after
  - Med #18: LocalWhisperBackend resamples non-16kHz audio and uses initial_prompt
  - Med #19: O(N) IncrementalVADTracker matches find_incremental_split without rescanning
  - Med #20: GeminiAudioBackend handles null usageMetadata; single-call respects stt.chain & custom schema
  - Low: apply_stt_guards filters word_confidences from dropped hallucinated segments
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from voiceprompt.audio_recorder import AudioRecorder
from voiceprompt.config import HotkeysConfig, RecordingConfig
from voiceprompt.hotkeys import HotkeyEvent, VoiceHotkeyManager
from voiceprompt.stt.base import SegmentInfo, TranscriptResult, WordConfidence
from voiceprompt.stt.gemini_audio import GeminiAudioBackend
from voiceprompt.stt.groq_whisper import _parse_retry_after
from voiceprompt.stt.guards import apply_stt_guards
from voiceprompt.stt.local_light import LocalWhisperBackend
from voiceprompt.vad import FRAME_SAMPLES, SAMPLE_RATE, IncrementalVADTracker, VADProcessor


def test_ptt_ignores_synthetic_vk_unassigned_mask_key() -> None:
    events: list[HotkeyEvent] = []
    mgr = VoiceHotkeyManager(
        hotkeys_cfg=HotkeysConfig(push_to_talk="ctrl+win"),
        on_trigger=events.append,
    )
    on_press, on_release = mgr._make_kb_ptt_handlers("ctrl+win")

    ctrl_key = SimpleNamespace(name="ctrl_l", vk=0xA2)
    win_key = SimpleNamespace(name="cmd_l", vk=0x5B)
    mask_key = SimpleNamespace(vk=0xE8)

    # Simulate active PTT session then receiving synthetic 0xE8 mask key press/release
    on_press(ctrl_key)
    on_press(win_key)
    mgr._on_ptt_hold_confirmed()
    assert any(ev.action == "ptt_start" for ev in events)

    on_press(mask_key)
    on_release(mask_key)
    assert not any(ev.action == "ptt_cancel" for ev in events)

    # Releasing Win should emit ptt_stop cleanly (not ptt_cancel)
    on_release(win_key)
    assert any(ev.action == "ptt_stop" for ev in events)
    assert not any(ev.action == "ptt_cancel" for ev in events)

    # Sanity check: a real extra key (e.g. 'd' for Ctrl+Win+D) still cancels PTT
    events.clear()
    on_press(ctrl_key)
    on_press(win_key)
    mgr._on_ptt_hold_confirmed()
    on_press(SimpleNamespace(char="d", vk=0x44))
    assert any(ev.action == "ptt_cancel" for ev in events)


def test_audio_recorder_session_id_isolates_stale_incremental_pops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = AudioRecorder(config=RecordingConfig(pre_roll_ms=64, post_roll_ms=0, min_seconds=0.1))
    monkeypatch.setattr(rec, "ensure_stream", lambda: True)

    assert rec.start(require_stream=True) is True
    sess1 = rec.current_session_id
    rec.feed_block(np.ones(FRAME_SAMPLES * 4, dtype=np.float32) * 0.2)
    assert rec.peek_active_audio(expected_session_id=sess1).size == FRAME_SAMPLES * 4

    # Stop session 1 and start session 2
    _ = rec.stop(apply_post_roll=False)
    assert rec.start(require_stream=True) is True
    sess2 = rec.current_session_id
    assert sess2 > sess1
    rec.feed_block(np.ones(FRAME_SAMPLES * 6, dtype=np.float32) * 0.5)

    # Stale session 1 worker must NOT peek or pop session 2 audio!
    assert rec.peek_active_audio(expected_session_id=sess1).size == 0
    assert rec.pop_prefix_samples(FRAME_SAMPLES * 2, expected_session_id=sess1).size == 0
    assert rec.peek_active_audio(expected_session_id=sess2).size == FRAME_SAMPLES * 6

    # Session 2 worker can pop normally
    popped = rec.pop_prefix_samples(FRAME_SAMPLES * 2, expected_session_id=sess2)
    assert popped.size == FRAME_SAMPLES * 2
    assert rec.peek_active_audio(expected_session_id=sess2).size == FRAME_SAMPLES * 4


def test_rerun_last_preserves_excluded_app_local_only_pin_and_explorer_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        orch._last_transcript = TranscriptResult(text="secret password note", backend="local_light")
        orch._last_transcript_local_only = True
        orch._last_target_hwnd = 4242
        orch._last_target_proc_name = "KeePassXC.exe"

        # Case 1: User switches to non-excluded notepad.exe -> local_only MUST remain True!
        monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (9999, "notepad.exe", False))
        orch.trigger_rerun_last()
        job1 = orch._work_queue.get_nowait()
        assert job1.kind == "rerun"
        assert job1.target_local_only is True
        assert job1.target_hwnd == 9999

        # Case 2: Triggered via system tray menu (focus on explorer.exe) -> restores original target HWND
        monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (1111, "explorer.exe", False))
        orch.trigger_rerun_last(from_tray=True)
        job2 = orch._work_queue.get_nowait()
        assert job2.target_hwnd == 4242
        assert job2.target_proc_name == "KeePassXC.exe"
        assert job2.target_local_only is True

        # Case 3: Triggered via hotkey while focused in File Explorer (explorer.exe) -> keeps explorer target
        orch.trigger_rerun_last(from_tray=False)
        job3 = orch._work_queue.get_nowait()
        assert job3.target_hwnd == 1111
        assert job3.target_proc_name == "explorer.exe"
        assert job3.target_local_only is True
    finally:
        orch.stop()


def test_groq_parse_retry_after_go_durations() -> None:
    assert _parse_retry_after({"retry-after": "14.2s"}) == pytest.approx(14.2)
    assert _parse_retry_after({"x-ratelimit-reset-requests": "1m30s"}) == pytest.approx(90.0)
    assert _parse_retry_after({"retry-after": "2500ms"}) == pytest.approx(2.5)
    assert _parse_retry_after({"retry-after": "0.2s"}) == pytest.approx(1.0)
    assert _parse_retry_after({}) == pytest.approx(60.0)


def test_local_whisper_resamples_and_uses_initial_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeModel:
        def transcribe(self, audio: np.ndarray, **kwargs: Any) -> tuple[list[Any], Any]:
            captured["len"] = audio.size
            captured["kwargs"] = kwargs
            seg = SimpleNamespace(
                text="hello fastapi",
                start=0.0,
                end=1.0,
                avg_logprob=-0.1,
                no_speech_prob=0.0,
                words=[],
            )
            return [seg], None

    backend = LocalWhisperBackend(model_name="base.en", device="cpu")
    monkeypatch.setattr(backend, "_ensure_model", lambda: _FakeModel())

    # 1 second of 48 kHz audio should be resampled down to 16 kHz (16,000 samples)
    audio_48k = np.sin(np.linspace(0, 20, 48000)).astype(np.float32)
    res = backend.transcribe(audio_48k, vocab_prompt="FastAPI, PostgreSQL", sample_rate=48000)

    assert res.text == "hello fastapi"
    assert captured["len"] == SAMPLE_RATE
    assert captured["kwargs"]["initial_prompt"] == "FastAPI, PostgreSQL"
    assert "hotwords" not in captured["kwargs"]


def test_incremental_vad_tracker_is_linear_and_matches_split() -> None:
    vad = VADProcessor(use_silero=False)
    tracker = IncrementalVADTracker(vad, sample_rate=SAMPLE_RATE)

    eval_calls = 0
    orig_eval = tracker._eval_new_frames

    def _counting_eval(frames: np.ndarray) -> list[float]:
        nonlocal eval_calls
        eval_calls += int(frames.shape[0])
        return orig_eval(frames)

    tracker._eval_new_frames = _counting_eval  # type: ignore[method-assign]

    # Build 2.0s speech + 0.8s silence fed incrementally in 0.25s chunks
    speech = np.full(int(2.0 * SAMPLE_RATE), 0.15, dtype=np.float32)
    silence = np.zeros(int(0.8 * SAMPLE_RATE), dtype=np.float32)
    full_audio = np.concatenate([speech, silence])

    split_idx: int | None = None
    step = int(0.25 * SAMPLE_RATE)
    for end in range(step, full_audio.size + step, step):
        chunk = full_audio[: min(end, full_audio.size)]
        split_idx = tracker.find_split(chunk, min_speech_s=1.5, min_pause_ms=500)
        if split_idx is not None:
            break

    expected = vad.find_incremental_split(full_audio, min_speech_s=1.5, min_pause_ms=500)
    assert split_idx is not None
    assert split_idx == expected
    # Each complete 512-sample frame is evaluated at most ONCE across all polls (O(N), not O(N^2))
    assert eval_calls <= (full_audio.size // FRAME_SAMPLES)


def test_gemini_null_usage_metadata_and_single_call_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"transcript": "fix bug", "output": "Fix the bug."})}
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": None, "candidatesTokenCount": None},
            },
        )

    client = httpx.Client(base_url="https://generativelanguage.googleapis.com/v1beta", transport=httpx.MockTransport(_handler))
    gem = GeminiAudioBackend(http_client=client)
    monkeypatch.setattr("voiceprompt.stt.gemini_audio.get_secret", lambda _: "fake-gemini-key")

    try:
        res = gem.transcribe_and_refine(np.ones(1600, dtype=np.float32) * 0.1, mode="clean_only")
        assert res.transcript == "fix bug"
        assert res.output == "Fix the bug."
        assert res.input_tokens == 120
        assert res.output_tokens == 60
    finally:
        gem.close()

    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        clip = np.ones(SAMPLE_RATE, dtype=np.float32) * 0.2
        # Removing gemini from stt.chain disables single-call Gemini
        orch.settings.stt.chain = ["groq", "local_light"]
        assert orch._try_single_call_gemini(clip, "clean_only") is None

        # Custom Mode 3 schema skips single-call Gemini so 2-step pipeline handles it
        orch.settings.stt.chain = ["groq", "gemini"]
        orch.settings.schemas.structured_json = str(tmp_path / "custom.json")
        assert orch._try_single_call_gemini(clip, "structured_json") is None
    finally:
        orch.stop()


def test_stt_guards_filter_dropped_segment_word_confidences() -> None:
    tr = TranscriptResult(
        text="Fix the bug Thank you for watching",
        segments=[
            SegmentInfo(text="Fix the bug", start=0.0, end=1.0, avg_logprob=-0.1, no_speech_prob=0.05),
            SegmentInfo(text="Thank you for watching", start=1.0, end=2.0, avg_logprob=-0.2, no_speech_prob=0.1),
        ],
        word_confidences=[
            WordConfidence("Fix", 0.99),
            WordConfidence("the", 0.98),
            WordConfidence("bug", 0.97),
            WordConfidence("Thank", 0.10),
            WordConfidence("you", 0.10),
            WordConfidence("for", 0.10),
            WordConfidence("watching", 0.10),
        ],
        audio_seconds=2.0,
    )
    guarded = apply_stt_guards(tr)
    assert guarded.text == "Fix the bug"
    assert [w.word for w in guarded.word_confidences] == ["Fix", "the", "bug"]


def test_stt_guards_preserve_tech_tokens_and_drop_leading_hallucination_words() -> None:
    tr = TranscriptResult(
        text="Thank you for watching Thank you for fixing main.py",
        segments=[
            SegmentInfo(
                text="Thank you for watching",
                start=0.0,
                end=1.0,
                avg_logprob=-0.2,
                no_speech_prob=0.85,
            ),
            SegmentInfo(
                text="Thank you for fixing main.py",
                start=1.0,
                end=2.5,
                avg_logprob=-0.1,
                no_speech_prob=0.05,
            ),
        ],
        word_confidences=[
            WordConfidence("Thank", 0.05),
            WordConfidence("you", 0.05),
            WordConfidence("for", 0.05),
            WordConfidence("watching", 0.05),
            WordConfidence("Thank", 0.99),
            WordConfidence("you", 0.99),
            WordConfidence("for", 0.99),
            WordConfidence("fixing", 0.98),
            WordConfidence("main.py", 0.45),
        ],
        audio_seconds=2.5,
    )
    guarded = apply_stt_guards(tr)
    assert guarded.text == "Thank you for fixing main.py"
    assert [(w.word, w.probability) for w in guarded.word_confidences] == [
        ("Thank", 0.99),
        ("you", 0.99),
        ("for", 0.99),
        ("fixing", 0.98),
        ("main.py", 0.45),
    ]


def test_groq_retry_after_ignores_http_date_and_voice_hotkeys_pause_unregisters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _parse_retry_after({"retry-after": "Thu, 21 Mar 2026 07:28:00 GMT"}) == 60.0

    mgr = VoiceHotkeyManager(HotkeysConfig(), on_trigger=lambda _e: None)
    starts: list[str] = []
    stops: list[str] = []
    monkeypatch.setattr(mgr, "_start_listeners", lambda: starts.append("start"))
    monkeypatch.setattr(mgr, "_stop_listeners_only", lambda: stops.append("stop"))

    mgr.start()
    assert starts == ["start"]
    mgr.set_paused(True)
    assert stops == ["stop"]
    mgr.reload(HotkeysConfig())
    assert len(starts) == 1  # stays paused across reload
    mgr.set_paused(False)
    assert len(starts) == 2


def test_voice_busy_behavior_ignore_blocks_while_job_queued(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        orch.settings.ui.busy_behavior = "ignore"
        orch._last_transcript = TranscriptResult(text="hello world", backend="local_light")
        monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (100, "notepad.exe", False))

        orch.trigger_rerun_last()
        assert orch._work_queue.qsize() == 1

        # While job 1 is still queued (worker hasn't even dequeued it yet), a second trigger is ignored
        orch.trigger_rerun_last()
        assert orch._work_queue.qsize() == 1

        # Once drained, a new trigger succeeds
        _ = orch._work_queue.get_nowait()
        orch.trigger_rerun_last()
        assert orch._work_queue.qsize() == 1
    finally:
        orch.stop()


def test_voiceprompt_config_partial_provider_override_and_fail_closed(tmp_path: Path) -> None:
    import voiceprompt.main as vp_main
    from voiceprompt.config import load_app_settings

    # Partial provider override merges cleanly on top of defaults
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "providers:\n  groq:\n    enabled: false\nstt:\n  allow_cloud_audio: false\nprivacy:\n  allow_cloud_text: false\n",
        encoding="utf-8",
    )
    loaded = load_app_settings(cfg, providers_override_path=tmp_path / "missing_providers.yaml")
    assert loaded.providers["groq"].enabled is False
    assert loaded.providers["groq"].models.fast != ""
    assert loaded.stt.allow_cloud_audio is False
    assert loaded.privacy.allow_cloud_text is False

    # Cold-start invalid YAML fails CLOSED for both cloud audio and cloud text
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("stt: [broken\n", encoding="utf-8")
    cold_bad = load_app_settings(bad_cfg, providers_override_path=tmp_path / "missing_providers.yaml")
    assert cold_bad.stt.allow_cloud_audio is False
    assert cold_bad.privacy.allow_cloud_text is False

    # Hot-reload invalid YAML retains previous valid settings
    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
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


def test_voiceprompt_atomic_last_transcript_state_prevents_torn_reads(tmp_path: Path) -> None:
    import threading

    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        torn_detected = False
        stop = threading.Event()
        secret_tr = TranscriptResult(text="SECRET_VAULT_NOTE", backend="local_light")
        public_tr = TranscriptResult(text="PUBLIC_NOTE", backend="groq")

        def _writer() -> None:
            for _ in range(300):
                orch._set_last_transcript_state(
                    secret_tr,
                    local_only=True,
                    target_hwnd=111,
                    target_proc_name="KeePassXC.exe",
                )
                orch._set_last_transcript_state(
                    public_tr,
                    local_only=False,
                    target_hwnd=222,
                    target_proc_name="notepad.exe",
                )
            stop.set()

        t = threading.Thread(target=_writer)
        t.start()
        while not stop.is_set():
            st = orch._get_last_transcript_state()
            if st.transcript is secret_tr and not st.local_only:
                torn_detected = True
                break
            if st.transcript is public_tr and st.local_only:
                torn_detected = True
                break
        t.join()
        assert torn_detected is False
    finally:
        orch.stop()


def test_voiceprompt_inject_text_seq_timing_and_tray_focus_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import voiceprompt.injector as injector_mod
    import voiceprompt.main as vp_main
    from promptcore.desktop.win32_process import ClipboardBackup
    from voiceprompt.config import AppSettings

    # 1. seq_after_paste must be captured right after write_clipboard_unicode_text
    seq = {"val": 200}
    scheduled: list[ClipboardBackup] = []
    monkeypatch.setattr(injector_mod, "backup_clipboard", lambda: ClipboardBackup(formats={13: "orig"}))
    monkeypatch.setattr(injector_mod, "write_clipboard_unicode_text", lambda _t: True)
    monkeypatch.setattr(injector_mod, "get_foreground_window_info", lambda: (4242, "notepad.exe", False))
    monkeypatch.setattr(injector_mod, "release_modifiers", lambda **_: seq.__setitem__("val", 201))
    monkeypatch.setattr(injector_mod, "send_shortcut", lambda _s: None)
    monkeypatch.setattr(injector_mod, "get_clipboard_sequence_number", lambda: seq["val"])
    monkeypatch.setattr(
        injector_mod,
        "schedule_clipboard_restore",
        lambda backup, *_a, **_kw: scheduled.append(backup),
    )

    pasted, _ = injector_mod.inject_text(
        text="hello",
        target_hwnd=4242,
        process_name="notepad.exe",
        settings=AppSettings(),
    )
    assert pasted is True
    assert len(scheduled) == 1
    assert scheduled[0].seq_after_paste == 200

    # 2. allow_focus_restore=True refocuses target_hwnd when tray menu had explorer.exe focused
    refocused: list[int] = []
    fg_state = {"hwnd": 1111}
    monkeypatch.setattr(injector_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(
        injector_mod,
        "win32gui",
        SimpleNamespace(
            SetForegroundWindow=lambda h: (refocused.append(h), fg_state.__setitem__("hwnd", h))
        ),
        raising=False,
    )
    monkeypatch.setattr(
        injector_mod,
        "get_foreground_window_info",
        lambda: (fg_state["hwnd"], "notepad.exe" if fg_state["hwnd"] == 4242 else "explorer.exe", False),
    )
    pasted_tray, _ = injector_mod.inject_text(
        text="rerun output",
        target_hwnd=4242,
        process_name="notepad.exe",
        settings=AppSettings(),
        allow_focus_restore=True,
    )
    assert refocused == [4242]
    assert pasted_tray is True

    # 3. trigger_rerun_last(from_tray=True) marks UtteranceJob.from_tray=True
    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        orch._set_last_transcript_state(
            TranscriptResult(text="hello world", backend="groq"),
            local_only=False,
            target_hwnd=4242,
            target_proc_name="notepad.exe",
        )
        monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (1111, "explorer.exe", False))
        orch.trigger_rerun_last(from_tray=True)
        job = orch._work_queue.get_nowait()
        assert job.from_tray is True
        assert job.target_hwnd == 4242
    finally:
        orch.stop()


def test_voiceprompt_ptt_generation_prevents_wedged_recording_and_reload_cancels_ptt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import voiceprompt.hotkeys as hk_mod
    import voiceprompt.main as vp_main
    from voiceprompt.config import HotkeysConfig

    events: list[hk_mod.HotkeyEvent] = []
    mgr = hk_mod.VoiceHotkeyManager(HotkeysConfig(), on_trigger=events.append)

    # Simulate user releasing Ctrl+Win WHILE _on_ptt_hold_confirmed is inside send_start_menu_mask_key()
    def _release_during_mask() -> None:
        mgr.handle_ptt_combo_state(combo_active=False)

    monkeypatch.setattr(hk_mod, "send_start_menu_mask_key", _release_during_mask)

    with mgr._lock:
        mgr._ptt_combo_down = True
        mgr._ptt_generation = 1
    mgr._on_ptt_hold_confirmed(expected_gen=1)

    # ptt_start MUST NOT be dispatched after release already cleared generation 1
    actions = [e.action for e in events]
    assert "ptt_start" not in actions
    assert mgr.is_ptt_generation_active(1) is False

    # Even if an out-of-order stale ptt_start(generation=1) reaches orchestrator, it refuses to start
    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        started: list[bool] = []
        monkeypatch.setattr(orch.recorder, "start", lambda **_k: started.append(True) or True)
        orch.start_recording_session(ptt_generation=1)
        assert started == []
    finally:
        orch.stop()

    # Reloading hotkeys mid-PTT must dispatch ptt_cancel so recorder never wedges ON
    reload_events: list[hk_mod.HotkeyEvent] = []
    mgr2 = hk_mod.VoiceHotkeyManager(HotkeysConfig(), on_trigger=reload_events.append)
    with mgr2._lock:
        mgr2._ptt_recording_started = True
        mgr2._active_ptt_gen = 2
    mgr2.reload(HotkeysConfig())
    assert [e.action for e in reload_events] == ["ptt_cancel"]


def test_audio_recorder_peek_active_slice_and_incremental_vad_delta() -> None:
    import numpy as np

    from voiceprompt.audio_recorder import AudioRecorder
    from voiceprompt.vad import FRAME_SAMPLES, SAMPLE_RATE, IncrementalVADTracker, VADProcessor

    rec = AudioRecorder()
    rec.ensure_stream = lambda: True  # type: ignore[method-assign]
    assert rec.start(require_stream=False) is True
    sess_id = rec.current_session_id

    # Feed 16s of speech + 0.6s of silence incrementally and verify delta slicing matches full buffer
    vad = VADProcessor()
    vad._silero_failed = True  # deterministic energy VAD
    tracker = IncrementalVADTracker(vad, sample_rate=SAMPLE_RATE)

    speech_block = (0.25 * np.sin(2 * np.pi * 300 * np.arange(FRAME_SAMPLES) / SAMPLE_RATE)).astype(np.float32)
    silence_block = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    split_idx: int | None = None
    # 500 blocks = 16.0s of speech, then 25 blocks = 0.8s of silence
    for i in range(525):
        rec.feed_block(speech_block if i < 500 else silence_block)
        if (i + 1) % 8 == 0:
            delta, total = rec.peek_active_slice(tracker.processed_samples, expected_session_id=sess_id)
            assert delta.size == total - tracker.processed_samples
            split_idx = tracker.find_split_delta(delta, total, min_speech_s=15.0, min_pause_ms=500)
            if split_idx is not None:
                break

    assert split_idx is not None
    assert 15 * SAMPLE_RATE <= split_idx <= 525 * FRAME_SAMPLES
    rec.cancel()


def test_voiceprompt_single_call_guards_and_stt_error_reporting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import numpy as np

    from promptcore.prompt_engine import PromptEngine
    from voiceprompt.config import AppSettings
    from voiceprompt.single_call import try_single_call_gemini
    from voiceprompt.stt import STTRouter, STTUnavailableError
    from voiceprompt.stt.gemini_audio import GeminiAudioBackend, SingleCallResult

    settings = AppSettings()
    settings.stt.profile = "stt_cloud"
    settings.stt.single_call = True

    class _FakeGemini(GeminiAudioBackend):
        def __init__(self, result: SingleCallResult | Exception) -> None:
            self._result = result

        def healthy(self) -> bool:
            return True

        def transcribe_and_refine(self, *_args: object, **_kwargs: object) -> SingleCallResult:
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    engine = PromptEngine(settings=settings, input_type="transcript")
    audio = np.ones(1600, dtype=np.float32) * 0.2
    try:
        # 1. Mode 2 answering prefix in `clean` must be rejected -> None
        gem_bad_m2 = _FakeGemini(
            SingleCallResult(
                transcript="fix bug in app.py",
                output='{"clean": "Sure, here is the cleaned text: fix bug in app.py", "enhanced": "Fix the bug in app.py."}',
                model="gemini-2.5-flash-lite",
                ms=120.0,
            )
        )
        router_m2 = STTRouter(settings=settings, backends={"gemini": gem_bad_m2})
        assert (
            try_single_call_gemini(
                trimmed_audio=audio,
                mode="clean_plus_improved",
                settings_snap=settings,
                stt_router=router_m2,
                engine=engine,
                vocab_terms=[],
            )
            is None
        )

        # 2. Mode 3 answering prefix in `goal` must be rejected -> None
        gem_bad_m3 = _FakeGemini(
            SingleCallResult(
                transcript="fix bug in app.py",
                output='{"goal": "Certainly! Here is your JSON for app.py", "context": "", "constraints": [], "output_format": ""}',
                model="gemini-2.5-flash-lite",
                ms=120.0,
            )
        )
        router_m3 = STTRouter(settings=settings, backends={"gemini": gem_bad_m3})
        assert (
            try_single_call_gemini(
                trimmed_audio=audio,
                mode="structured_json",
                settings_snap=settings,
                stt_router=router_m3,
                engine=engine,
                vocab_terms=[],
            )
            is None
        )

        # 3. Valid Mode 1 passes guard and preserves code span
        gem_ok = _FakeGemini(
            SingleCallResult(
                transcript="open app.py please",
                output="<output>Open app.py please.</output>",
                model="gemini-2.5-flash-lite",
                ms=100.0,
            )
        )
        router_ok = STTRouter(settings=settings, backends={"gemini": gem_ok})
        pair = try_single_call_gemini(
            trimmed_audio=audio,
            mode="clean_only",
            settings_snap=settings,
            stt_router=router_ok,
            engine=engine,
            vocab_terms=[],
        )
        assert pair is not None
        assert "app.py" in pair[1].output

        # 4. STTError reports back to stt_router.report_error("gemini", exc)
        reported: list[tuple[str, Exception]] = []
        gem_err = _FakeGemini(STTUnavailableError("503 down", backend="gemini", status_code=503))
        router_err = STTRouter(settings=settings, backends={"gemini": gem_err})
        monkeypatch.setattr(router_err, "report_error", lambda p, e: reported.append((p, e)))
        assert (
            try_single_call_gemini(
                trimmed_audio=audio,
                mode="clean_only",
                settings_snap=settings,
                stt_router=router_err,
                engine=engine,
                vocab_terms=[],
            )
            is None
        )
        assert len(reported) == 1 and reported[0][0] == "gemini"
    finally:
        engine.close()


def test_voiceprompt_tray_error_icon_differs_from_recording_and_wizard_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import voiceprompt.tray_app as tray_mod
    from promptcore.desktop.tray import BaseTrayApp

    rec_img = tray_mod.create_tray_icon_image("recording", size=64)
    err_img = tray_mod.create_tray_icon_image("error", size=64)
    # Error badge renders white 'X' while recording renders white 'V'
    assert rec_img.tobytes() != err_img.tobytes()

    launched = threading.Event()
    monkeypatch.setattr(
        tray_mod,
        "run_first_run_wizard_if_needed",
        lambda **_kwargs: launched.set() or True,
    )

    tray = tray_mod.TrayApp(
        get_active_mode=lambda: "clean_only",
        set_active_mode=lambda _m: None,
        get_stt_profile=lambda: "stt_cloud",
        set_stt_profile=lambda _p: None,
        get_last_telemetry=dict,
        get_daily_usage=dict,
        get_privacy_flags=lambda: (True, True, False),
        toggle_allow_cloud_audio=lambda: None,
        toggle_allow_cloud_text=lambda: None,
        toggle_exclude_training=lambda: None,
        is_paused=lambda: False,
        toggle_pause=lambda: None,
        on_rerun_last=lambda: None,
        on_reload=lambda: None,
        on_quit=lambda: None,
        config_path=tmp_path / "config.yaml",
        vocab_path=tmp_path / "vocabulary.txt",
        log_path=tmp_path / "voiceprompt.log",
        ui_runner=lambda _cb: False,
    )
    assert isinstance(tray, BaseTrayApp)
    tray._open_setup_wizard()
    assert launched.wait(timeout=1.5)
    tray.stop()


def test_voiceprompt_stt_config_profiles_and_paste_shortcut() -> None:
    from voiceprompt.config import PasteConfig, STTConfig

    assert STTConfig(profile="stt_cloud").resolved_chain() == ["groq", "gemini", "local_light"]
    assert STTConfig(profile="stt_cloud_only").resolved_chain() == ["groq", "gemini"]
    assert STTConfig(profile="stt_local_light").resolved_chain() == ["local_light"]
    assert STTConfig(profile="stt_local_light").resolved_local_model() == "base.en"
    assert STTConfig(profile="stt_local_accurate").resolved_chain() == ["local_light"]
    assert STTConfig(profile="stt_local_accurate").resolved_local_model() == "small.en"

    paste = PasteConfig()
    assert paste.get_paste_shortcut("windowsterminal.exe") == "ctrl+shift+v"
    assert paste.get_paste_shortcut("notepad.exe") == "ctrl+v"


def test_groq_whisper_http_error_mapping_and_retry_after_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    import voiceprompt.stt.groq_whisper as groq_mod
    from promptcore.llm.net import ConnectionManager
    from voiceprompt.stt.base import STTAuthError, STTRateLimitError, STTUnavailableError

    monkeypatch.setattr(groq_mod, "get_secret", lambda p: "gsk_test_key_123456" if p == "groq" else None)

    def _run_with_response(resp: httpx.Response) -> None:
        conn_mgr = ConnectionManager(key_getter=lambda _: "gsk_test_key_123456")
        conn_mgr._clients["groq"] = httpx.Client(
            base_url="https://api.groq.com/openai/v1",
            transport=httpx.MockTransport(lambda _req: resp),
        )
        try:
            backend = groq_mod.GroqWhisperBackend(conn_manager=conn_mgr)
            backend.transcribe(b"fLaC0000")
        finally:
            conn_mgr.close_all()

    with pytest.raises(STTAuthError):
        _run_with_response(httpx.Response(401, text="Unauthorized"))

    with pytest.raises(STTRateLimitError) as rl_inf:
        _run_with_response(httpx.Response(429, headers={"retry-after": "inf"}, text="Too Many Requests"))
    assert rl_inf.value.retry_after_s == 60.0

    with pytest.raises(STTRateLimitError) as rl_dur:
        _run_with_response(httpx.Response(429, headers={"x-ratelimit-reset-requests": "14.5s"}, text="Rate limited"))
    assert rl_dur.value.retry_after_s == pytest.approx(14.5)

    with pytest.raises(STTUnavailableError):
        _run_with_response(httpx.Response(503, text="Service Unavailable"))


def test_phase4_gemini_audio_schema_usage_and_http2_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import httpx

    import voiceprompt.stt.gemini_audio as ga_mod

    # 1. _build_gemini_http_client falls back to http2=False when h2 ImportError occurs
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

    # 2. transcribe() captures usageMetadata tokens; transcribe_and_refine(mode=clean_plus_improved)
    #    sends structured {clean, enhanced} schema and sentence_punctuation="never" instruction
    captured_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_payloads.append(body)
        if body.get("generationConfig", {}).get("responseMimeType") == "application/json":
            resp_text = json.dumps(
                {
                    "transcript": "fix auth",
                    "output": {"clean": "fix auth", "enhanced": "Fix authentication middleware"},
                }
            )
        else:
            resp_text = "fix auth"
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": resp_text}]}}],
                "usageMetadata": {"promptTokenCount": 123, "candidatesTokenCount": 45},
            },
        )

    monkeypatch.setattr(ga_mod, "get_secret", lambda _: "AIzaSyTestKey1234567890")
    backend = ga_mod.GeminiAudioBackend()
    backend._client = real_client(
        base_url=ga_mod.GEMINI_API_BASE,
        transport=httpx.MockTransport(_handler),
    )
    try:
        tr = backend.transcribe(b"fLaC0000")
        assert tr.input_tokens == 123
        assert tr.output_tokens == 45

        sc_res = backend.transcribe_and_refine(
            b"fLaC0000",
            mode="clean_plus_improved",
            sentence_punctuation="never",
        )
        assert sc_res.input_tokens == 123 and sc_res.output_tokens == 45
        assert sc_res.transcript == "fix auth"
        assert json.loads(sc_res.output)["clean"] == "fix auth"
        sc_payload = captured_payloads[-1]
        schema = sc_payload["generationConfig"]["responseSchema"]
        assert set(schema["properties"]["output"]["required"]) == {"clean", "enhanced"}
        prompt_text = sc_payload["contents"][0]["parts"][1]["text"]
        assert "trailing sentence-ending punctuation" in prompt_text.lower()
    finally:
        backend.close()


def test_phase4_guards_alignment_mixed_signals_vad_preonset_and_partial_stt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import voiceprompt.main as vp_main
    from voiceprompt.config import AppSettings
    from voiceprompt.stt.base import (
        SegmentInfo,
        STTUnavailableError,
        TranscriptResult,
        WordConfidence,
    )
    from voiceprompt.stt.signals import compute_stt_signals
    from voiceprompt.vad import FRAME_SAMPLES, SAMPLE_RATE, VADProcessor

    # 1. Guards fallback alignment skips dropped leading hallucination word confidences
    tr = TranscriptResult(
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
    guarded = apply_stt_guards(tr)
    assert guarded.text == "you fixed main.py"
    assert [w.word for w in guarded.word_confidences] == ["you", "fixed", "main", ".py"]
    assert all(w.probability >= 0.9 for w in guarded.word_confidences)
    assert guarded.input_tokens == 50 and guarded.output_tokens == 10

    # 2. Mixed Groq + local incremental transcript preserves Groq avg_logprob signals
    mixed = TranscriptResult(
        text="first groq segment second local segment",
        segments=[
            SegmentInfo(text="first groq segment", avg_logprob=-0.95),
            SegmentInfo(text="second local segment", avg_logprob=-0.15),
        ],
        word_confidences=[
            WordConfidence("second", 0.99),
            WordConfidence("local", 0.99),
            WordConfidence("segment", 0.99),
        ],
        backend="local_light",
    )
    sig = compute_stt_signals(mixed, low_confidence_logprob=-0.7)
    assert sig.low_confidence_words >= 3

    # 3. VAD pause compression preserves pre-onset frame right before next speech burst
    vad = VADProcessor(use_silero=False, threshold=0.45, energy_threshold=0.05, max_pause_ms=320, target_pause_ms=192, pad_ms=64)
    speech1 = np.full(FRAME_SAMPLES * 4, 0.25, dtype=np.float32)
    # 20 silence frames (640 ms > max_pause_ms 320 ms) with distinct ramp in the pre-onset frame
    silence = np.zeros(FRAME_SAMPLES * 20, dtype=np.float32)
    pre_onset_marker = 0.005  # Below energy_threshold (0.05) so classified as silence, but uniquely identifiable
    silence[-FRAME_SAMPLES:] = pre_onset_marker
    speech2 = np.full(FRAME_SAMPLES * 4, 0.25, dtype=np.float32)
    trimmed = vad.trim(np.concatenate([speech1, silence, speech2]), sample_rate=SAMPLE_RATE)
    assert np.any(np.isclose(trimmed, pre_onset_marker))

    # 4. Partial incremental transcript survives when final tail STT fails transiently
    notices: list[str] = []
    monkeypatch.setattr(vp_main, "setup_logging", lambda: tmp_path / "vp.log")
    monkeypatch.setattr(vp_main, "load_app_settings", lambda *_a, **_kw: AppSettings())
    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    try:
        orch._notify_user = lambda msg, color="#f59e0b": notices.append(msg)  # type: ignore[method-assign]
        orch.stt_router.transcribe = lambda *_a, **_kw: (_ for _ in ()).throw(
            STTUnavailableError("tail failed", backend="groq")
        )  # type: ignore[method-assign]
        monkeypatch.setattr(vp_main, "inject_text", lambda **_kw: (True, 1.0))

        prior_seg = TranscriptResult(text="check auth.py please", backend="groq", audio_seconds=2.0)
        tail_audio = np.full(SAMPLE_RATE, 0.25, dtype=np.float32)
        res = orch.process_utterance(
            audio=tail_audio,
            mode="clean_only",
            prior_segments=[prior_seg],
            target_hwnd=1,
            target_proc_name="notepad.exe",
            target_local_only=True,
        )
        assert res is not None
        assert "auth.py" in res.output
        assert any("partial transcript" in n.lower() for n in notices)
    finally:
        orch.stop()


def test_secondary_vad_silero_v4_hotkeys_right_ctrl_mouse_x1_and_dynamic_tray(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import sys
    import time
    import types

    import voiceprompt.hotkeys as hk_mod
    import voiceprompt.tray_app as tray_mod
    from voiceprompt.config import HotkeysConfig
    from voiceprompt.vad import FRAME_SAMPLES, SAMPLE_RATE, IncrementalVADTracker, VADProcessor

    # 1. Silero VAD v4 ONNX path (`input`, `h`, `c`, `sr`) works for both VADProcessor and IncrementalVADTracker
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

    # 2. VoiceHotkeyManager `right_ctrl` keyboard PTT + extra-key cancel
    events: list[hk_mod.HotkeyEvent] = []
    monkeypatch.setattr(hk_mod, "PTT_HOLD_DELAY_S", 0.01)
    monkeypatch.setattr(hk_mod, "IS_WINDOWS", False)
    mgr_rctrl = hk_mod.VoiceHotkeyManager(HotkeysConfig(push_to_talk="right_ctrl"), on_trigger=events.append)
    on_press, on_release = mgr_rctrl._make_kb_ptt_handlers("right_ctrl")
    on_press(types.SimpleNamespace(name="ctrl_r"))
    time.sleep(0.04)
    on_release(types.SimpleNamespace(name="ctrl_r"))
    assert [e.action for e in events] == ["ptt_start", "ptt_stop"]

    # 3. VoiceHotkeyManager `mouse_x1` click PTT listener
    mouse_events: list[hk_mod.HotkeyEvent] = []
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
    fake_mouse = types.SimpleNamespace(Listener=_FakeMouseListener)
    fake_pynput.mouse = fake_mouse  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pynput", fake_pynput)

    mgr_mouse = hk_mod.VoiceHotkeyManager(HotkeysConfig(push_to_talk="mouse_x1"), on_trigger=mouse_events.append)
    mgr_mouse._start_ptt_listener()
    assert len(captured_click) == 1
    btn_x1 = types.SimpleNamespace(name="x1")
    captured_click[0](0, 0, btn_x1, True)
    time.sleep(0.04)
    captured_click[0](0, 0, btn_x1, False)
    assert [e.action for e in mouse_events] == ["ptt_start", "ptt_stop"]

    # 4. VoicePrompt TrayApp dynamic shortcut captions reflect config updates
    current_hotkeys = {"mode_1": "ctrl+alt+shift+1", "rerun_last": "ctrl+alt+shift+r"}
    tray = tray_mod.TrayApp(
        get_active_mode=lambda: "clean_only",
        set_active_mode=lambda _m: None,
        get_stt_profile=lambda: "stt_cloud",
        set_stt_profile=lambda _p: None,
        get_last_telemetry=dict,
        get_daily_usage=dict,
        get_privacy_flags=lambda: (True, True, False),
        toggle_allow_cloud_audio=lambda: None,
        toggle_allow_cloud_text=lambda: None,
        toggle_exclude_training=lambda: None,
        is_paused=lambda: False,
        toggle_pause=lambda: None,
        on_rerun_last=lambda: None,
        on_reload=lambda: None,
        on_quit=lambda: None,
        config_path=tmp_path / "config.yaml",
        vocab_path=tmp_path / "vocabulary.txt",
        log_path=tmp_path / "voiceprompt.log",
        get_hotkeys=lambda: dict(current_hotkeys),
    )
    assert tray._menu_caption("Mode 1: Clean Only", "mode_1", "ctrl+alt+shift+1") == "Mode 1: Clean Only (Ctrl+Alt+Shift+1)"
    current_hotkeys["rerun_last"] = "ctrl+alt+f8"
    assert tray._menu_caption("Re-run Last Transcript", "rerun_last", "ctrl+alt+shift+r") == "Re-run Last Transcript (Ctrl+Alt+F8)"
    tray.stop()






