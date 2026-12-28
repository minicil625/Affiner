"""
Unit tests for VoicePrompt AI audio pipeline, Silero/energy VAD, STT hallucination guards,
confidence-aware `FastPathSignals`, `STTRouter` failover/cooldowns/privacy gates,
Push-to-Talk state machine, and chaos/hardening recovery (Tasks 1.1–1.6, 2.3, 6.1, 6.2).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from promptcore.llm.rate_limiter import RateLimiter
from promptcore.rules.pipeline import RulePipeline
from voiceprompt.audio_recorder import AudioRecorder
from voiceprompt.config import AppSettings, HotkeysConfig, RecordingConfig, save_config_field
from voiceprompt.hotkeys import VoiceHotkeyManager
from voiceprompt.stt.base import (
    SegmentInfo,
    STTRateLimitError,
    STTUnavailableError,
    TranscriptResult,
    WordConfidence,
    build_vocab_prompt,
)
from voiceprompt.stt.guards import apply_stt_guards
from voiceprompt.stt.router import STTRouter
from voiceprompt.stt.signals import compute_stt_signals
from voiceprompt.vad import SAMPLE_RATE, VADProcessor, encode_flac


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
    # Original is 3.2s; trimming 1.0s leading/trailing silence and shortening 1.0s pause -> ~1.6s
    assert 0 < trimmed.size < clip.size
    flac_bytes = encode_flac(trimmed)
    assert len(flac_bytes) > 64


def test_audio_recorder_preroll_and_min_duration_filter() -> None:
    rec = AudioRecorder(
        config=RecordingConfig(pre_roll_ms=128, post_roll_ms=0, max_seconds=10, min_seconds=0.3)
    )
    block = np.ones(512, dtype=np.float32) * 0.1

    # Feed 6 blocks into pre-roll ring buffer (maxlen = 4 blocks for 128 ms)
    for _ in range(6):
        rec.feed_block(block)

    rec.start()
    # Feed 12 blocks during active recording (total = 4 pre-roll + 12 active = 16 blocks = 0.512s)
    for _ in range(12):
        rec.feed_block(block)

    audio = rec.stop(apply_post_roll=False)
    assert audio.size == 16 * 512

    # Very short tap (< 0.3s) is discarded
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
            SegmentInfo(text="Open app.py in the editor in the editor in the editor", start=3.0, end=5.0, avg_logprob=-0.2, no_speech_prob=0.05),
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


def test_stt_router_429_cooldown_and_failover(tmp_path: Path) -> None:
    settings = AppSettings()
    limiter = RateLimiter(usage_file=tmp_path / "usage.json")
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

    # Next call skips groq immediately because it is in 429 cooldown
    res2 = router.transcribe(clip)
    assert res2.backend == "gemini"
    assert b_groq.calls == 1
    assert b_gemini.calls == 2


def test_stt_router_privacy_gate_forces_local_and_never_uploads(tmp_path: Path) -> None:
    settings = AppSettings()
    settings.stt.allow_cloud_audio = False
    limiter = RateLimiter(usage_file=tmp_path / "usage.json")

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

    # When local STT is not installed and cloud audio is blocked, raises STTUnavailableError ("Local STT required")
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

    # Fuzzy vocabulary hints catch phonetic mis-hearings
    hints = pipeline.vocab.hints("we use fast api and post gress with cube control")
    assert "FastAPI" in hints
    assert "PostgreSQL" in hints
    assert "kubectl" in hints


def test_ptt_cancel_on_extra_key_and_save_config_preserves_comments(tmp_path: Path) -> None:
    events = []
    mgr = VoiceHotkeyManager(HotkeysConfig(), on_trigger=events.append)
    # Press Ctrl+Win, then immediately press 'd' (Ctrl+Win+D virtual desktop switch) before 120ms expires
    mgr.handle_ptt_combo_state(combo_active=True, extra_key_pressed=False)
    mgr.handle_ptt_combo_state(combo_active=True, extra_key_pressed=True)
    mgr.handle_ptt_combo_state(combo_active=False, extra_key_pressed=False)
    assert events == []

    # Verify save_config_field preserves YAML comments
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "# Top comment\nstt:\n  # Keep this comment\n  profile: stt_cloud\n  allow_cloud_audio: true\n",
        encoding="utf-8",
    )
    assert save_config_field(cfg_file, "stt", "allow_cloud_audio", False) is True
    updated = cfg_file.read_text(encoding="utf-8")
    assert "# Top comment" in updated
    assert "# Keep this comment" in updated
    assert "allow_cloud_audio: false" in updated

    prompt_str = build_vocab_prompt(["FastAPI", "PostgreSQL", "kubectl"], context_tail="previous sentence words")
    assert "previous sentence words" in prompt_str
    assert "FastAPI" in prompt_str


def test_voiceprompt_main_import_and_groq_whisper_multipart_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    import voiceprompt.main as vp_main
    import voiceprompt.stt.groq_whisper as groq_mod
    from promptcore.llm.net import ConnectionManager

    assert hasattr(vp_main, "VoicePromptOrchestrator")
    assert hasattr(vp_main, "check_clean_guard")

    seen_content_types: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        seen_content_types.append(request.headers.get("content-type", ""))
        return httpx.Response(
            200,
            json={
                "text": "Open app.py",
                "duration": 1.2,
                "segments": [{"text": "Open app.py", "start": 0.0, "end": 1.2, "avg_logprob": -0.1, "no_speech_prob": 0.01}],
            },
        )

    conn_mgr = ConnectionManager(key_getter=lambda _: "gsk_test_key_123456")
    # Inject a client built with ConnectionManager's exact default headers (no Content-Type) + MockTransport
    mock_client = httpx.Client(
        base_url="https://api.groq.com/openai/v1",
        headers={"Accept": "application/json"},
        transport=httpx.MockTransport(_mock_handler),
    )
    conn_mgr._clients["groq"] = mock_client
    monkeypatch.setattr(groq_mod, "get_secret", lambda p: "gsk_test_key_123456" if p == "groq" else None)

    try:
        backend = groq_mod.GroqWhisperBackend(conn_manager=conn_mgr)
        res = backend.transcribe(b"fLaC0000")
        assert res.text == "Open app.py"
        assert seen_content_types and seen_content_types[0].startswith("multipart/form-data; boundary=")
        assert conn_mgr.is_idle("groq") is False
    finally:
        conn_mgr.close_all()


def test_local_profile_blocks_cloud_and_groq_stt_does_not_clobber_llm_quota(tmp_path: Path) -> None:
    # 1. Local profile must never silently upload audio to cloud even if allow_cloud_audio=True
    local_settings = AppSettings()
    local_settings.stt.profile = "stt_local_light"
    local_settings.stt.allow_cloud_audio = True
    b_groq = _FakeSTTBackend("groq", TranscriptResult(text="cloud leak", backend="groq"))
    b_local_down = _FakeSTTBackend("local_light", TranscriptResult(text=""), is_healthy=False)
    router_local = STTRouter(
        settings=local_settings,
        rate_limiter=RateLimiter(usage_file=tmp_path / "usage_local.json"),
        backends={"groq": b_groq, "local_light": b_local_down},
    )
    with pytest.raises(STTUnavailableError, match="Local STT required"):
        router_local.transcribe(np.ones(8000, dtype=np.float32))
    assert b_groq.calls == 0

    # 2. Groq Whisper low remaining-requests header must not lock out Groq LLM (14,400 RPD bucket)
    cloud_settings = AppSettings()
    limiter = RateLimiter(
        limits_by_provider={name: p.limits for name, p in cloud_settings.providers.items()},
        usage_file=tmp_path / "usage_cloud.json",
    )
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
    # Groq LLM still has full capacity because Whisper headers did not pollute the "groq" LLM bucket
    assert limiter.has_capacity("groq", estimated_tokens=250) is True


def test_gemini_audio_uses_header_auth_and_detects_wav_mime(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    import voiceprompt.stt.gemini_audio as gem_mod

    captured: dict[str, object] = {}

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key_header"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Open config.yaml"}]}}]},
        )

    import json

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
    # Computed in a single VAD pass (not twice)
    expected_frames = int(np.ceil(clip.size / 512))
    assert fake_session.calls == expected_frames


def test_audio_recorder_preserves_short_tail_after_incremental_prefix_pop() -> None:
    from voiceprompt.audio_recorder import AudioRecorder
    from voiceprompt.config import RecordingConfig

    cfg = RecordingConfig(min_seconds=0.5, post_roll_ms=0)
    rec = AudioRecorder(config=cfg)

    # 1. Standalone short clip (< 0.5s) is discarded
    rec._recording = True
    rec.feed_block(np.ones(1600, dtype=np.float32) * 0.1)  # 0.1s
    short_out = rec.stop(apply_post_roll=False)
    assert short_out.size == 0

    # 2. After an incremental prefix is popped, a short 0.1s final tail is preserved
    rec._recording = True
    rec.feed_block(np.ones(16000, dtype=np.float32) * 0.1)  # 1.0s
    prefix = rec.pop_prefix_samples(14400)  # pop 0.9s, leaving 0.1s tail
    assert prefix.size == 14400
    tail = rec.stop(apply_post_roll=False)
    assert tail.size == 1600


def test_voice_hotkey_manager_pause_while_ptt_held_cancels_cleanly() -> None:
    from voiceprompt.config import HotkeysConfig
    from voiceprompt.hotkeys import HotkeyEvent, VoiceHotkeyManager

    events: list[HotkeyEvent] = []
    mgr = VoiceHotkeyManager(HotkeysConfig(), on_trigger=events.append)

    with mgr._lock:
        mgr._ptt_combo_down = True
        mgr._ptt_recording_started = True

    mgr.set_paused(True)
    assert any(e.action == "ptt_cancel" for e in events)
    assert mgr._ptt_combo_down is False
    assert mgr._ptt_recording_started is False


def test_local_whisper_backend_configure_invalidates_cached_model() -> None:
    from voiceprompt.stt.local_light import LocalWhisperBackend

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
    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    orch.settings.privacy.allow_cloud_text = False
    orch.engine.settings = orch.settings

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
        vp_main,
        "inject_text",
        lambda **kwargs: (pasted.append(kwargs["text"]) or True, 2.0),
    )

    t = np.linspace(0.0, 0.5, SAMPLE_RATE // 2, endpoint=False, dtype=np.float32)
    speech = (0.25 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.float32)
    prior_items = [
        vp_main.IncrementalSegment(
            transcript=TranscriptResult(text="first chunk", backend="groq", model="whisper-large-v3-turbo", audio_seconds=1.0)
        ),
        vp_main.IncrementalSegment(failed_audio=speech),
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


def test_single_call_gemini_mode3_accepts_windows_paths_and_quotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import voiceprompt.main as vp_main
    from voiceprompt.stt.base import SingleCallResult
    from voiceprompt.stt.gemini_audio import GeminiAudioBackend

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    gem = orch.stt_router.backends["gemini"]
    assert isinstance(gem, GeminiAudioBackend)

    monkeypatch.setattr(orch.stt_router, "is_provider_available", lambda name: name == "gemini")
    monkeypatch.setattr(orch.engine.router.rate_limiter, "has_capacity", lambda *a, **k: True)
    monkeypatch.setattr(orch.engine.router.rate_limiter, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(
        gem,
        "transcribe_and_refine",
        lambda *a, **k: SingleCallResult(
            transcript=r'Inspect C:\Users\Ben\app.py and check "status" field',
            output=json.dumps(
                {
                    "goal": r'Inspect C:\Users\Ben\app.py and verify the "status" field.',
                    "context": {"path": r"C:\Users\Ben\app.py"},
                    "requirements": [r'Check "status" in C:\Users\Ben\app.py'],
                    "constraints": {},
                    "steps": ["Open file", "Inspect field"],
                    "expected_output": "Verification summary",
                }
            ),
            backend="gemini",
            model="gemini-2.5-flash-lite",
            ms=80.0,
        ),
    )

    clip = np.ones(SAMPLE_RATE, dtype=np.float32) * 0.2
    pair = orch._try_single_call_gemini(clip, "structured_json")
    assert pair is not None
    _tr, proc_res = pair
    assert proc_res.path == "llm"
    assert r"C:\\Users\\Ben\\app.py" in proc_res.output
    orch.stop()


def test_audio_recorder_require_stream_and_ptt_mask_key_on_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import voiceprompt.hotkeys as vp_hotkeys

    rec = AudioRecorder(config=RecordingConfig(post_roll_ms=0))
    monkeypatch.setattr(rec, "ensure_stream", lambda: False)
    assert rec.start(require_stream=True) is False
    assert rec.is_recording is False

    mask_calls: list[str] = []
    events: list[vp_hotkeys.HotkeyEvent] = []
    monkeypatch.setattr(vp_hotkeys, "send_start_menu_mask_key", lambda: mask_calls.append("mask"))

    mgr = VoiceHotkeyManager(HotkeysConfig(push_to_talk="ctrl+win"), on_trigger=events.append)
    with mgr._lock:
        mgr._ptt_combo_down = True
    mgr._on_ptt_hold_confirmed()
    # Mask key is injected on ptt_start while Win is still held down
    assert mask_calls == ["mask"]
    assert [e.action for e in events] == ["ptt_start"]

    mgr.handle_ptt_combo_state(combo_active=False, extra_key_pressed=False)
    assert mask_calls == ["mask"]
    assert [e.action for e in events] == ["ptt_start", "ptt_stop"]


def test_stt_router_registers_dedicated_groq_stt_limits(tmp_path: Path) -> None:
    from voiceprompt.stt.router import GROQ_STT_LIMITS

    settings = AppSettings()
    limiter = RateLimiter(
        limits_by_provider={name: p.limits for name, p in settings.providers.items()},
        usage_file=tmp_path / "usage.json",
    )
    router = STTRouter(settings=settings, rate_limiter=limiter, backends={})
    assert router.rate_limiter.limits["groq_stt"] == GROQ_STT_LIMITS
    assert router.rate_limiter.limits["groq_stt"].rpm == 20
    assert router.rate_limiter.limits["groq_stt"].rpd == 2000

    new_settings = AppSettings()
    new_settings.routing.quota_safety_margin = 0.15
    router.update_settings(new_settings)
    assert router.rate_limiter.safety_margin == 0.15
    assert router.rate_limiter.limits["groq_stt"] == GROQ_STT_LIMITS


def test_gemini_audio_transcribe_and_refine_http_json_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import httpx

    import voiceprompt.stt.gemini_audio as gem_mod

    captured: dict[str, object] = {}

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key_header"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        response_payload = json.dumps(
            {
                "transcript": "um fix app dot py with fastapi",
                "output": "Fix app.py with FastAPI.",
            }
        )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": response_payload}]}}]},
        )

    monkeypatch.setattr(gem_mod, "get_secret", lambda p: "AIzaSingleCallTestKey987654" if p == "gemini" else None)
    client = httpx.Client(
        base_url=gem_mod.GEMINI_API_BASE,
        transport=httpx.MockTransport(_mock_gemini),
    )
    backend = gem_mod.GeminiAudioBackend(http_client=client)
    try:
        res = backend.transcribe_and_refine(
            b"fLaC\x00\x00\x00\x22",
            mode="clean_only",
            vocab_terms=["FastAPI", "PostgreSQL"],
        )
        assert res.transcript == "um fix app dot py with fastapi"
        assert res.output == "Fix app.py with FastAPI."
        assert res.backend == "gemini"
        assert "key=" not in str(captured["url"])
        assert captured["api_key_header"] == "AIzaSingleCallTestKey987654"
        body = captured["body"]
        assert isinstance(body, dict)
        assert body["generationConfig"]["responseMimeType"] == "application/json"  # type: ignore[index]
        inline_data = body["contents"][0]["parts"][0]["inlineData"]  # type: ignore[index]
        assert inline_data["mimeType"] == "audio/flac"
    finally:
        backend.close()


def test_orchestrator_utterance_job_isolation_across_back_to_back_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import voiceprompt.main as vp_main

    orch = vp_main.VoicePromptOrchestrator(project_dir=tmp_path)
    orch.settings.stt.incremental = False
    orch.settings.privacy.allow_cloud_text = False
    orch.settings.ui.busy_behavior = "queue"
    orch.engine.settings = orch.settings

    monkeypatch.setattr(orch.recorder, "start", lambda require_stream=True: setattr(orch.recorder, "_recording", True) or True)
    monkeypatch.setattr(orch.stt_router, "prewarm", lambda force_local=False: None)
    monkeypatch.setattr(orch.engine, "prewarm", lambda mode: None)

    clip1 = np.ones(8000, dtype=np.float32) * 0.1
    clip2 = np.ones(8000, dtype=np.float32) * 0.2
    clips = iter([clip1, clip2])

    def _fake_stop(apply_post_roll: bool = True) -> np.ndarray:
        orch.recorder._recording = False
        return next(clips)

    monkeypatch.setattr(orch.recorder, "stop", _fake_stop)

    # Session 1: excluded password manager window in Mode 1
    monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (101, "KeePassXC.exe", False))
    orch.start_recording_session(mode_override="clean_only")
    orch.stop_recording_session(cancel=False)

    # Session 2: regular editor window in Mode 3 started immediately before Session 1 drains
    monkeypatch.setattr(vp_main, "get_foreground_window_info", lambda: (202, "Code.exe", False))
    orch.start_recording_session(mode_override="structured_json")
    orch.stop_recording_session(cancel=False)

    job1 = orch._work_queue.get_nowait()
    job2 = orch._work_queue.get_nowait()

    assert job1.target_hwnd == 101
    assert job1.target_proc_name == "KeePassXC.exe"
    assert job1.target_local_only is True
    assert job1.mode == "clean_only"
    assert np.allclose(job1.audio, clip1)

    assert job2.target_hwnd == 202
    assert job2.target_proc_name == "Code.exe"
    assert job2.target_local_only is False
    assert job2.mode == "structured_json"
    assert np.allclose(job2.audio, clip2)
    assert job1.inc_results is not job2.inc_results
    assert job1.inc_lock is not job2.inc_lock

    orch.stop()





