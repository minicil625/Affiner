"""
Unit tests for Affiner audio pipeline, Silero/energy VAD, STT hallucination guards,
confidence-aware `FastPathSignals`, `STTRouter` failover/cooldowns/privacy gates,
Push-to-Talk state machine, and unified orchestrator recording isolation.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from affiner.audio_recorder import AudioRecorder
from affiner.config import (
    AppSettings,
    HotkeysConfig,
    RecordingConfig,
    load_app_settings,
    save_state_field,
)
from affiner.hotkeys import AffinerHotkeyManager, HotkeyEvent
from affiner.stt.base import (
    SegmentInfo,
    STTRateLimitError,
    STTUnavailableError,
    TranscriptResult,
    WordConfidence,
    build_vocab_prompt,
)
from affiner.stt.guards import apply_stt_guards
from affiner.stt.router import STTRouter
from affiner.stt.signals import compute_stt_signals
from affiner.vad import SAMPLE_RATE, VADProcessor, encode_flac
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.rules.pipeline import RulePipeline


class _FakeSTTBackend:
    def __init__(
        self,
        name: str,
        result: TranscriptResult | Exception,
        is_healthy: bool = True,
    ) -> None:
        self.name = name
        self._result = result
        self._healthy = is_healthy
        self.calls: int = 0

    def healthy(self) -> bool:
        return self._healthy

    def transcribe(
        self,
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        sample_rate: int = SAMPLE_RATE,
    ) -> TranscriptResult:
        self.calls += 1
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _make_speech_plus_silence_audio() -> np.ndarray:
    """Create 0.5s silence + 0.6s tone + 1.0s pause + 0.6s tone + 0.5s silence at 16 kHz."""
    sil_half = np.zeros(int(0.5 * SAMPLE_RATE), dtype=np.float32)
    sil_one = np.zeros(int(1.0 * SAMPLE_RATE), dtype=np.float32)
    t = np.linspace(0.0, 0.6, int(0.6 * SAMPLE_RATE), endpoint=False, dtype=np.float32)
    speech = (0.25 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.float32)
    return np.concatenate([sil_half, speech, sil_one, speech, sil_half])


def test_vad_rejects_silence_and_trims_long_pauses() -> None:
    vad = VADProcessor(use_silero=False)
    pure_silence = np.zeros(SAMPLE_RATE * 2, dtype=np.float32)
    assert vad.has_speech(pure_silence) is False
    assert vad.trim(pure_silence).size == 0

    clip = _make_speech_plus_silence_audio()
    assert vad.has_speech(clip) is True
    trimmed = vad.trim(clip)
    assert 0 < trimmed.size < clip.size
    flac_bytes = encode_flac(trimmed)
    assert len(flac_bytes) > 64


def test_audio_recorder_preroll_and_min_duration_filter() -> None:
    rec = AudioRecorder(
        config=RecordingConfig(pre_roll_ms=128, post_roll_ms=0, max_seconds=10, min_seconds=0.3)
    )
    block = np.ones(512, dtype=np.float32) * 0.1

    for _ in range(6):
        rec.feed_block(block)

    rec.start()
    for _ in range(12):
        rec.feed_block(block)

    audio = rec.stop(apply_post_roll=False)
    assert audio.size == 16 * 512

    rec.start()
    rec.feed_block(block)
    short_audio = rec.stop(apply_post_roll=False)
    assert short_audio.size == 0


def test_stt_guards_filter_no_speech_low_logprob_and_blacklist() -> None:
    raw = TranscriptResult(
        text="Thank you for watching. Open app.py now.",
        segments=[
            SegmentInfo(text="Thank you for watching.", start=0.0, end=1.0, avg_logprob=-0.2, no_speech_prob=0.1),
            SegmentInfo(text="Noise segment", start=1.0, end=2.0, avg_logprob=-0.3, no_speech_prob=0.85),
            SegmentInfo(text="Garbage mumble", start=2.0, end=3.0, avg_logprob=-1.4, no_speech_prob=0.1),
            SegmentInfo(
                text="Open app.py in the editor in the editor in the editor",
                start=3.0,
                end=5.0,
                avg_logprob=-0.2,
                no_speech_prob=0.05,
            ),
        ],
        backend="groq",
        audio_seconds=5.0,
    )
    guarded = apply_stt_guards(raw)
    assert guarded.text == "Open app.py in the editor"
    assert len(guarded.segments) == 1


def test_compute_stt_signals_flags_low_confidence_and_misheard_terms() -> None:
    low_logprob_res = TranscriptResult(
        text="please configure fast a p i with post gress",
        segments=[SegmentInfo(text="please configure fast a p i with post gress", avg_logprob=-0.85)],
        backend="groq",
    )
    sig = compute_stt_signals(low_logprob_res, low_confidence_logprob=-0.7)
    assert sig.low_confidence_words > 0
    assert sig.can_take_fast_path(strictness="balanced") is False

    low_word_prob_res = TranscriptResult(
        text="open main.py and run tests",
        word_confidences=[
            WordConfidence("open", 0.99),
            WordConfidence("main.py", 0.45),
            WordConfidence("and", 0.98),
        ],
        backend="local_light",
    )
    sig2 = compute_stt_signals(low_word_prob_res)
    assert sig2.low_confidence_words == 1


def test_stt_router_429_cooldown_and_failover() -> None:
    settings = AppSettings()
    limiter = RateLimiter()
    b_groq = _FakeSTTBackend(
        "groq",
        STTRateLimitError("429 rate limit", backend="groq", retry_after_s=45.0),
    )
    b_gemini = _FakeSTTBackend(
        "gemini",
        TranscriptResult(text="Open app.py and fix the bug.", backend="gemini", model="gemini-2.5-flash-lite"),
    )
    notices: list[str] = []
    router = STTRouter(
        settings=settings,
        rate_limiter=limiter,
        backends={"groq": b_groq, "gemini": b_gemini},
        on_notice=notices.append,
    )

    clip = np.ones(16000, dtype=np.float32) * 0.1
    res = router.transcribe(clip)
    assert res.backend == "gemini"
    assert res.text == "Open app.py and fix the bug."
    assert b_groq.calls == 1
    assert b_gemini.calls == 1
    assert any("backup STT" in n for n in notices)

    res2 = router.transcribe(clip)
    assert res2.backend == "gemini"
    assert b_groq.calls == 1
    assert b_gemini.calls == 2


def test_stt_router_privacy_gate_forces_local_and_never_uploads() -> None:
    settings = AppSettings()
    settings.stt.allow_cloud_audio = False
    limiter = RateLimiter()

    b_groq = _FakeSTTBackend("groq", TranscriptResult(text="cloud transcript", backend="groq"))
    b_local = _FakeSTTBackend("local_light", TranscriptResult(text="local transcript", backend="local_light"))
    router = STTRouter(
        settings=settings,
        rate_limiter=limiter,
        backends={"groq": b_groq, "local_light": b_local},
    )

    res = router.transcribe(np.ones(8000, dtype=np.float32))
    assert res.backend == "local_light"
    assert res.text == "local transcript"
    assert b_groq.calls == 0
    assert b_local.calls == 1

    b_local_uninstalled = _FakeSTTBackend("local_light", TranscriptResult(text=""), is_healthy=False)
    notices: list[str] = []
    router_no_local = STTRouter(
        settings=settings,
        rate_limiter=limiter,
        backends={"groq": b_groq, "local_light": b_local_uninstalled},
        on_notice=notices.append,
    )
    with pytest.raises(STTUnavailableError, match="Local STT required"):
        router_no_local.transcribe(np.ones(8000, dtype=np.float32))
    assert b_groq.calls == 0
    assert "Local STT required" in notices


def test_transcript_rule_pipeline_cases() -> None:
    pipeline = RulePipeline(input_type="transcript")
    r1 = pipeline.run("um open app dot py and uh fix the bug")
    assert r1.text == "Open app.py and fix the bug."

    r2 = pipeline.run("git checkout dash b feature slash login")
    assert r2.text == "`git checkout -b feature/login`"

    r3 = pipeline.run("use sqlite wait actually postgres")
    assert r3.text == "Use PostgreSQL."

    r4 = pipeline.run("the the function returns none")
    assert r4.text == "The function returns None."

    hints = pipeline.vocab.hints("we use fast api and post gress with cube control")
    assert "FastAPI" in hints
    assert "PostgreSQL" in hints
    assert "kubectl" in hints


def test_ptt_cancel_on_extra_key_and_save_state_leaves_config_untouched(tmp_path: Path) -> None:
    events: list[HotkeyEvent] = []
    mgr = AffinerHotkeyManager(HotkeysConfig(), on_trigger=events.append)
    mgr.handle_ptt_combo_state(combo_active=True, extra_key_pressed=False)
    mgr.handle_ptt_combo_state(combo_active=True, extra_key_pressed=True)
    mgr.handle_ptt_combo_state(combo_active=False, extra_key_pressed=False)
    assert events == []

    original_yaml = "# Top comment\nstt:\n  # Keep this comment\n  profile: stt_cloud\n  allow_cloud_audio: true\n"
    cfg_file = tmp_path / "config.yaml"
    state_file = tmp_path / "state.json"
    cfg_file.write_text(original_yaml, encoding="utf-8")
    assert save_state_field(state_file, "stt", "allow_cloud_audio", False) is True
    assert cfg_file.read_text(encoding="utf-8") == original_yaml
    loaded = load_app_settings(cfg_file, state_path=state_file)
    assert loaded.stt.allow_cloud_audio is False
    assert loaded.stt.profile == "stt_cloud"

    prompt_str = build_vocab_prompt(["FastAPI", "PostgreSQL", "kubectl"], context_tail="previous sentence words")
    assert "previous sentence words" in prompt_str
    assert "FastAPI" in prompt_str


def test_affiner_main_import_and_groq_whisper_multipart_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    import affiner.main as af_main
    import affiner.stt.groq_whisper as groq_mod
    from promptcore.llm.net import ConnectionManager

    assert hasattr(af_main, "AffinerOrchestrator")
    assert hasattr(af_main, "setup_logging")

    seen_content_types: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        seen_content_types.append(request.headers.get("content-type", ""))
        return httpx.Response(
            200,
            json={
                "text": "Open app.py",
                "duration": 1.2,
                "segments": [
                    {"text": "Open app.py", "start": 0.0, "end": 1.2, "avg_logprob": -0.1, "no_speech_prob": 0.01}
                ],
            },
        )

    conn_mgr = ConnectionManager(key_getter=lambda _: "gsk_test_key_123456")
    mock_client = httpx.Client(
        base_url="https://api.groq.com/openai/v1",
        headers={"Accept": "application/json"},
        transport=httpx.MockTransport(_mock_handler),
    )
    conn_mgr._clients["groq"] = mock_client
    conn_mgr._client_urls["groq"] = "https://api.groq.com/openai/v1"
    monkeypatch.setattr(groq_mod, "get_secret", lambda p: "gsk_test_key_123456" if p == "groq" else None)

    try:
        backend = groq_mod.GroqWhisperBackend(conn_manager=conn_mgr)
        res = backend.transcribe(b"fLaC0000")
        assert res.text == "Open app.py"
        assert seen_content_types and seen_content_types[0].startswith("multipart/form-data; boundary=")
        assert conn_mgr.is_idle("groq") is False
    finally:
        conn_mgr.close_all()


def test_local_profile_blocks_cloud_and_tracks_groq_stt_separately() -> None:
    local_settings = AppSettings()
    local_settings.stt.profile = "stt_local_light"
    local_settings.stt.allow_cloud_audio = True
    b_groq = _FakeSTTBackend("groq", TranscriptResult(text="cloud leak", backend="groq"))
    b_local_down = _FakeSTTBackend("local_light", TranscriptResult(text=""), is_healthy=False)
    router_local = STTRouter(
        settings=local_settings,
        rate_limiter=RateLimiter(),
        backends={"groq": b_groq, "local_light": b_local_down},
    )
    with pytest.raises(STTUnavailableError, match="Local STT required"):
        router_local.transcribe(np.ones(8000, dtype=np.float32))
    assert b_groq.calls == 0

    cloud_settings = AppSettings()
    limiter = RateLimiter()
    b_groq_hdrs = _FakeSTTBackend(
        "groq",
        TranscriptResult(
            text="Hello world",
            backend="groq",
            model="whisper-large-v3-turbo",
            headers={"x-ratelimit-remaining-requests": "500"},
        ),
    )
    router_cloud = STTRouter(
        settings=cloud_settings,
        rate_limiter=limiter,
        backends={"groq": b_groq_hdrs},
    )
    res = router_cloud.transcribe(np.ones(8000, dtype=np.float32))
    assert res.text == "Hello world"
    summary = limiter.get_daily_summary()
    assert summary["groq_stt"]["requests"] == 1
    assert "groq" not in summary


def test_gemini_audio_uses_header_auth_and_detects_wav_mime(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import httpx

    import affiner.stt.gemini_audio as gem_mod

    captured: dict[str, object] = {}

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key_header"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Open config.yaml"}]}}]},
        )

    monkeypatch.setattr(gem_mod, "get_secret", lambda p: "AIzaSecretTestKey1234567890" if p == "gemini" else None)
    client = httpx.Client(
        base_url=gem_mod.GEMINI_API_BASE,
        transport=httpx.MockTransport(_mock_gemini),
    )
    backend = gem_mod.GeminiAudioBackend(http_client=client)
    try:
        res = backend.transcribe(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        assert res.text == "Open config.yaml"
        assert "key=" not in str(captured["url"])
        assert captured["api_key_header"] == "AIzaSecretTestKey1234567890"
        inline_data = captured["body"]["contents"][0]["parts"][0]["inlineData"]  # type: ignore[index]
        assert inline_data["mimeType"] == "audio/wav"
    finally:
        backend.close()


def test_vad_direct_onnx_v5_pure_numpy_and_trim_if_speech() -> None:
    class _FakeOrtInput:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeOrtSession:
        def __init__(self) -> None:
            self.calls = 0

        def get_inputs(self) -> list[_FakeOrtInput]:
            return [_FakeOrtInput("input"), _FakeOrtInput("state"), _FakeOrtInput("sr")]

        def run(self, _outputs: object, feed: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
            self.calls += 1
            assert isinstance(feed["input"], np.ndarray)
            assert feed["input"].shape == (1, 576)
            assert feed["state"].shape == (2, 1, 128)
            rms = float(np.sqrt(np.mean(np.square(feed["input"]))))
            prob = np.array([[0.92 if rms > 0.05 else 0.02]], dtype=np.float32)
            return prob, feed["state"]

    vad = VADProcessor(use_silero=True)
    fake_session = _FakeOrtSession()
    vad._ort_session = fake_session
    vad._ort_input_names = {"input", "state", "sr"}

    silence = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
    t = np.linspace(0.0, 0.5, SAMPLE_RATE // 2, endpoint=False, dtype=np.float32)
    speech = (0.25 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
    clip = np.concatenate([silence, speech, silence])

    has_sp, trimmed = vad.trim_if_speech(clip)
    assert has_sp is True
    assert trimmed.size > 0
    assert trimmed.size < clip.size
    expected_frames = int(np.ceil(clip.size / 512))
    assert fake_session.calls == expected_frames


def test_audio_recorder_preserves_short_tail_after_incremental_prefix_pop() -> None:
    cfg = RecordingConfig(min_seconds=0.5, post_roll_ms=0)
    rec = AudioRecorder(config=cfg)

    rec._recording = True
    rec.feed_block(np.ones(1600, dtype=np.float32) * 0.1)
    short_out = rec.stop(apply_post_roll=False)
    assert short_out.size == 0

    rec._recording = True
    rec.feed_block(np.ones(16000, dtype=np.float32) * 0.1)
    prefix = rec.pop_prefix_samples(14400)
    assert prefix.size == 14400
    tail = rec.stop(apply_post_roll=False)
    assert tail.size == 1600


def test_hotkey_manager_pause_while_ptt_held_cancels_cleanly() -> None:
    events: list[HotkeyEvent] = []
    mgr = AffinerHotkeyManager(HotkeysConfig(), on_trigger=events.append)

    with mgr._lock:
        mgr._ptt_combo_down = True
        mgr._ptt_recording_started = True

    mgr.set_paused(True)
    assert any(e.action == "ptt_cancel" for e in events)
    assert mgr._ptt_combo_down is False
    assert mgr._ptt_recording_started is False


def test_local_whisper_backend_configure_invalidates_cached_model() -> None:
    from affiner.stt.local_light import LocalWhisperBackend

    backend = LocalWhisperBackend(model_name="base.en", device="cpu")
    backend._model = object()
    backend._loaded_key = ("base.en", "cpu")

    backend.configure("base.en", "cpu")
    assert backend._model is not None

    backend.configure("small.en", "cpu")
    assert backend._model is None
    assert backend._loaded_key is None
    assert backend.model_name == "small.en"


def test_incremental_stt_failed_chunk_is_retried_in_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.main as af_main

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    orch.settings.privacy.allow_cloud_text = False
    orch.voice_engine.settings = orch.settings

    transcribed_calls: list[int] = []

    def _fake_transcribe(
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        force_local: bool = False,
        sample_rate: int = SAMPLE_RATE,
    ) -> TranscriptResult:
        idx = len(transcribed_calls)
        transcribed_calls.append(idx)
        return TranscriptResult(
            text="second recovered chunk" if idx == 0 else "third trailing chunk",
            backend="groq",
            model="whisper-large-v3-turbo",
            ms=12.0,
            audio_seconds=1.0,
        )

    pasted: list[str] = []
    monkeypatch.setattr(orch.stt_router, "transcribe", _fake_transcribe)
    monkeypatch.setattr(
        af_main,
        "inject_text",
        lambda **kwargs: (pasted.append(kwargs["text"]) or True, 2.0),
    )

    t = np.linspace(0.0, 0.5, SAMPLE_RATE // 2, endpoint=False, dtype=np.float32)
    speech = (0.25 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.float32)
    prior_items = [
        af_main.IncrementalSegment(
            transcript=TranscriptResult(
                text="first chunk", backend="groq", model="whisper-large-v3-turbo", audio_seconds=1.0
            )
        ),
        af_main.IncrementalSegment(failed_audio=speech),
    ]

    res = orch.process_utterance(
        audio=speech,
        mode="clean_only",
        prior_segments=prior_items,
        target_hwnd=100,
        target_proc_name="notepad.exe",
        target_local_only=False,
    )
    assert res is not None
    assert len(transcribed_calls) == 2
    assert pasted and pasted[0] == "First chunk second recovered chunk third trailing chunk."
    orch.stop()


def test_audio_recorder_require_stream_and_ptt_mask_key_on_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.hotkeys as af_hotkeys

    rec = AudioRecorder(config=RecordingConfig(post_roll_ms=0))
    monkeypatch.setattr(rec, "ensure_stream", lambda: False)
    assert rec.start(require_stream=True) is False
    assert rec.is_recording is False

    mask_calls: list[str] = []
    events: list[af_hotkeys.HotkeyEvent] = []
    monkeypatch.setattr(af_hotkeys, "send_start_menu_mask_key", lambda: mask_calls.append("mask"))

    mgr = AffinerHotkeyManager(HotkeysConfig(push_to_talk="ctrl+win"), on_trigger=events.append)
    with mgr._lock:
        mgr._ptt_combo_down = True
    mgr._on_ptt_hold_confirmed()
    assert mask_calls == ["mask"]
    assert [e.action for e in events] == ["ptt_start"]

    mgr.handle_ptt_combo_state(combo_active=False, extra_key_pressed=False)
    assert mask_calls == ["mask"]
    assert [e.action for e in events] == ["ptt_start", "ptt_stop"]


def test_orchestrator_utterance_job_captures_window_snapshot_and_ignores_while_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.main as af_main

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    orch.settings.stt.incremental = False
    orch.settings.privacy.allow_cloud_text = False
    orch.voice_engine.settings = orch.settings

    monkeypatch.setattr(
        orch.recorder, "start", lambda require_stream=True: setattr(orch.recorder, "_recording", True) or True
    )
    monkeypatch.setattr(orch.stt_router, "prewarm", lambda force_local=False: None)
    monkeypatch.setattr(orch.voice_engine, "prewarm", lambda mode: None)

    clip1 = np.ones(8000, dtype=np.float32) * 0.1
    monkeypatch.setattr(
        orch.recorder,
        "stop",
        lambda apply_post_roll=True: setattr(orch.recorder, "_recording", False) or clip1,
    )

    monkeypatch.setattr(af_main, "get_foreground_window_info", lambda: (101, "KeePassXC.exe", False))
    orch.start_recording_session(mode_override="clean_only")
    orch.stop_recording_session(cancel=False)

    # While job 1 is still pending in the queue, a second recording session is ignored cleanly
    monkeypatch.setattr(af_main, "get_foreground_window_info", lambda: (202, "Code.exe", False))
    orch.start_recording_session(mode_override="structured_json")
    assert orch.recorder.is_recording is False
    assert orch._work_queue.qsize() == 1

    job1 = orch._work_queue.get_nowait()
    assert job1.kind == "utterance"
    assert job1.target_hwnd == 101
    assert job1.target_proc_name == "KeePassXC.exe"
    assert job1.target_local_only is True
    assert job1.mode == "clean_only"
    assert job1.audio is not None and np.allclose(job1.audio, clip1)

    orch.stop()


def test_voice_toggle_disables_ptt_and_voice_shortcuts(tmp_path: Path) -> None:
    import affiner.main as af_main

    mgr = AffinerHotkeyManager(HotkeysConfig(), on_trigger=lambda _e: None, voice_enabled=True)
    assert {e[1] for e in mgr._action_table()} >= {"refine_selection", "toggle_record", "rerun_last"}

    mgr.reload(HotkeysConfig(), voice_enabled=False)
    actions = {e[1] for e in mgr._action_table()}
    assert "refine_selection" in actions
    assert "toggle_record" not in actions
    assert "rerun_last" not in actions

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    try:
        assert orch.settings.voice.enabled is True
        orch.toggle_voice_enabled()
        assert orch.settings.voice.enabled is False
        assert orch.hotkeys.voice_enabled is False
    finally:
        orch.stop()
