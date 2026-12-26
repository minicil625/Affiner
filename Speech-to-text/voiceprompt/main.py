"""
`voiceprompt/main.py` — Main entry point and background orchestrator (Task 1.6, Task 3.3, Task 3.4, Task 6.1, Task 6.2).
Architecture:
  - Named Win32 single-instance mutex (`Global\\VoicePromptAI_SingleInstance_Mutex`)
  - Rotating log in `%APPDATA%\\VoicePrompt\\logs\\voiceprompt.log` with automatic API key redaction
  - Push-to-Talk (`Ctrl+Win` hold) & Toggle (`Ctrl+Alt+Shift+Space`) -> `AudioRecorder` + live `VADProcessor`
  - Incremental STT watcher thread during long dictation (>= 15 s speech + >= 500 ms pause) (Task 1.4)
  - Worker thread: `VAD.trim` -> `STTRouter` (or single-call Gemini, Task 3.3) -> `PromptEngine(input_type="transcript")` -> `inject_text`
  - `Re-run Last` (`Ctrl+Alt+Shift+R`) re-processes the last transcript in the active mode without calling STT again (Task 3.4)
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import queue
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

import numpy as np

from promptcore.prompt_engine import ProcessResult, PromptEngine, check_clean_guard
from promptcore.prompts.builder import ModeName
from promptcore.prompts.schemas import (
    StructuredPrompt,
    extract_json_object,
    render_mode3_output,
)
from promptcore.secrets import clear_cache as clear_secret_cache
from promptcore.secrets import redact_key
from promptcore.vocab import Vocabulary
from voiceprompt.audio_recorder import AudioRecorder
from voiceprompt.config import (
    AppSettings,
    ConfigWatcher,
    get_user_config_dir,
    get_voiceprompt_appdata_dir,
    load_app_settings,
    save_config_field,
)
from voiceprompt.hotkeys import HotkeyEvent, VoiceHotkeyManager
from voiceprompt.injector import get_foreground_window_info, inject_text
from voiceprompt.overlay import StatusOverlay
from voiceprompt.sounds import SoundPlayer
from voiceprompt.stt import (
    STTError,
    STTRouter,
    TranscriptResult,
    build_vocab_prompt,
    compute_stt_signals,
)
from voiceprompt.stt.gemini_audio import GeminiAudioBackend
from voiceprompt.tray_app import TrayApp
from voiceprompt.vad import SAMPLE_RATE, VADProcessor
from voiceprompt.wizard import run_first_run_wizard_if_needed

logger = logging.getLogger("voiceprompt")

IS_WINDOWS: Final[bool] = sys.platform == "win32"
MUTEX_NAME: Final[str] = "Global\\VoicePromptAI_SingleInstance_Mutex"
ERROR_ALREADY_EXISTS: Final[int] = 183

MODE_CYCLE_ORDER: Final[tuple[ModeName, ...]] = (
    "clean_only",
    "clean_plus_improved",
    "structured_json",
)

MODE_LABELS: Final[dict[ModeName, str]] = {
    "clean_only": "Mode 1: Clean Only",
    "clean_plus_improved": "Mode 2: Clean + Improved",
    "structured_json": "Mode 3: Structured JSON",
}

MODE_PROGRESS_TEXT: Final[dict[ModeName, str]] = {
    "clean_only": "Cleaning…",
    "clean_plus_improved": "Improving…",
    "structured_json": "Structuring JSON…",
}


class KeyRedactingFormatter(logging.Formatter):
    """Ensures no API key is ever written to disk logs (Task 6.2)."""

    _guard = threading.local()

    def format(self, record: logging.LogRecord) -> str:
        raw = super().format(record)
        if getattr(self._guard, "active", False):
            return raw
        self._guard.active = True
        try:
            return redact_key(raw)
        finally:
            self._guard.active = False


def setup_logging() -> Path:
    log_dir = get_voiceprompt_appdata_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "voiceprompt.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    fmt = KeyRedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    file_handler = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root_logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    root_logger.addHandler(console_handler)

    return log_file


class SingleInstanceLock:
    """Acquires a named Win32 mutex so only one instance of VoicePrompt AI runs at a time."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self.name = name
        self._handle: int | None = None

    def acquire(self) -> bool:
        if not IS_WINDOWS:
            return True
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            return True
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def release(self) -> None:
        if IS_WINDOWS and self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


class VoicePromptOrchestrator:
    """
    Coordinates Push-to-Talk / Toggle recording, Silero VAD, incremental & final STT,
    `PromptEngine(input_type="transcript")`, auto-paste injection, and live hot-reloading.
    """

    def __init__(self, project_dir: Path | None = None) -> None:
        self.project_dir = project_dir or get_user_config_dir()
        self.config_path = self.project_dir / "config.yaml"
        self.vocab_path = self.project_dir / "vocabulary.txt"
        self.log_path = setup_logging()

        self.settings: AppSettings = load_app_settings(self.config_path)
        self.active_mode: ModeName = self.settings.modes.default
        self._last_telemetry: dict[str, str] = {}
        self._reload_lock = threading.Lock()

        self.overlay = StatusOverlay(enabled=self.settings.ui.overlay)
        self.sounds = SoundPlayer(
            enabled=self.settings.ui.sounds,
            done_sound=self.settings.ui.done_sound,
        )

        self.vocab = Vocabulary.from_file(self.vocab_path)
        self.vad = VADProcessor()
        self.recorder = AudioRecorder(
            config=self.settings.recording,
            on_level=self.overlay.update_level,
            on_error=lambda msg: self._notify_user(msg, color="#ef4444"),
        )

        self.engine = PromptEngine(
            settings=self.settings,
            input_type="transcript",
            vocab_path=self.vocab_path,
            on_notice=self._notify_user,
        )
        self.stt_router = STTRouter(
            settings=self.settings,
            rate_limiter=self.engine.router.rate_limiter,
            conn_manager=self.engine.conn_manager,
            on_notice=self._notify_user,
        )

        # Active recording session state
        self._session_lock = threading.Lock()
        self._target_hwnd: int = 0
        self._target_proc_name: str = "unknown.exe"
        self._target_requires_admin: bool = False
        self._target_local_only: bool = False
        self._session_mode: ModeName = self.active_mode
        self._incremental_results: list[TranscriptResult] = []
        self._incremental_stop = threading.Event()
        self._incremental_thread: threading.Thread | None = None

        # Last transcript for Ctrl+Alt+Shift+R (Re-run last without calling STT)
        self._last_transcript: TranscriptResult | None = None

        self._work_queue: queue.Queue[tuple[str, np.ndarray | None, ModeName, list[TranscriptResult]]] = queue.Queue()
        self._busy_lock = threading.Lock()
        self._is_busy = False
        self._stop_event = threading.Event()

        self.hotkeys = VoiceHotkeyManager(
            hotkeys_cfg=self.settings.hotkeys,
            on_trigger=self._on_hotkey_event,
            on_warning=self._notify_user,
        )
        self.tray = TrayApp(
            get_active_mode=lambda: self.active_mode,
            set_active_mode=self.set_active_mode,
            get_stt_profile=lambda: self.settings.stt.profile,
            set_stt_profile=self.set_stt_profile,
            get_last_telemetry=lambda: dict(self._last_telemetry),
            get_daily_usage=self.engine.router.rate_limiter.get_daily_summary,
            get_privacy_flags=lambda: (
                self.settings.stt.allow_cloud_audio,
                self.settings.privacy.allow_cloud_text,
                self.settings.privacy.exclude_training_providers,
            ),
            toggle_allow_cloud_audio=self._toggle_allow_cloud_audio,
            toggle_allow_cloud_text=self._toggle_allow_cloud_text,
            toggle_exclude_training=self._toggle_exclude_training,
            is_paused=lambda: self.hotkeys.paused,
            toggle_pause=lambda: self.hotkeys.set_paused(not self.hotkeys.paused),
            on_rerun_last=self.trigger_rerun_last,
            on_reload=self.reload_all,
            on_quit=self.stop,
            config_path=self.config_path,
            vocab_path=self.vocab_path,
            log_path=self.log_path,
            ui_runner=self.overlay.run_on_ui_thread,
            on_vocab_added=self._on_vocabulary_word_added,
        )
        self.watcher = ConfigWatcher(
            project_dir=self.project_dir,
            on_file_changed=self._on_watched_file_changed,
        )

    def _notify_user(self, message: str, color: str = "#f59e0b") -> None:
        logger.info("Notice: %s", message)
        self.overlay.show_toast(message, duration_ms=1500, color=color)

    def _on_vocabulary_word_added(self, word: str) -> None:
        self.watcher.suppress_file("vocabulary.txt")
        self.reload_all()
        self._notify_user(f"Added '{word}' to vocabulary", color="#10b981")

    def set_active_mode(self, mode: str) -> None:
        if mode not in MODE_LABELS:
            return
        self.active_mode = mode  # type: ignore[assignment]
        self.settings.modes.default = self.active_mode
        self.watcher.suppress_file("config.yaml")
        save_config_field(self.config_path, "modes", "default", self.active_mode)
        self.sounds.play_mode_switch(self.active_mode)
        self.overlay.show_toast(MODE_LABELS[self.active_mode], duration_ms=1100, color="#3b82f6")
        logger.info("Active mode switched to: %s", self.active_mode)

    def cycle_active_mode(self) -> ModeName:
        idx = MODE_CYCLE_ORDER.index(self.active_mode)
        next_mode = MODE_CYCLE_ORDER[(idx + 1) % len(MODE_CYCLE_ORDER)]
        self.set_active_mode(next_mode)
        return next_mode

    def set_stt_profile(self, profile: str) -> None:
        if profile not in ("stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"):
            return
        self.settings.stt.profile = profile  # type: ignore[assignment]
        self.watcher.suppress_file("config.yaml")
        save_config_field(self.config_path, "stt", "profile", profile)
        self.stt_router.update_settings(self.settings)
        self._notify_user(f"STT profile: {profile}", color="#3b82f6")

    def _toggle_allow_cloud_audio(self) -> None:
        new_val = not self.settings.stt.allow_cloud_audio
        self.settings.stt.allow_cloud_audio = new_val
        self.watcher.suppress_file("config.yaml")
        save_config_field(self.config_path, "stt", "allow_cloud_audio", new_val)
        self._update_tray_idle_badge()
        self._notify_user(
            "Cloud STT enabled" if new_val else "Audio locked to Local STT only",
            color="#10b981" if new_val else "#3b82f6",
        )

    def _toggle_allow_cloud_text(self) -> None:
        new_val = not self.settings.privacy.allow_cloud_text
        self.settings.privacy.allow_cloud_text = new_val
        self.watcher.suppress_file("config.yaml")
        save_config_field(self.config_path, "privacy", "allow_cloud_text", new_val)
        self._update_tray_idle_badge()
        self._notify_user(
            "Cloud LLMs enabled" if new_val else "Local rules-only mode active",
            color="#10b981" if new_val else "#3b82f6",
        )

    def _toggle_exclude_training(self) -> None:
        new_val = not self.settings.privacy.exclude_training_providers
        self.settings.privacy.exclude_training_providers = new_val
        self.watcher.suppress_file("config.yaml")
        save_config_field(self.config_path, "privacy", "exclude_training_providers", new_val)
        self._notify_user(
            "Excluded training providers" if new_val else "All enabled providers allowed",
            color="#3b82f6",
        )

    def _update_tray_idle_badge(self) -> None:
        if not self.settings.stt.allow_cloud_audio and not self.settings.privacy.allow_cloud_text:
            self.tray.set_state("offline")
        else:
            self.tray.set_state("idle")

    def _on_watched_file_changed(self, changed_path: Path) -> None:
        fname = changed_path.name.lower()
        logger.info("Detected change in %s; hot-reloading...", fname)
        self.reload_all()

    def reload_all(self) -> None:
        """Hot-reload `config.yaml`, `vocabulary.txt`, and `providers.yaml`."""
        with self._reload_lock:
            new_settings = load_app_settings(
                self.config_path,
                on_error=lambda msg: self._notify_user(msg, color="#ef4444"),
            )
            old_hotkeys = self.settings.hotkeys
            clear_secret_cache()
            self.settings = new_settings
            self.engine.settings = new_settings
            self.engine.router.settings = new_settings
            self.engine.router.reset_state()

            self.vocab = Vocabulary.from_file(self.vocab_path)
            self.engine.pipeline.vocab = self.vocab
            self.recorder.update_config(new_settings.recording)
            self.stt_router.update_settings(new_settings)

            self.overlay.enabled = new_settings.ui.overlay
            self.sounds.enabled = new_settings.ui.sounds
            self.sounds.done_sound = new_settings.ui.done_sound

            if new_settings.hotkeys != old_hotkeys:
                self.hotkeys.reload(new_settings.hotkeys)

            self.engine.cache.clear()
            logger.info("Hot-reload complete.")

    def _vocab_prompt_list(self) -> list[str]:
        return list(dict.fromkeys(self.vocab.canonical_map.values()))

    def _incremental_stt_worker(self) -> None:
        """
        Task 1.4 — While recording is active, watch VAD every 250 ms.
        When >= 15 s of speech followed by a pause >= 500 ms is found, pop that audio prefix
        and transcribe it immediately in the background, passing the last ~30 words as context.
        """
        while not self._incremental_stop.wait(timeout=0.25):
            if not self.recorder.is_recording or not self.settings.stt.incremental:
                continue
            current_buf = self.recorder.peek_active_audio()
            split_idx = self.vad.find_incremental_split(
                current_buf,
                sample_rate=SAMPLE_RATE,
                min_speech_s=self.settings.stt.incremental_min_speech_s,
                min_pause_ms=self.settings.stt.incremental_min_pause_ms,
            )
            if split_idx is None or split_idx <= 0:
                continue

            chunk_audio = self.recorder.pop_prefix_samples(split_idx)
            trimmed = self.vad.trim(chunk_audio, sample_rate=SAMPLE_RATE)
            if trimmed.size == 0:
                continue

            prev_tail = self._incremental_results[-1].text if self._incremental_results else ""
            v_prompt = build_vocab_prompt(self._vocab_prompt_list(), context_tail=prev_tail)
            try:
                res = self.stt_router.transcribe(
                    trimmed,
                    vocab_prompt=v_prompt,
                    force_local=self._target_local_only,
                    sample_rate=SAMPLE_RATE,
                )
                if res.text.strip():
                    self._incremental_results.append(res)
                    logger.debug("Incremental STT segment transcribed (%d chars)", len(res.text))
            except Exception as exc:
                logger.debug("Incremental STT segment skipped: %s", exc)

    def start_recording_session(self, mode_override: str | None = None) -> None:
        """Start capturing microphone audio on Push-to-Talk press or Toggle start (Task 1.6)."""
        with self._busy_lock:
            if self._is_busy and self.settings.ui.busy_behavior == "ignore":
                self.overlay.show_toast("Busy processing…", duration_ms=700, color="#f59e0b")
                return

        hwnd, proc_name, requires_admin = get_foreground_window_info()
        if requires_admin:
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            self._notify_user("Run VoicePrompt as admin to use in this window", color="#ef4444")
            return

        with self._session_lock:
            if self.recorder.is_recording:
                return
            self._target_hwnd = hwnd
            self._target_proc_name = proc_name
            self._target_requires_admin = requires_admin
            self._target_local_only = self.settings.is_app_excluded(proc_name)
            self._session_mode = (mode_override or self.active_mode)  # type: ignore[assignment]
            self._incremental_results = []

            # Pre-warm STT and LLM connections on PTT key down (§3 Speed #2, §4.7)
            self.stt_router.prewarm(force_local=self._target_local_only)
            if not self._target_local_only:
                self.engine.prewarm(self._session_mode)

            self.recorder.start()
            self.tray.set_state("recording")
            self.sounds.play_record_start()
            self.overlay.show_recording(f"Listening ({MODE_LABELS[self._session_mode]})")

            if self.settings.stt.incremental:
                self._incremental_stop.clear()
                self._incremental_thread = threading.Thread(
                    target=self._incremental_stt_worker,
                    daemon=True,
                    name="incremental-stt",
                )
                self._incremental_thread.start()

    def stop_recording_session(self, cancel: bool = False) -> None:
        """Stop capturing microphone audio and enqueue utterance processing (Task 1.6)."""
        with self._session_lock:
            if not self.recorder.is_recording:
                return
            self._incremental_stop.set()
            inc_thread = self._incremental_thread
            self._incremental_thread = None

            if cancel:
                self.recorder.cancel()
                self.overlay.hide()
                self._update_tray_idle_badge()
                return

            audio = self.recorder.stop(apply_post_roll=True)
            mode = self._session_mode
            inc_Snapshot = list(self._incremental_results)
            self._incremental_results = []

        if inc_thread is not None and inc_thread.is_alive():
            inc_thread.join(timeout=0.5)

        self.sounds.play_record_stop()
        self.overlay.hide()
        self._work_queue.put(("utterance", audio, mode, inc_Snapshot))

    def trigger_rerun_last(self) -> None:
        """Task 3.4 — Re-run the last transcript in the active mode without calling STT again."""
        if self._last_transcript is None or not self._last_transcript.text.strip():
            self._notify_user("No previous transcript to re-run", color="#f59e0b")
            return
        hwnd, proc_name, requires_admin = get_foreground_window_info()
        if requires_admin:
            self._notify_user("Run VoicePrompt as admin to use in this window", color="#ef4444")
            return
        self._target_hwnd = hwnd
        self._target_proc_name = proc_name
        self._target_local_only = self.settings.is_app_excluded(proc_name)
        self._work_queue.put(("rerun", None, self.active_mode, [self._last_transcript]))

    def _on_hotkey_event(self, event: HotkeyEvent) -> None:
        if event.action in ("mode_1", "mode_2", "mode_3") and event.mode:
            self.set_active_mode(event.mode)
            return
        if event.action == "cycle_mode":
            self.cycle_active_mode()
            return
        if event.action == "rerun_last":
            self.trigger_rerun_last()
            return
        if event.action == "ptt_start":
            self.start_recording_session(mode_override=event.mode)
            return
        if event.action == "ptt_stop":
            self.stop_recording_session(cancel=False)
            return
        if event.action == "ptt_cancel":
            self.stop_recording_session(cancel=True)
            return
        if event.action == "toggle":
            if self.recorder.is_recording:
                self.stop_recording_session(cancel=False)
            else:
                self.start_recording_session(mode_override=event.mode)

    def _try_single_call_gemini(
        self,
        trimmed_audio: np.ndarray,
        mode: ModeName,
    ) -> tuple[TranscriptResult, ProcessResult] | None:
        """
        Task 3.3 — Optional Single-Call Gemini mode (`stt.single_call: true`).
        Validates the output with `promptcore` guards against the returned transcript;
        returns `None` on any guard or network failure so the caller falls back to the standard 2-step pipeline.
        """
        gem_backend = self.stt_router.backends.get("gemini")
        if not isinstance(gem_backend, GeminiAudioBackend) or not gem_backend.healthy():
            return None
        if self.settings.privacy.exclude_training_providers:
            return None

        try:
            sc_res = gem_backend.transcribe_and_refine(
                trimmed_audio,
                mode=mode,
                vocab_terms=self._vocab_prompt_list(),
                sample_rate=SAMPLE_RATE,
            )
            self.engine.router.rate_limiter.record_usage(
                provider="gemini",
                model=sc_res.model,
                input_tokens=sc_res.input_tokens,
                output_tokens=sc_res.output_tokens,
                headers=sc_res.headers,
            )
            if not sc_res.transcript.strip() or not sc_res.output.strip():
                return None

            # Run promptcore guards on unmasked single-call output against transcript
            pipe_res = self.engine.pipeline.run(sc_res.transcript, input_type="transcript")
            final_output = sc_res.output
            if mode == "clean_only":
                if not check_clean_guard(final_output, pipe_res.text, []):
                    return None
                if any(span not in final_output for span in pipe_res.spans):
                    return None
            elif mode == "structured_json":
                parsed_obj = extract_json_object(final_output)
                validated = StructuredPrompt.model_validate(parsed_obj)
                if not validated.goal.strip():
                    return None
                final_output = render_mode3_output(
                    validated,
                    wrap_json_fence=self.settings.modes.wrap_json_fence,
                )
                if any(span not in final_output for span in pipe_res.spans):
                    return None

            tr = TranscriptResult(
                text=sc_res.transcript,
                backend="gemini",
                model=sc_res.model,
                ms=sc_res.ms,
                audio_seconds=float(trimmed_audio.size / SAMPLE_RATE),
            )
            pr = ProcessResult(
                output=final_output,
                mode=mode,
                path="llm",
                provider="gemini",
                model=sc_res.model,
                timings={"rules_s": 0.0, "llm_s": sc_res.ms / 1000.0},
            )
            return tr, pr
        except Exception as exc:
            logger.debug("Single-call Gemini mode failed (%s); falling back to two-step path.", exc)
            return None

    def process_utterance(
        self,
        audio: np.ndarray | None,
        mode: ModeName,
        prior_segments: list[TranscriptResult] | None = None,
        is_rerun: bool = False,
    ) -> ProcessResult | None:
        """
        Execute `VAD -> STT -> PromptEngine(input_type="transcript") -> inject_text` (Task 1.6).
        """
        t_start = time.perf_counter()
        prior = list(prior_segments) if prior_segments else []
        vad_s = 0.0
        stt_s = 0.0
        audio_s = 0.0

        self.tray.set_state("processing")

        try:
            if is_rerun and prior:
                combined_stt = prior[-1]
            else:
                raw_arr = np.asarray(audio if audio is not None else np.zeros(0), dtype=np.float32).reshape(-1)
                audio_s = float(raw_arr.size / SAMPLE_RATE) + sum(p.audio_seconds for p in prior)

                t_vad = time.perf_counter()
                has_rem_speech = self.vad.has_speech(raw_arr, sample_rate=SAMPLE_RATE)
                trimmed = self.vad.trim(raw_arr, sample_rate=SAMPLE_RATE) if has_rem_speech else np.zeros(0, dtype=np.float32)
                vad_s = time.perf_counter() - t_vad

                if trimmed.size == 0 and not prior:
                    self.tray.set_state("idle")
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

                # Optional Task 3.3 Single-Call Gemini mode when no prior incremental chunks exist
                if (
                    not prior
                    and self.settings.stt.single_call
                    and self.settings.stt.allow_cloud_audio
                    and self.settings.privacy.allow_cloud_text
                    and not self._target_local_only
                ):
                    self.overlay.show_progress("Transcribing & Refining (Gemini)…", delay_ms=150)
                    sc_pair = self._try_single_call_gemini(trimmed, mode)
                    if sc_pair is not None:
                        combined_stt, proc_res = sc_pair
                        self._last_transcript = combined_stt
                        self.overlay.hide()
                        return self._finalize_injection(
                            proc_res=proc_res,
                            stt_res=combined_stt,
                            mode=mode,
                            t_start=t_start,
                            audio_s=audio_s,
                            vad_s=vad_s,
                            stt_s=combined_stt.ms / 1000.0,
                        )

                if trimmed.size > 0:
                    self.overlay.show_progress("Transcribing…", delay_ms=150)
                    prev_tail = prior[-1].text if prior else ""
                    v_prompt = build_vocab_prompt(self._vocab_prompt_list(), context_tail=prev_tail)
                    t_stt = time.perf_counter()
                    rem_stt = self.stt_router.transcribe(
                        trimmed,
                        vocab_prompt=v_prompt,
                        force_local=self._target_local_only,
                        sample_rate=SAMPLE_RATE,
                    )
                    stt_s = time.perf_counter() - t_stt
                    if rem_stt.text.strip():
                        prior.append(rem_stt)

                if not prior:
                    self.overlay.hide()
                    self._update_tray_idle_badge()
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

                combined_stt = TranscriptResult(
                    text=" ".join(p.text.strip() for p in prior if p.text.strip()).strip(),
                    segments=[s for p in prior for s in p.segments],
                    word_confidences=[w for p in prior for w in p.word_confidences],
                    backend=prior[-1].backend,
                    model=prior[-1].model,
                    ms=sum(p.ms for p in prior),
                    audio_seconds=audio_s,
                )
                self._last_transcript = combined_stt

            if not combined_stt.text.strip():
                self.overlay.hide()
                self._update_tray_idle_badge()
                self._notify_user("No speech detected", color="#f59e0b")
                return None

            if self.settings.debug_log_text:
                logger.info("Raw transcript (%d chars): %r", len(combined_stt.text), combined_stt.text)

            stt_signals = compute_stt_signals(
                combined_stt,
                low_confidence_logprob=self.settings.stt.low_confidence_logprob,
            )

            self.overlay.show_progress(MODE_PROGRESS_TEXT.get(mode, "Cleaning…"), delay_ms=150)
            proc_res = self.engine.process(
                combined_stt.text,
                mode=mode,
                extra_signals=stt_signals,
                local_only=self._target_local_only,
            )
        except STTError as exc:
            self.overlay.hide()
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            logger.warning("STT failed: %s", exc)
            return None
        finally:
            self.overlay.hide()

        return self._finalize_injection(
            proc_res=proc_res,
            stt_res=combined_stt,
            mode=mode,
            t_start=t_start,
            audio_s=audio_s,
            vad_s=vad_s,
            stt_s=stt_s,
        )

    def _finalize_injection(
        self,
        *,
        proc_res: ProcessResult,
        stt_res: TranscriptResult,
        mode: ModeName,
        t_start: float,
        audio_s: float,
        vad_s: float,
        stt_s: float,
    ) -> ProcessResult:
        pasted_ok, paste_ms = inject_text(
            text=proc_res.output,
            target_hwnd=self._target_hwnd,
            process_name=self._target_proc_name,
            settings=self.settings,
            on_notice=self._notify_user,
        )

        if pasted_ok:
            if proc_res.path == "fallback" or stt_res.backend == "local_light":
                self.tray.set_state("offline", flash_back_ms=1500)
            else:
                self.tray.set_state("done", flash_back_ms=900)
            self.sounds.play_done()
        else:
            self._update_tray_idle_badge()

        if proc_res.notice:
            self._notify_user(proc_res.notice, color="#3b82f6")

        total_s = time.perf_counter() - t_start
        rules_s = proc_res.timings.get("rules_s", 0.0)
        llm_s = proc_res.timings.get("llm_s", 0.0)
        paste_s = paste_ms / 1000.0

        self._last_telemetry[mode] = (
            f"STT:{stt_res.backend} + LLM:{proc_res.provider}/{proc_res.model} ({proc_res.path}, {total_s * 1000:.0f} ms)"
        )

        # Exact Task 1.6 per-utterance timing log
        logger.info(
            "audio=%.1fs vad=%.2fs stt=%.2fs(%s) rules=%.3fs llm=%.2fs path=%s paste=%.2fs total=%.2fs mode=%s app=%s",
            audio_s,
            vad_s,
            stt_s,
            stt_res.backend,
            rules_s,
            llm_s,
            proc_res.path,
            paste_s,
            total_s,
            mode,
            self._target_proc_name,
        )
        return proc_res

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                kind, audio, mode, prior = self._work_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            with self._busy_lock:
                self._is_busy = True
            try:
                self.process_utterance(
                    audio=audio,
                    mode=mode,
                    prior_segments=prior,
                    is_rerun=(kind == "rerun"),
                )
            except Exception as exc:
                logger.exception("Unhandled error during utterance processing: %s", exc)
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
            finally:
                with self._busy_lock:
                    self._is_busy = False
                self._work_queue.task_done()

    def run(self) -> None:
        logger.info("Starting VoicePrompt AI v1.1.0 (active_mode=%s)...", self.active_mode)
        run_first_run_wizard_if_needed(force=False, config_path=self.config_path)
        self.overlay.start()
        self.tray.start()
        self.watcher.start()
        self.recorder.ensure_stream()
        self.hotkeys.start()

        # Warm provider connections in background at startup (§4.7)
        threading.Thread(target=self.engine.warmup, daemon=True, name="startup-warmup").start()

        worker = threading.Thread(target=self._worker_loop, daemon=True, name="voice-worker")
        worker.start()

        try:
            while not self._stop_event.is_set():
                time.sleep(0.25)
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received; shutting down.")
        finally:
            self.stop()

    def stop(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        self._incremental_stop.set()
        self.hotkeys.stop()
        self.recorder.close_stream()
        self.watcher.stop()
        self.overlay.stop()
        self.tray.stop()
        self.engine.conn_manager.close_all()
        logger.info("VoicePrompt AI stopped cleanly.")


def main() -> int:
    parser = argparse.ArgumentParser(description="VoicePrompt AI (Cloud Free-Tier Edition)")
    parser.add_argument(
        "--wizard",
        action="store_true",
        help="Launch the first-run setup wizard and exit",
    )
    args = parser.parse_args()

    if args.wizard:
        run_first_run_wizard_if_needed(force=True)
        return 0

    lock = SingleInstanceLock()
    if not lock.acquire():
        print("VoicePrompt AI is already running in the system tray.", file=sys.stderr)
        return 1

    try:
        app = VoicePromptOrchestrator()
        app.run()
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
