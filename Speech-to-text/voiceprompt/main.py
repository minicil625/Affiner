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
import contextlib
import logging
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, Literal

import numpy as np

from promptcore.desktop.runtime import KeyRedactingFormatter
from promptcore.desktop.runtime import SingleInstanceLock as _SharedSingleInstanceLock
from promptcore.desktop.runtime import setup_logging as _shared_setup_logging
from promptcore.prompt_engine import (
    ProcessResult,
    PromptEngine,
    check_clean_guard,
)
from promptcore.prompts.builder import ModeName
from promptcore.secrets import clear_cache as clear_secret_cache
from promptcore.vocab import Vocabulary
from voiceprompt.audio_recorder import AudioRecorder
from voiceprompt.config import (
    AppSettings,
    ConfigWatcher,
    STTConfig,
    get_user_config_dir,
    get_voiceprompt_appdata_dir,
    load_app_settings,
    save_config_field,
)
from voiceprompt.hotkeys import HotkeyEvent, VoiceHotkeyManager
from voiceprompt.incremental import IncrementalSegment, run_incremental_stt_loop
from voiceprompt.injector import get_foreground_window_info, inject_text
from voiceprompt.overlay import StatusOverlay
from voiceprompt.single_call import try_single_call_gemini
from voiceprompt.sounds import SoundPlayer
from voiceprompt.stt import (
    STTError,
    STTRouter,
    TranscriptResult,
    build_vocab_prompt,
    compute_stt_signals,
)
from voiceprompt.tray_app import TrayApp
from voiceprompt.vad import SAMPLE_RATE, VADProcessor
from voiceprompt.wizard import run_first_run_wizard_if_needed

logger = logging.getLogger("voiceprompt")

MUTEX_NAME: Final[str] = "Global\\VoicePromptAI_SingleInstance_Mutex"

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


def setup_logging() -> Path:
    return _shared_setup_logging(get_voiceprompt_appdata_dir(), "voiceprompt.log")


class SingleInstanceLock(_SharedSingleInstanceLock):
    """Acquires a named Win32 mutex so only one instance of VoicePrompt AI runs at a time."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        super().__init__(name=name)


@dataclass(frozen=True)
class _LastTranscriptState:
    """Atomic snapshot of the last transcript and its privacy/target-window metadata."""

    transcript: TranscriptResult | None = None
    local_only: bool = False
    target_hwnd: int = 0
    target_proc_name: str = "unknown.exe"


@dataclass(frozen=True)
class UtteranceJob:
    """Immutable work item isolating target-window privacy and incremental STT per utterance."""

    kind: Literal["utterance", "rerun"]
    audio: np.ndarray | None
    mode: ModeName
    target_hwnd: int
    target_proc_name: str
    target_local_only: bool
    prior_segments: tuple[TranscriptResult | IncrementalSegment, ...] = ()
    inc_thread: threading.Thread | None = None
    inc_results: list[IncrementalSegment] = field(default_factory=list)
    inc_lock: threading.Lock | None = None
    from_tray: bool = False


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
        self._telemetry_lock = threading.Lock()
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

        # Active recording session state (snapshotted into UtteranceJob on stop)
        self._session_lock = threading.Lock()
        self._target_hwnd: int = 0
        self._target_proc_name: str = "unknown.exe"
        self._target_local_only: bool = False
        self._session_mode: ModeName = self.active_mode
        self._session_inc_results: list[IncrementalSegment] = []
        self._session_inc_lock: threading.Lock = threading.Lock()
        self._session_inc_stop: threading.Event = threading.Event()
        self._session_inc_thread: threading.Thread | None = None

        # Last transcript for Ctrl+Alt+Shift+R (Re-run last without calling STT)
        # Stored as a single immutable snapshot so transcript + local_only pin never tear across threads.
        self._last_transcript_lock = threading.Lock()
        self._last_transcript_state = _LastTranscriptState()

        self._work_queue: queue.Queue[UtteranceJob] = queue.Queue()
        self._ptt_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ptt-ctrl")
        self._busy_lock = threading.Lock()
        self._work_event = threading.Event()
        self._is_busy = False
        self._stop_lock = threading.Lock()
        self._stopping = False
        self._stop_event = threading.Event()
        self._shutdown_done = threading.Event()
        self._worker_thread: threading.Thread | None = None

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
            get_last_telemetry=self._get_last_telemetry_snapshot,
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
            on_rerun_last=lambda: self.trigger_rerun_last(from_tray=True),
            on_reload=self.reload_all,
            on_quit=self.stop,
            config_path=self.config_path,
            vocab_path=self.vocab_path,
            log_path=self.log_path,
            ui_runner=self.overlay.run_on_ui_thread,
            on_vocab_added=self._on_vocabulary_word_added,
            before_vocab_write=lambda: self.watcher.suppress_file("vocabulary.txt"),
            before_config_write=lambda: self.watcher.suppress_file("config.yaml"),
            pause_recorder=self._pause_recorder_for_mic_test,
            resume_recorder=self._resume_recorder_after_mic_test,
            get_hotkeys=self._get_hotkeys_snapshot,
        )
        self.watcher = ConfigWatcher(
            project_dir=self.project_dir,
            on_file_changed=self._on_watched_file_changed,
        )

    def _get_hotkeys_snapshot(self) -> dict[str, str]:
        with self._reload_lock:
            hk = self.settings.hotkeys
            return {
                "push_to_talk": hk.push_to_talk,
                "toggle": hk.toggle,
                "mode_1": hk.mode_1,
                "mode_2": hk.mode_2,
                "mode_3": hk.mode_3,
                "cycle_mode": hk.cycle_mode,
                "rerun_last": hk.rerun_last,
            }

    def _get_last_telemetry_snapshot(self) -> dict[str, str]:
        with self._telemetry_lock:
            return dict(self._last_telemetry)

    def _pause_recorder_for_mic_test(self) -> None:
        if not self.recorder.is_recording:
            self.recorder.close_stream()

    def _resume_recorder_after_mic_test(self) -> None:
        if not self._stopping:
            self.recorder.ensure_stream()

    def _get_last_transcript_state(self) -> _LastTranscriptState:
        with self._last_transcript_lock:
            return self._last_transcript_state

    def _set_last_transcript_state(
        self,
        transcript: TranscriptResult | None,
        *,
        local_only: bool,
        target_hwnd: int,
        target_proc_name: str,
    ) -> None:
        with self._last_transcript_lock:
            self._last_transcript_state = _LastTranscriptState(
                transcript=transcript,
                local_only=local_only,
                target_hwnd=target_hwnd,
                target_proc_name=target_proc_name,
            )

    @property
    def _last_transcript(self) -> TranscriptResult | None:
        return self._get_last_transcript_state().transcript

    @_last_transcript.setter
    def _last_transcript(self, value: TranscriptResult | None) -> None:
        with self._last_transcript_lock:
            self._last_transcript_state = replace(self._last_transcript_state, transcript=value)

    @property
    def _last_transcript_local_only(self) -> bool:
        return self._get_last_transcript_state().local_only

    @_last_transcript_local_only.setter
    def _last_transcript_local_only(self, value: bool) -> None:
        with self._last_transcript_lock:
            self._last_transcript_state = replace(self._last_transcript_state, local_only=value)

    @property
    def _last_target_hwnd(self) -> int:
        return self._get_last_transcript_state().target_hwnd

    @_last_target_hwnd.setter
    def _last_target_hwnd(self, value: int) -> None:
        with self._last_transcript_lock:
            self._last_transcript_state = replace(self._last_transcript_state, target_hwnd=value)

    @property
    def _last_target_proc_name(self) -> str:
        return self._get_last_transcript_state().target_proc_name

    @_last_target_proc_name.setter
    def _last_target_proc_name(self, value: str) -> None:
        with self._last_transcript_lock:
            self._last_transcript_state = replace(self._last_transcript_state, target_proc_name=value)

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
        with self._reload_lock:
            self.active_mode = mode
            self.settings.modes.default = self.active_mode
            self.watcher.suppress_file("config.yaml")
            save_config_field(self.config_path, "modes", "default", self.active_mode)
            active = self.active_mode
        self.sounds.play_mode_switch(active)
        self.overlay.show_toast(MODE_LABELS[active], duration_ms=1100, color="#3b82f6")
        logger.info("Active mode switched to: %s", active)

    def cycle_active_mode(self) -> ModeName:
        with self._reload_lock:
            idx = MODE_CYCLE_ORDER.index(self.active_mode)
            next_mode = MODE_CYCLE_ORDER[(idx + 1) % len(MODE_CYCLE_ORDER)]
            self.active_mode = next_mode
            self.settings.modes.default = next_mode
            self.watcher.suppress_file("config.yaml")
            save_config_field(self.config_path, "modes", "default", next_mode)
        self.sounds.play_mode_switch(next_mode)
        self.overlay.show_toast(MODE_LABELS[next_mode], duration_ms=1100, color="#3b82f6")
        logger.info("Active mode switched to: %s", next_mode)
        return next_mode

    def set_stt_profile(self, profile: str) -> None:
        if profile not in ("stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"):
            return
        with self._reload_lock:
            old_profile = self.settings.stt.profile
            self.settings.stt.profile = profile  # type: ignore[assignment]
            self.watcher.suppress_file("config.yaml")
            save_config_field(self.config_path, "stt", "profile", profile)
            if (
                profile in ("stt_cloud", "stt_cloud_only")
                and old_profile in ("stt_local_light", "stt_local_accurate")
                and not self.settings.stt.allow_cloud_audio
            ):
                self.settings.stt.allow_cloud_audio = True
                save_config_field(self.config_path, "stt", "allow_cloud_audio", True)
            self.stt_router.update_settings(self.settings)
        self._update_tray_idle_badge()
        self._notify_user(f"STT profile: {profile}", color="#3b82f6")

    def _toggle_allow_cloud_audio(self) -> None:
        with self._reload_lock:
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
        with self._reload_lock:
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
        with self._reload_lock:
            new_val = not self.settings.privacy.exclude_training_providers
            self.settings.privacy.exclude_training_providers = new_val
            self.watcher.suppress_file("config.yaml")
            save_config_field(self.config_path, "privacy", "exclude_training_providers", new_val)
        self._notify_user(
            "Excluded training providers" if new_val else "All enabled providers allowed",
            color="#3b82f6",
        )

    def _update_tray_idle_badge(self) -> None:
        with self._reload_lock:
            offline = (
                not self.settings.stt.allow_cloud_audio
                and not self.settings.privacy.allow_cloud_text
            )
        if offline:
            self.tray.set_state("offline")
        else:
            self.tray.set_state("idle")

    def _on_watched_file_changed(self, changed_path: Path) -> None:
        fname = changed_path.name.lower()
        logger.info("Detected change in %s; hot-reloading...", fname)
        self.reload_all()

    def reload_all(self) -> None:
        """Hot-reload `config.yaml`, `vocabulary.txt`, and `providers.yaml`."""
        hotkeys_to_reload = None
        with self._reload_lock:
            new_settings = load_app_settings(
                self.config_path,
                on_error=lambda msg: self._notify_user(msg, color="#ef4444"),
                fallback=self.settings,
            )
            old_hotkeys = self.settings.hotkeys
            old_default_mode = self.settings.modes.default
            clear_secret_cache()
            self.settings = new_settings
            if new_settings.modes.default != old_default_mode:
                self.active_mode = new_settings.modes.default
            self.engine.settings = new_settings
            self.engine.router.settings = new_settings
            self.engine.router.reset_state()
            self.engine.router.rate_limiter.update_limits(
                {name: p.limits for name, p in new_settings.providers.items()},
                safety_margin=new_settings.routing.quota_safety_margin,
            )

            self.vocab = Vocabulary.from_file(self.vocab_path)
            self.engine.pipeline.vocab = self.vocab
            self.engine.pipeline.sentence_punctuation = new_settings.modes.sentence_punctuation
            self.recorder.update_config(new_settings.recording)
            self.stt_router.update_settings(new_settings)

            self.overlay.enabled = new_settings.ui.overlay
            self.sounds.enabled = new_settings.ui.sounds
            self.sounds.done_sound = new_settings.ui.done_sound

            if new_settings.hotkeys != old_hotkeys:
                hotkeys_to_reload = new_settings.hotkeys

            self.engine.cache.clear()

        # Reload OS hotkeys outside _reload_lock to prevent AB-BA deadlock with hook thread
        if hotkeys_to_reload is not None:
            self.hotkeys.reload(hotkeys_to_reload)
        with self._busy_lock:
            busy_now = self._is_busy
        if not busy_now and not self.recorder.is_recording:
            self._update_tray_idle_badge()
        logger.info("Hot-reload complete.")

    def _vocab_prompt_list(self) -> list[str]:
        return self.vocab.prioritized_terms()

    def _incremental_stt_worker(
        self,
        stop_event: threading.Event,
        results: list[IncrementalSegment],
        results_lock: threading.Lock,
        force_local: bool,
        session_id: int,
    ) -> None:
        """Task 1.4 — Background incremental STT watcher delegated to `voiceprompt.incremental`."""
        def _get_stt_cfg() -> STTConfig:
            with self._reload_lock:
                return self.settings.stt

        run_incremental_stt_loop(
            stop_event=stop_event,
            results=results,
            results_lock=results_lock,
            force_local=force_local,
            session_id=session_id,
            recorder=self.recorder,
            vad=self.vad,
            stt_router=self.stt_router,
            get_stt_config=_get_stt_cfg,
            get_vocab_terms=self._vocab_prompt_list,
        )

    def start_recording_session(
        self,
        mode_override: str | None = None,
        *,
        ptt_generation: int | None = None,
    ) -> None:
        """Start capturing microphone audio on Push-to-Talk press or Toggle start (Task 1.6)."""
        if ptt_generation is not None and not self.hotkeys.is_ptt_generation_active(ptt_generation):
            return

        with self._reload_lock:
            settings_snap = self.settings
            default_mode = self.active_mode

        with self._busy_lock:
            if (self._is_busy or not self._work_queue.empty()) and settings_snap.ui.busy_behavior == "ignore":
                self.overlay.show_toast("Busy processing…", duration_ms=700, color="#f59e0b")
                return

        hwnd, proc_name, requires_admin = get_foreground_window_info()
        if requires_admin:
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            self._notify_user("Run VoicePrompt as admin to use in this window", color="#ef4444")
            return

        with self._session_lock:
            if ptt_generation is not None and not self.hotkeys.is_ptt_generation_active(ptt_generation):
                return
            if self.recorder.is_recording:
                return
            local_only = settings_snap.is_app_excluded(proc_name)
            session_mode: ModeName = (mode_override or default_mode)  # type: ignore[assignment]
            self._target_hwnd = hwnd
            self._target_proc_name = proc_name
            self._target_local_only = local_only
            self._session_mode = session_mode

            session_results: list[IncrementalSegment] = []
            session_lock = threading.Lock()
            session_stop = threading.Event()
            self._session_inc_results = session_results
            self._session_inc_lock = session_lock
            self._session_inc_stop = session_stop
            self._session_inc_thread = None

            if not self.recorder.start(require_stream=True):
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
                return
            session_id = self.recorder.current_session_id

            # Pre-warm STT and LLM connections on PTT key down (§3 Speed #2, §4.7)
            self.stt_router.prewarm(force_local=local_only)
            if not local_only and settings_snap.privacy.allow_cloud_text:
                self.engine.prewarm(session_mode)

            self.tray.set_state("recording")
            self.sounds.play_record_start()
            self.overlay.show_recording(f"Listening ({MODE_LABELS[session_mode]})")

            if settings_snap.stt.incremental:
                inc_thread = threading.Thread(
                    target=self._incremental_stt_worker,
                    args=(session_stop, session_results, session_lock, local_only, session_id),
                    daemon=True,
                    name="incremental-stt",
                )
                self._session_inc_thread = inc_thread
                inc_thread.start()

    def stop_recording_session(self, cancel: bool = False) -> None:
        """Stop capturing microphone audio and enqueue an immutable `UtteranceJob` (Task 1.6)."""
        with self._session_lock:
            if not self.recorder.is_recording:
                return
            self._session_inc_stop.set()
            inc_thread = self._session_inc_thread
            inc_results = self._session_inc_results
            inc_lock = self._session_inc_lock
            self._session_inc_thread = None
            self._session_inc_results = []
            self._session_inc_lock = threading.Lock()
            self._session_inc_stop = threading.Event()

            if cancel:
                self.recorder.cancel()
                self.overlay.hide_progress()
                self._update_tray_idle_badge()
                return

            audio = self.recorder.stop(apply_post_roll=True)
            job = UtteranceJob(
                kind="utterance",
                audio=audio,
                mode=self._session_mode,
                target_hwnd=self._target_hwnd,
                target_proc_name=self._target_proc_name,
                target_local_only=self._target_local_only,
                inc_thread=inc_thread,
                inc_results=inc_results,
                inc_lock=inc_lock,
            )

        self.sounds.play_record_stop()
        self.overlay.hide_progress()
        with self._busy_lock:
            self._work_queue.put(job)
            self._work_event.set()

    def trigger_rerun_last(self, *, from_tray: bool = False) -> None:
        """Task 3.4 — Re-run the last transcript in the active mode without calling STT again."""
        with self._reload_lock:
            settings_snap = self.settings
            active_mode = self.active_mode

        with self._busy_lock:
            if (self._is_busy or not self._work_queue.empty()) and settings_snap.ui.busy_behavior == "ignore":
                self.overlay.show_toast("Busy processing…", duration_ms=700, color="#f59e0b")
                return
        last_state = self._get_last_transcript_state()
        last_tr = last_state.transcript
        if last_tr is None or not last_tr.text.strip():
            self._notify_user("No previous transcript to re-run", color="#f59e0b")
            return
        hwnd, proc_name, requires_admin = get_foreground_window_info()
        if requires_admin:
            self._notify_user("Run VoicePrompt as admin to use in this window", color="#ef4444")
            return
        # When invoked from the system tray menu, focus is on explorer.exe (taskbar); fall back
        # to the original utterance's target window without hijacking hotkeys in File Explorer.
        if from_tray and proc_name.lower() == "explorer.exe" and last_state.target_hwnd:
            hwnd = last_state.target_hwnd
            proc_name = last_state.target_proc_name
        # Preserve local-only privacy pin if the original transcript came from an excluded app!
        pinned_local = last_state.local_only or settings_snap.is_app_excluded(proc_name)
        job = UtteranceJob(
            kind="rerun",
            audio=None,
            mode=active_mode,
            target_hwnd=hwnd,
            target_proc_name=proc_name,
            target_local_only=pinned_local,
            prior_segments=(last_tr,),
            from_tray=from_tray,
        )
        with self._busy_lock:
            if (self._is_busy or not self._work_queue.empty()) and settings_snap.ui.busy_behavior == "ignore":
                self.overlay.show_toast("Busy processing…", duration_ms=700, color="#f59e0b")
                return
            self._work_queue.put(job)
            self._work_event.set()

    def _on_hotkey_event(self, event: HotkeyEvent) -> None:
        """
        Dispatch hotkey callbacks without blocking Windows' `WH_KEYBOARD_LL` hook thread
        (keeps hook return time < 1 ms so Windows never unhooks Push-to-Talk).
        """
        if event.action in ("mode_1", "mode_2", "mode_3") and event.mode:
            self._ptt_executor.submit(self.set_active_mode, event.mode)
            return
        if event.action == "cycle_mode":
            self._ptt_executor.submit(self.cycle_active_mode)
            return
        if event.action == "rerun_last":
            self._ptt_executor.submit(self.trigger_rerun_last)
            return
        if event.action == "ptt_start":
            gen = event.generation if event.generation > 0 else None
            self._ptt_executor.submit(
                self.start_recording_session,
                event.mode,
                ptt_generation=gen,
            )
            return
        if event.action == "ptt_stop":
            self._ptt_executor.submit(self.stop_recording_session, False)
            return
        if event.action == "ptt_cancel":
            self._ptt_executor.submit(self.stop_recording_session, True)
            return
        if event.action == "toggle":
            def _toggle() -> None:
                if self.recorder.is_recording:
                    self.stop_recording_session(cancel=False)
                else:
                    self.start_recording_session(mode_override=event.mode)

            self._ptt_executor.submit(_toggle)

    def _try_single_call_gemini(
        self,
        trimmed_audio: np.ndarray,
        mode: ModeName,
        settings_snap: AppSettings | None = None,
    ) -> tuple[TranscriptResult, ProcessResult] | None:
        """
        Task 3.3 — Optional Single-Call Gemini mode (`stt.single_call: true`).
        Delegated to `voiceprompt.single_call.try_single_call_gemini`.
        """
        if settings_snap is None:
            with self._reload_lock:
                settings_snap = self.settings
        return try_single_call_gemini(
            trimmed_audio=trimmed_audio,
            mode=mode,
            settings_snap=settings_snap,
            stt_router=self.stt_router,
            engine=self.engine,
            vocab_terms=self._vocab_prompt_list(),
        )

    def process_utterance(
        self,
        audio: np.ndarray | None,
        mode: ModeName,
        prior_segments: list[TranscriptResult | IncrementalSegment] | None = None,
        is_rerun: bool = False,
        *,
        target_hwnd: int | None = None,
        target_proc_name: str | None = None,
        target_local_only: bool | None = None,
        allow_focus_restore: bool = False,
    ) -> ProcessResult | None:
        """
        Execute `VAD -> STT -> PromptEngine(input_type="transcript") -> inject_text` (Task 1.6).
        """
        t_start = time.perf_counter()
        with self._reload_lock:
            settings_snap = self.settings
        raw_prior = list(prior_segments) if prior_segments else []
        eff_hwnd = self._target_hwnd if target_hwnd is None else target_hwnd
        eff_proc = self._target_proc_name if target_proc_name is None else target_proc_name
        eff_local_only = self._target_local_only if target_local_only is None else target_local_only
        vad_s = 0.0
        stt_s = 0.0
        audio_s = 0.0

        self.tray.set_state("processing")

        try:
            if is_rerun and raw_prior:
                last_item = raw_prior[-1]
                combined_stt = (
                    last_item.transcript
                    if isinstance(last_item, IncrementalSegment)
                    else last_item
                )
                if combined_stt is None:
                    self.overlay.hide_progress()
                    self._update_tray_idle_badge()
                    self._notify_user("No previous transcript to re-run", color="#f59e0b")
                    return None
            else:
                raw_arr = np.asarray(audio if audio is not None else np.zeros(0), dtype=np.float32).reshape(-1)
                audio_s = float(raw_arr.size / SAMPLE_RATE)

                t_vad = time.perf_counter()
                _has_speech, trimmed = self.vad.trim_if_speech(raw_arr, sample_rate=SAMPLE_RATE)
                vad_s = time.perf_counter() - t_vad

                if trimmed.size == 0 and not raw_prior:
                    self._update_tray_idle_badge()
                    self.overlay.hide_progress()
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

                # Optional Task 3.3 Single-Call Gemini mode when no prior incremental chunks exist
                if (
                    not raw_prior
                    and settings_snap.stt.single_call
                    and settings_snap.stt.profile in ("stt_cloud", "stt_cloud_only")
                    and settings_snap.stt.allow_cloud_audio
                    and settings_snap.privacy.allow_cloud_text
                    and not eff_local_only
                ):
                    self.overlay.show_progress("Transcribing & Refining (Gemini)…", delay_ms=150)
                    sc_pair = self._try_single_call_gemini(trimmed, mode, settings_snap=settings_snap)
                    if sc_pair is not None:
                        combined_stt, proc_res = sc_pair
                        self._set_last_transcript_state(
                            combined_stt,
                            local_only=eff_local_only,
                            target_hwnd=eff_hwnd,
                            target_proc_name=eff_proc,
                        )
                        self.overlay.hide_progress()
                        return self._finalize_injection(
                            proc_res=proc_res,
                            stt_res=combined_stt,
                            mode=mode,
                            t_start=t_start,
                            audio_s=audio_s,
                            vad_s=vad_s,
                            stt_s=combined_stt.ms / 1000.0,
                            target_hwnd=eff_hwnd,
                            target_proc_name=eff_proc,
                            settings_snap=settings_snap,
                            allow_focus_restore=allow_focus_restore,
                        )

                # Resolve ordered incremental segments, retrying any chunk that failed transiently mid-dictation
                resolved_prior: list[TranscriptResult] = []
                last_stt_error: STTError | None = None
                for item in raw_prior:
                    if isinstance(item, TranscriptResult):
                        audio_s += item.audio_seconds
                        resolved_prior.append(item)
                    elif item.transcript is not None:
                        audio_s += item.transcript.audio_seconds
                        resolved_prior.append(item.transcript)
                    elif item.failed_audio is not None and item.failed_audio.size > 0:
                        audio_s += float(item.failed_audio.size / SAMPLE_RATE)
                        self.overlay.show_progress("Transcribing…", delay_ms=150)
                        prev_tail = resolved_prior[-1].text if resolved_prior else ""
                        v_prompt = build_vocab_prompt(self._vocab_prompt_list(), context_tail=prev_tail)
                        t_retry = time.perf_counter()
                        try:
                            retry_stt = self.stt_router.transcribe(
                                item.failed_audio,
                                vocab_prompt=v_prompt,
                                force_local=eff_local_only,
                                sample_rate=SAMPLE_RATE,
                            )
                        except STTError as exc:
                            last_stt_error = exc
                            logger.warning("Incremental retry STT failed (continuing with remaining segments): %s", exc)
                            continue
                        stt_s += time.perf_counter() - t_retry
                        if retry_stt.text.strip():
                            resolved_prior.append(retry_stt)

                if trimmed.size > 0:
                    self.overlay.show_progress("Transcribing…", delay_ms=150)
                    prev_tail = resolved_prior[-1].text if resolved_prior else ""
                    v_prompt = build_vocab_prompt(self._vocab_prompt_list(), context_tail=prev_tail)
                    t_stt = time.perf_counter()
                    try:
                        rem_stt = self.stt_router.transcribe(
                            trimmed,
                            vocab_prompt=v_prompt,
                            force_local=eff_local_only,
                            sample_rate=SAMPLE_RATE,
                        )
                    except STTError as exc:
                        last_stt_error = exc
                        if not resolved_prior:
                            raise
                        logger.warning("Final tail STT failed; preserving %d prior incremental segment(s): %s", len(resolved_prior), exc)
                    else:
                        stt_s += time.perf_counter() - t_stt
                        if rem_stt.text.strip():
                            resolved_prior.append(rem_stt)

                if not resolved_prior:
                    if last_stt_error is not None:
                        raise last_stt_error
                    self.overlay.hide_progress()
                    self._update_tray_idle_badge()
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

                if last_stt_error is not None:
                    self._notify_user(
                        "Partial transcript used — an audio segment failed STT",
                        color="#f59e0b",
                    )

                combined_stt = TranscriptResult(
                    text=" ".join(p.text.strip() for p in resolved_prior if p.text.strip()).strip(),
                    segments=[s for p in resolved_prior for s in p.segments],
                    word_confidences=[w for p in resolved_prior for w in p.word_confidences],
                    backend=resolved_prior[-1].backend,
                    model=resolved_prior[-1].model,
                    ms=sum(p.ms for p in resolved_prior),
                    audio_seconds=audio_s,
                )
                self._set_last_transcript_state(
                    combined_stt,
                    local_only=eff_local_only,
                    target_hwnd=eff_hwnd,
                    target_proc_name=eff_proc,
                )

            if not combined_stt.text.strip():
                self.overlay.hide_progress()
                self._update_tray_idle_badge()
                self._notify_user("No speech detected", color="#f59e0b")
                return None

            if settings_snap.debug_log_text and not eff_local_only:
                logger.info("Raw transcript (%d chars): %r", len(combined_stt.text), combined_stt.text)

            stt_signals = compute_stt_signals(
                combined_stt,
                low_confidence_logprob=settings_snap.stt.low_confidence_logprob,
            )

            self.overlay.show_progress(MODE_PROGRESS_TEXT.get(mode, "Cleaning…"), delay_ms=150)
            proc_res = self.engine.process(
                combined_stt.text,
                mode=mode,
                extra_signals=stt_signals,
                local_only=eff_local_only,
            )
        except STTError as exc:
            self.overlay.hide_progress()
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            logger.warning("STT failed: %s", exc)
            return None
        finally:
            self.overlay.hide_progress()

        return self._finalize_injection(
            proc_res=proc_res,
            stt_res=combined_stt,
            mode=mode,
            t_start=t_start,
            audio_s=audio_s,
            vad_s=vad_s,
            stt_s=stt_s,
            target_hwnd=eff_hwnd,
            target_proc_name=eff_proc,
            settings_snap=settings_snap,
            allow_focus_restore=allow_focus_restore,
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
        target_hwnd: int,
        target_proc_name: str,
        settings_snap: AppSettings | None = None,
        allow_focus_restore: bool = False,
    ) -> ProcessResult:
        eff_settings = settings_snap or self.settings
        pasted_ok, paste_ms = inject_text(
            text=proc_res.output,
            target_hwnd=target_hwnd,
            process_name=target_proc_name,
            settings=eff_settings,
            on_notice=self._notify_user,
            allow_focus_restore=allow_focus_restore,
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

        with self._telemetry_lock:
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
            target_proc_name,
        )
        return proc_res

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            job: UtteranceJob | None = None
            with self._busy_lock:
                if not self._work_queue.empty():
                    with contextlib.suppress(queue.Empty):
                        job = self._work_queue.get_nowait()
                        self._is_busy = True
                if job is None:
                    self._work_event.clear()
            if job is None:
                self._work_event.wait(timeout=0.2)
                continue

            try:
                prior: list[TranscriptResult | IncrementalSegment] = list(job.prior_segments)
                if job.inc_thread is not None and job.inc_thread.is_alive():
                    # Wait for any in-flight incremental STT HTTP call (incl. Groq->Gemini failover)
                    job.inc_thread.join(timeout=12.0)
                    if job.inc_thread.is_alive():
                        logger.warning(
                            "Incremental STT thread still running after 12s timeout; earlier speech segment may be omitted."
                        )
                        self._notify_user(
                            "Earlier speech segment timed out — continuing with remaining audio",
                            color="#f59e0b",
                        )
                if job.inc_lock is not None:
                    with job.inc_lock:
                        prior.extend(job.inc_results)
                else:
                    prior.extend(job.inc_results)

                self.process_utterance(
                    audio=job.audio,
                    mode=job.mode,
                    prior_segments=prior,
                    is_rerun=(job.kind == "rerun"),
                    target_hwnd=job.target_hwnd,
                    target_proc_name=job.target_proc_name,
                    target_local_only=job.target_local_only,
                    allow_focus_restore=(job.kind == "rerun" and job.from_tray),
                )
            except Exception:
                logger.exception("Unhandled error during utterance processing")
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
            finally:
                with self._busy_lock:
                    self._is_busy = False
                self._work_queue.task_done()

    def run(self) -> None:
        logger.info("Starting VoicePrompt AI v1.1.0 (active_mode=%s)...", self.active_mode)
        self.overlay.start(wait_ready=True)
        run_first_run_wizard_if_needed(
            force=False,
            config_path=self.config_path,
            on_saved=self.reload_all,
            before_config_write=lambda: self.watcher.suppress_file("config.yaml"),
            ui_runner=self.overlay.run_on_ui_thread,
            wait=True,
        )
        self.tray.start()
        self.watcher.start()
        self.recorder.ensure_stream()
        self.hotkeys.start()

        # Warm provider connections in background at startup (§4.7)
        if self.settings.privacy.allow_cloud_text:
            threading.Thread(target=self.engine.warmup, daemon=True, name="startup-warmup").start()

        worker = threading.Thread(target=self._worker_loop, daemon=True, name="voice-worker")
        self._worker_thread = worker
        worker.start()

        try:
            while not self._shutdown_done.wait(timeout=0.5):
                pass
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received; shutting down.")
        finally:
            self.stop()

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopping:
                return
            self._stopping = True
        try:
            # Signal worker & incremental loops to stop BEFORE closing routers/clients
            self._stop_event.set()
            self._work_event.set()
            self._session_inc_stop.set()
            self.hotkeys.stop()
            self._ptt_executor.shutdown(wait=False, cancel_futures=True)
            self.recorder.cancel()
            self.recorder.close_stream()
            worker = self._worker_thread
            if worker is not None and worker.is_alive() and worker is not threading.current_thread():
                worker.join(timeout=2.0)
            self.watcher.stop()
            self.overlay.stop()
            self.tray.stop()
            self.stt_router.close()
            self.engine.close()
            logger.info("VoicePrompt AI stopped cleanly.")
        finally:
            # Signal main loop to exit AFTER teardown finishes so daemon tray thread isn't killed mid-stop
            self._shutdown_done.set()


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


__all__ = [
    "IncrementalSegment",
    "KeyRedactingFormatter",
    "SingleInstanceLock",
    "UtteranceJob",
    "VoicePromptOrchestrator",
    "check_clean_guard",
    "main",
    "setup_logging",
]

if __name__ == "__main__":
    raise SystemExit(main())
