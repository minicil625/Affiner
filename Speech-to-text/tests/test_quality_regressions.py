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

