"""
`affiner/main.py` — Unified entry point and background orchestrator for Affiner.
Combines selected-text refinement and push-to-talk voice dictation behind:
  - 1 single-instance Win32 mutex (`Global\\Affiner_SingleInstance_Mutex`)
  - 1 rotating log (`%APPDATA%\\Affiner\\logs\\affiner.log`) with automatic key redaction
  - 1 tray icon, 1 `config.yaml` + `state.json`, 1 active Mode 1/2/3 state
  - 1 shared `ConnectionManager`, `RateLimiter`, and `OpenAICompatibleBackend`
  - 1 worker queue serializing text refine, undo, voice transcription, and re-run jobs
"""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

import numpy as np

from affiner.audio_recorder import AudioRecorder
from affiner.capture_inject import (
    UndoManager,
    capture_selection,
    get_foreground_window_info,
    inject_text,
    perform_undo,
    restore_clipboard,
)
from affiner.config import (
    AppSettings,
    get_affiner_appdata_dir,
    get_user_config_dir,
    load_app_settings,
    save_state_field,
)
from affiner.hotkeys import AffinerHotkeyManager, HotkeyEvent
from affiner.incremental import IncrementalSegment, run_incremental_stt_loop
from affiner.stt import (
    STTError,
    STTRouter,
    TranscriptResult,
    build_vocab_prompt,
    compute_stt_signals,
)
from affiner.tray_app import TrayApp
from affiner.typo import TypoEngine
from affiner.vad import SAMPLE_RATE, VADProcessor
from affiner.wizard import run_setup_dialog_if_needed
from promptcore.desktop.overlay import StatusOverlay
from promptcore.desktop.runtime import KeyRedactingFormatter
from promptcore.desktop.runtime import SingleInstanceLock as _SharedSingleInstanceLock
from promptcore.desktop.runtime import setup_logging as _shared_setup_logging
from promptcore.desktop.sounds import SoundPlayer
from promptcore.desktop.win32_process import cancel_pending_clipboard_restore
from promptcore.llm.net import ConnectionManager
from promptcore.llm.openai_compat import OpenAICompatibleBackend
from promptcore.llm.rate_limiter import RateLimiter
from promptcore.prompt_engine import ProcessResult, PromptEngine
from promptcore.prompts.builder import ModeName
from promptcore.rules.shorthand import load_shorthand_file
from promptcore.secrets import clear_cache as clear_secret_cache
from promptcore.vocab import Vocabulary

logger = logging.getLogger("affiner")

MUTEX_NAME: Final[str] = "Global\\Affiner_SingleInstance_Mutex"

MODE_CYCLE_ORDER: Final[tuple[ModeName, ...]] = (
    "clean_only",
    "clean_plus_improved",
    "structured_json",
)

MODE_LABELS: Final[dict[ModeName, str]] = {
    "clean_only": "Mode 1: Clean Only",
    "clean_plus_improved": "Mode 2: Enhanced Prompt",
    "structured_json": "Mode 3: Structured JSON",
}

MODE_PROGRESS_TEXT: Final[dict[ModeName, str]] = {
    "clean_only": "Cleaning…",
    "clean_plus_improved": "Enhancing…",
    "structured_json": "Structuring JSON…",
}


def setup_logging() -> Path:
    return _shared_setup_logging(get_affiner_appdata_dir(), "affiner.log")


class SingleInstanceLock(_SharedSingleInstanceLock):
    """Acquires a named Win32 mutex so only one instance of Affiner runs at a time."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        super().__init__(name=name)


@dataclass(frozen=True)
class _LastTranscriptState:
    """Atomic immutable snapshot of the last transcript and its privacy/window metadata."""

    transcript: TranscriptResult | None = None
    local_only: bool = False
    target_hwnd: int = 0
    target_proc_name: str = ""


@dataclass
class _WorkJob:
    """Queued unit of work processed sequentially on the single worker thread."""

    kind: Literal["refine_text", "undo", "utterance", "rerun"]
    mode: ModeName = "clean_only"
    audio: np.ndarray | None = None
    prior_segments: list[IncrementalSegment] = field(default_factory=list)
    inc_thread: threading.Thread | None = None
    inc_results: list[IncrementalSegment] = field(default_factory=list)
    inc_lock: threading.Lock = field(default_factory=threading.Lock)
    target_hwnd: int = 0
    target_proc_name: str = ""
    target_local_only: bool = False
    from_tray: bool = False


class AffinerOrchestrator:
    """
    Unified orchestrator coordinating global hotkeys, selection capture, voice recording,
    VAD, STT routing, typed & transcript `PromptEngine` instances, clipboard paste,
    undo, overlay pill, and system tray.
    """

    def __init__(
        self,
        project_dir: Path | None = None,
        *,
        cli_notices_stderr: bool = False,
        lazy_typo_load: bool = True,
    ) -> None:
        self.project_dir = project_dir or get_user_config_dir()
        self._cli_notices_stderr = cli_notices_stderr
        self.config_path = self.project_dir / "config.yaml"
        self.state_path = self.project_dir / "state.json"
        self.vocab_path = self.project_dir / "vocabulary.txt"
        self.shorthand_path = self.project_dir / "shorthand.txt"
        self.log_path = setup_logging()

        self.settings: AppSettings = load_app_settings(self.config_path, state_path=self.state_path)
        self.active_mode: ModeName = self.settings.modes.default
        self._last_telemetry: dict[str, str] = {}
        self._telemetry_lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._last_transcript_lock = threading.Lock()
        self._last_transcript_state = _LastTranscriptState()

        self.overlay = StatusOverlay(
            enabled=self.settings.ui.overlay,
            use_caret=True,
            progress_auto_hide_ms=8000,
            thread_name="affiner-overlay",
        )
        self.sounds = SoundPlayer(
            enabled=self.settings.ui.sounds,
            done_sound=self.settings.ui.done_sound,
        )
        self.undo_mgr = UndoManager()

        vocab = Vocabulary.from_file(self.vocab_path)
        shorthand_keys = set(load_shorthand_file(self.shorthand_path).keys())
        self.typo_engine = TypoEngine(
            extra_dictionaries=self.settings.typo.extra_dictionaries,
            vocab=vocab,
            shorthand_keys=shorthand_keys,
            enabled=self.settings.typo.enabled,
            lazy_load=lazy_typo_load,
            pickle_cache_path=get_affiner_appdata_dir() / "symspell.json",
        )

        # Shared HTTP pool, backend, and daily counter across Text, Voice LLM, and Groq STT
        base_urls = {
            name: cfg.base_url
            for name, cfg in self.settings.providers.items()
            if cfg.base_url
        }
        self.conn_manager = ConnectionManager(base_urls=base_urls)
        self.rate_limiter = RateLimiter()
        self.llm_backend = OpenAICompatibleBackend(conn_manager=self.conn_manager)

        self.text_engine = PromptEngine(
            settings=self.settings,
            input_type="typed",
            vocab_path=self.vocab_path,
            shorthand_path=self.shorthand_path,
            backend=self.llm_backend,
            rate_limiter=self.rate_limiter,
            typo_hook=self.typo_engine.process_masked_text if self.settings.typo.enabled else None,
            on_notice=self._notify_user,
        )
        self.voice_engine = PromptEngine(
            settings=self.settings,
            input_type="transcript",
            vocab_path=self.vocab_path,
            backend=self.llm_backend,
            rate_limiter=self.rate_limiter,
            on_notice=self._notify_user,
        )

        self.vad = VADProcessor(use_silero=True)
        self.stt_router = STTRouter(
            settings=self.settings,
            rate_limiter=self.rate_limiter,
            conn_manager=self.conn_manager,
            on_notice=self._notify_user,
        )
        self.recorder = AudioRecorder(
            config=self.settings.recording,
            on_level=self.overlay.update_level,
            on_error=lambda msg: self._notify_user(msg, color="#ef4444"),
        )

        # Active voice recording session state
        self._session_lock = threading.Lock()
        self._session_mode: ModeName = self.active_mode
        self._target_hwnd: int = 0
        self._target_proc_name: str = ""
        self._target_local_only: bool = False
        self._inc_stop = threading.Event()
        self._inc_thread: threading.Thread | None = None
        self._inc_results: list[IncrementalSegment] = []
        self._inc_lock = threading.Lock()

        self._work_queue: queue.Queue[_WorkJob] = queue.Queue()
        self._ui_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="affiner-ui")
        self._busy_lock = threading.Lock()
        self._is_busy = False
        self._pending_jobs = 0
        self._stop_lock = threading.Lock()
        self._stopping = False
        self._stop_event = threading.Event()
        self._shutdown_done = threading.Event()
        self._worker_thread: threading.Thread | None = None

        self.hotkeys = AffinerHotkeyManager(
            hotkeys_cfg=self.settings.hotkeys,
            on_trigger=self._on_hotkey_event,
            voice_enabled=self.settings.voice.enabled,
            on_warning=self._notify_user,
        )
        self.tray = TrayApp(
            get_active_mode=lambda: self.active_mode,
            set_active_mode=self.set_active_mode,
            is_voice_enabled=lambda: self.settings.voice.enabled,
            toggle_voice_enabled=self.toggle_voice_enabled,
            get_stt_profile=lambda: self.settings.stt.profile,
            set_stt_profile=self.set_stt_profile,
            get_last_telemetry=self._get_last_telemetry_snapshot,
            get_daily_usage=self.rate_limiter.get_daily_summary,
            get_privacy_flags=lambda: (
                self.settings.privacy.allow_cloud_text,
                self.settings.stt.allow_cloud_audio,
            ),
            toggle_allow_cloud_text=self._toggle_allow_cloud_text,
            toggle_allow_cloud_audio=self._toggle_allow_cloud_audio,
            is_paused=lambda: self.hotkeys.paused,
            toggle_pause=lambda: self.hotkeys.set_paused(not self.hotkeys.paused),
            on_undo=lambda: self._work_queue.put(_WorkJob(kind="undo", from_tray=True)),
            on_rerun_last=lambda: self.trigger_rerun_last(from_tray=True),
            on_reload=self.reload_all,
            on_quit=self.stop,
            config_path=self.config_path,
            vocab_path=self.vocab_path,
            log_path=self.log_path,
            ui_runner=self.overlay.run_on_ui_thread,
            pause_recorder=self._pause_recorder_for_mic_test,
            resume_recorder=self._resume_recorder_after_mic_test,
            get_hotkeys=self._get_hotkeys_snapshot,
        )

    # ---- Snapshots & helpers ----

    def _get_hotkeys_snapshot(self) -> dict[str, str]:
        with self._reload_lock:
            hk = self.settings.hotkeys
            return {
                "refine_selection": hk.refine_selection,
                "mode_1": hk.mode_1,
                "mode_2": hk.mode_2,
                "mode_3": hk.mode_3,
                "cycle_mode": hk.cycle_mode,
                "undo_last": hk.undo_last,
                "push_to_talk": hk.push_to_talk,
                "toggle_record": hk.toggle_record,
                "rerun_last": hk.rerun_last,
            }

    def _get_last_telemetry_snapshot(self) -> dict[str, str]:
        with self._telemetry_lock:
            return dict(self._last_telemetry)

    def _pause_recorder_for_mic_test(self) -> None:
        if not self.recorder.is_recording:
            self.recorder.close_stream()

    def _resume_recorder_after_mic_test(self) -> None:
        if self.settings.voice.enabled and not self._stop_event.is_set():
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

    def _notify_user(self, message: str, color: str = "#f59e0b") -> None:
        logger.info("Notice: %s", message)
        if self._cli_notices_stderr:
            print(message, file=sys.stderr)
        self.overlay.show_toast(message, duration_ms=1500, color=color)

    def _update_tray_idle_badge(self) -> None:
        with self._reload_lock:
            cloud_text = self.settings.privacy.allow_cloud_text
            cloud_audio = self.settings.stt.allow_cloud_audio
        with self._busy_lock:
            busy_now = self._is_busy
        if not busy_now and not self.recorder.is_recording:
            self.tray.set_state("idle" if (cloud_text or cloud_audio) else "offline")

    # ---- Mode, Voice & Privacy toggles ----

    def set_active_mode(self, mode: str) -> None:
        if mode not in MODE_LABELS:
            return
        with self._reload_lock:
            self.active_mode = mode  # type: ignore[assignment]
            self.settings.modes.default = self.active_mode
            save_state_field(self.state_path, "modes", "default", self.active_mode)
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
            save_state_field(self.state_path, "modes", "default", next_mode)
        self.sounds.play_mode_switch(next_mode)
        self.overlay.show_toast(MODE_LABELS[next_mode], duration_ms=1100, color="#3b82f6")
        logger.info("Active mode switched to: %s", next_mode)
        return next_mode

    def toggle_voice_enabled(self) -> None:
        with self._reload_lock:
            new_val = not self.settings.voice.enabled
            self.settings.voice.enabled = new_val
            save_state_field(self.state_path, "voice", "enabled", new_val)
            hotkeys_cfg = self.settings.hotkeys
        if not new_val:
            if self.recorder.is_recording:
                self.stop_recording_session(cancel=True)
            self.recorder.close_stream()
        else:
            threading.Thread(target=self.recorder.ensure_stream, daemon=True, name="mic-open").start()
        self.hotkeys.reload(hotkeys_cfg, voice_enabled=new_val)
        self._notify_user(
            "Voice dictation enabled" if new_val else "Voice dictation disabled (text-only mode)",
            color="#10b981" if new_val else "#3b82f6",
        )

    def set_stt_profile(self, profile: str) -> None:
        if profile not in ("stt_cloud", "stt_cloud_only", "stt_local_light", "stt_local_accurate"):
            return
        with self._reload_lock:
            self.settings.stt.profile = profile  # type: ignore[assignment]
            save_state_field(self.state_path, "stt", "profile", profile)
            is_cloud_prof = profile in ("stt_cloud", "stt_cloud_only")
            self.settings.stt.allow_cloud_audio = is_cloud_prof
            save_state_field(self.state_path, "stt", "allow_cloud_audio", is_cloud_prof)
            self.stt_router.update_settings(self.settings)
        self._update_tray_idle_badge()
        self._notify_user(f"STT Profile: {profile}", color="#3b82f6")

    def _toggle_allow_cloud_text(self) -> None:
        with self._reload_lock:
            new_val = not self.settings.privacy.allow_cloud_text
            self.settings.privacy.allow_cloud_text = new_val
            save_state_field(self.state_path, "privacy", "allow_cloud_text", new_val)
        self._update_tray_idle_badge()
        self._notify_user(
            "Cloud LLMs enabled" if new_val else "Local rules-only text mode",
            color="#10b981" if new_val else "#3b82f6",
        )

    def _toggle_allow_cloud_audio(self) -> None:
        with self._reload_lock:
            new_val = not self.settings.stt.allow_cloud_audio
            self.settings.stt.allow_cloud_audio = new_val
            save_state_field(self.state_path, "stt", "allow_cloud_audio", new_val)
        self._update_tray_idle_badge()
        self._notify_user(
            "Cloud STT enabled" if new_val else "Local-only STT mode active",
            color="#10b981" if new_val else "#3b82f6",
        )

    def reload_all(self) -> None:
        """Reload `config.yaml`, `state.json`, `vocabulary.txt`, and `shorthand.txt`."""
        hotkeys_to_reload = None
        voice_flag_to_reload: bool | None = None
        with self._reload_lock:
            new_settings = load_app_settings(
                self.config_path,
                state_path=self.state_path,
                on_error=lambda msg: self._notify_user(msg, color="#ef4444"),
                fallback=self.settings,
            )
            old_hotkeys = self.settings.hotkeys
            old_voice_enabled = self.settings.voice.enabled
            old_default_mode = self.settings.modes.default
            clear_secret_cache()
            self.settings = new_settings
            if new_settings.modes.default != old_default_mode:
                self.active_mode = new_settings.modes.default

            vocab = Vocabulary.from_file(self.vocab_path)
            shorthand_map = load_shorthand_file(self.shorthand_path)

            for eng in (self.text_engine, self.voice_engine):
                eng.settings = new_settings
                eng.sync_base_urls()
                eng.router.settings = new_settings
                eng.router.reset_state()
                eng.pipeline.vocab = vocab
                eng.pipeline.sentence_punctuation = new_settings.modes.sentence_punctuation
                eng.cache.clear()

            self.text_engine.pipeline.shorthand_map = shorthand_map
            self.typo_engine.set_enabled(
                new_settings.typo.enabled,
                extra_dictionaries=new_settings.typo.extra_dictionaries,
            )
            self.typo_engine.refresh_vocabulary(vocab, shorthand_keys=set(shorthand_map.keys()))
            self.text_engine.typo_hook = (
                self.typo_engine.process_masked_text if new_settings.typo.enabled else None
            )

            self.stt_router.update_settings(new_settings)
            self.recorder.update_config(new_settings.recording)
            if not new_settings.voice.enabled:
                self.recorder.close_stream()

            self.overlay.enabled = new_settings.ui.overlay
            self.sounds.enabled = new_settings.ui.sounds
            self.sounds.done_sound = new_settings.ui.done_sound

            if new_settings.hotkeys != old_hotkeys or new_settings.voice.enabled != old_voice_enabled:
                hotkeys_to_reload = new_settings.hotkeys
                voice_flag_to_reload = new_settings.voice.enabled

        if hotkeys_to_reload is not None:
            self.hotkeys.reload(hotkeys_to_reload, voice_enabled=voice_flag_to_reload)
        self._update_tray_idle_badge()
        logger.info("Configuration reload complete.")

    # ---- Hotkey dispatch ----

    def _prewarm_text_if_allowed(self, target_mode: ModeName, cur_settings: AppSettings) -> None:
        if not cur_settings.privacy.allow_cloud_text:
            return
        _, fg_proc, _ = get_foreground_window_info()
        if not cur_settings.is_app_excluded(fg_proc):
            self.text_engine.prewarm(target_mode)

    def _try_reserve_job(self, busy_message: str) -> bool:
        with self._busy_lock:
            if self._is_busy or self._pending_jobs > 0:
                self.overlay.show_toast(busy_message, duration_ms=700, color="#f59e0b")
                return False
            self._pending_jobs += 1
            return True

    def _on_hotkey_event(self, event: HotkeyEvent) -> None:
        if event.action == "cycle_mode":
            self._ui_executor.submit(self.cycle_active_mode)
            return
        if event.action == "undo_last":
            self._work_queue.put(_WorkJob(kind="undo", from_tray=False))
            return
        if event.action in ("refine_selection", "mode_1", "mode_2", "mode_3"):
            target_mode: ModeName = (event.mode or self.active_mode)  # type: ignore[assignment]
            with self._reload_lock:
                cur_settings = self.settings
            if cur_settings.privacy.allow_cloud_text:
                self._ui_executor.submit(self._prewarm_text_if_allowed, target_mode, cur_settings)
            if self._try_reserve_job("Busy refining…"):
                self._work_queue.put(_WorkJob(kind="refine_text", mode=target_mode))
            return

        # Voice actions
        if not self.settings.voice.enabled:
            return
        if event.action == "rerun_last":
            self._ui_executor.submit(self.trigger_rerun_last)
            return
        if event.action == "ptt_start":
            self._ui_executor.submit(
                self.start_recording_session,
                event.mode,
                event.generation,
            )
            return
        if event.action == "ptt_stop":
            self._ui_executor.submit(self.stop_recording_session, False)
            return
        if event.action == "ptt_cancel":
            self._ui_executor.submit(self.stop_recording_session, True)
            return
        if event.action == "toggle_record":
            self._ui_executor.submit(self._handle_toggle_record)

    def _handle_toggle_record(self) -> None:
        if self.recorder.is_recording:
            self.stop_recording_session(cancel=False)
        else:
            self.start_recording_session(mode_override=None)

    # ---- Text pipeline ----

    def handle_text_trigger(self, mode: ModeName, *, sync_restore: bool = False) -> ProcessResult | None:
        """Execute a single `capture -> text_engine.process -> inject_text` cycle."""
        t_trigger = time.perf_counter()
        with self._reload_lock:
            settings_snap = self.settings
        cap = capture_selection(settings_snap)

        if cap.is_elevated:
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            self._notify_user("Run Affiner as admin to use in this window", color="#ef4444")
            return None

        if cap.empty:
            self._notify_user("No text selected", color="#f59e0b")
            return None

        if cap.truncated:
            restore_clipboard(cap.backup)
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            orig_len = cap.original_length or len(cap.text)
            self._notify_user(
                f"Selection too long ({orig_len:,} > {settings_snap.capture.max_chars:,} chars); aborted",
                color="#ef4444",
            )
            return None

        if settings_snap.debug_log_text and not cap.local_only:
            logger.info("Captured text (%d chars): %r", len(cap.text), cap.text)

        self.tray.set_state("processing")
        self.overlay.show_progress(MODE_PROGRESS_TEXT.get(mode, "Cleaning…"), delay_ms=150)

        try:
            proc_res = self.text_engine.process(
                cap.text,
                mode=mode,
                local_only=cap.local_only,
            )
        except Exception:
            restore_clipboard(cap.backup)
            raise
        finally:
            self.overlay.hide_progress()

        paste_output = proc_res.output
        if cap.had_trailing_newline and paste_output and not paste_output.endswith("\n"):
            paste_output = f"{paste_output}\n"

        pasted_ok, paste_ms = inject_text(
            text=paste_output,
            target_hwnd=cap.hwnd,
            process_name=cap.process_name,
            settings=settings_snap,
            on_notice=self._notify_user,
            backup=cap.backup,
            sync_restore=sync_restore,
            local_only=cap.local_only,
        )

        if pasted_ok:
            if not cap.local_only:
                orig_for_undo = f"{cap.text}\n" if cap.had_trailing_newline else cap.text
                self.undo_mgr.record(
                    original_text=orig_for_undo,
                    replaced_text=paste_output,
                    hwnd=cap.hwnd,
                    process_name=cap.process_name,
                )
            self.tray.set_state(
                "offline" if proc_res.path == "fallback" else "done",
                flash_back_ms=1500 if proc_res.path == "fallback" else 900,
            )
            self.sounds.play_done()
        else:
            self._update_tray_idle_badge()

        if proc_res.notice:
            self._notify_user(proc_res.notice, color="#3b82f6")

        total_s = time.perf_counter() - t_trigger
        with self._telemetry_lock:
            self._last_telemetry[f"text:{mode}"] = (
                f"{proc_res.provider}/{proc_res.model} ({proc_res.path}, {total_s * 1000:.0f} ms)"
            )
        logger.info(
            "text capture=%.3fs rules=%.3fs llm=%.3fs path=%s provider=%s paste=%.3fs total=%.3fs mode=%s app=%s",
            cap.capture_ms / 1000.0,
            proc_res.timings.get("rules_s", 0.0),
            proc_res.timings.get("llm_s", 0.0),
            proc_res.path,
            proc_res.provider,
            paste_ms / 1000.0,
            total_s,
            mode,
            cap.process_name,
        )
        return proc_res

    # ---- Voice recording & pipeline ----

    def _vocab_prompt_list(self) -> list[str]:
        return self.voice_engine.pipeline.vocab.prioritized_terms()

    def _incremental_stt_worker(
        self,
        stop_event: threading.Event,
        results: list[IncrementalSegment],
        results_lock: threading.Lock,
        force_local: bool,
        session_id: int,
    ) -> None:
        run_incremental_stt_loop(
            stop_event=stop_event,
            results=results,
            results_lock=results_lock,
            force_local=force_local,
            session_id=session_id,
            recorder=self.recorder,
            vad=self.vad,
            stt_router=self.stt_router,
            get_stt_config=lambda: self.settings.stt,
            get_vocab_terms=self._vocab_prompt_list,
        )

    def start_recording_session(
        self,
        mode_override: str | None = None,
        ptt_generation: int | None = None,
    ) -> None:
        with self._session_lock:
            if self.recorder.is_recording:
                return
            if ptt_generation is not None and not self.hotkeys.is_ptt_generation_active(ptt_generation):
                return
            with self._busy_lock:
                if self._is_busy or self._pending_jobs > 0:
                    self.overlay.show_toast("Busy processing…", duration_ms=700, color="#f59e0b")
                    return

            with self._reload_lock:
                cur_settings = self.settings
                base_mode = self.active_mode

            hwnd, proc_name, is_elevated = get_foreground_window_info()
            if is_elevated:
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
                self._notify_user("Run Affiner as admin to dictate into this window", color="#ef4444")
                return

            self._target_hwnd = hwnd
            self._target_proc_name = proc_name
            self._target_local_only = cur_settings.is_app_excluded(proc_name)
            self._session_mode = (
                mode_override if mode_override in MODE_LABELS else base_mode  # type: ignore[assignment]
            )

            if not self.recorder.start(require_stream=True):
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
                self._notify_user("Microphone unavailable — check audio device", color="#ef4444")
                return
            session_id = self.recorder.current_session_id

            if not self._target_local_only:
                self.stt_router.prewarm(force_local=False)
                if cur_settings.privacy.allow_cloud_text:
                    self.voice_engine.prewarm(self._session_mode)

            self._inc_stop = threading.Event()
            self._inc_results = []
            self._inc_lock = threading.Lock()
            if cur_settings.stt.incremental:
                self._inc_thread = threading.Thread(
                    target=self._incremental_stt_worker,
                    args=(
                        self._inc_stop,
                        self._inc_results,
                        self._inc_lock,
                        self._target_local_only,
                        session_id,
                    ),
                    daemon=True,
                    name="incremental-stt",
                )
                self._inc_thread.start()
            else:
                self._inc_thread = None

            self.sounds.play_record_start()
            self.tray.set_state("recording")
            self.overlay.show_recording(MODE_LABELS.get(self._session_mode, "Listening…"))

    def stop_recording_session(self, cancel: bool = False) -> None:
        with self._session_lock:
            if not self.recorder.is_recording:
                return

            self._inc_stop.set()
            inc_thread = self._inc_thread
            inc_results = self._inc_results
            inc_lock = self._inc_lock
            self._inc_thread = None
            target_hwnd = self._target_hwnd
            target_proc_name = self._target_proc_name
            target_local_only = self._target_local_only
            session_mode = self._session_mode

            if cancel:
                self.recorder.cancel()
                self.overlay.hide_progress()
                self._update_tray_idle_badge()
                return

            audio = self.recorder.stop(apply_post_roll=True)
            self.sounds.play_record_stop()
            self.overlay.hide_progress()

        if audio.size == 0 and inc_thread is None:
            self._update_tray_idle_badge()
            return

        if not self._try_reserve_job("Busy processing…"):
            return

        self._work_queue.put(
            _WorkJob(
                kind="utterance",
                mode=session_mode,
                audio=audio,
                inc_thread=inc_thread,
                inc_results=inc_results,
                inc_lock=inc_lock,
                target_hwnd=target_hwnd,
                target_proc_name=target_proc_name,
                target_local_only=target_local_only,
            )
        )

    def trigger_rerun_last(self, *, from_tray: bool = False) -> None:
        state = self._get_last_transcript_state()
        if state.transcript is None or not state.transcript.text.strip():
            self._notify_user("No previous transcript to re-run", color="#f59e0b")
            return

        hwnd, proc_name, is_elevated = get_foreground_window_info()
        if is_elevated:
            self._notify_user("Run Affiner as admin to paste into this window", color="#ef4444")
            return

        if from_tray and proc_name.lower() in ("explorer.exe", "shellexperiencehost.exe", ""):
            target_hwnd = state.target_hwnd
            target_proc_name = state.target_proc_name
        else:
            target_hwnd = hwnd
            target_proc_name = proc_name

        with self._reload_lock:
            cur_settings = self.settings
            active_mode = self.active_mode
        target_local_only = state.local_only or cur_settings.is_app_excluded(target_proc_name)

        if not self._try_reserve_job("Busy processing…"):
            return

        self._work_queue.put(
            _WorkJob(
                kind="rerun",
                mode=active_mode,
                prior_segments=[IncrementalSegment(transcript=state.transcript)],
                target_hwnd=target_hwnd,
                target_proc_name=target_proc_name,
                target_local_only=target_local_only,
                from_tray=from_tray,
            )
        )

    def process_utterance(
        self,
        audio: np.ndarray | None,
        mode: ModeName,
        prior_segments: Sequence[TranscriptResult | IncrementalSegment] | None = None,
        is_rerun: bool = False,
        *,
        target_hwnd: int | None = None,
        target_proc_name: str | None = None,
        target_local_only: bool | None = None,
        allow_focus_restore: bool = False,
    ) -> ProcessResult | None:
        """Execute `VAD -> STTRouter -> voice_engine.process -> inject_text`."""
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
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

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
                            logger.warning("Incremental retry STT failed: %s", exc)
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
                        logger.warning("Final tail STT failed; preserving prior segment(s): %s", exc)
                    else:
                        stt_s += time.perf_counter() - t_stt
                        if rem_stt.text.strip():
                            resolved_prior.append(rem_stt)

                if not resolved_prior:
                    if last_stt_error is not None:
                        raise last_stt_error
                    self._update_tray_idle_badge()
                    self._notify_user("No speech detected", color="#f59e0b")
                    return None

                if last_stt_error is not None:
                    self._notify_user("Partial transcript used — an audio segment failed STT", color="#f59e0b")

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
            proc_res = self.voice_engine.process(
                combined_stt.text,
                mode=mode,
                extra_signals=stt_signals,
                local_only=eff_local_only,
            )
        except STTError as exc:
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            logger.warning("STT failed: %s", exc)
            return None
        finally:
            self.overlay.hide_progress()

        pasted_ok, paste_ms = inject_text(
            text=proc_res.output,
            target_hwnd=eff_hwnd,
            process_name=eff_proc,
            settings=settings_snap,
            on_notice=self._notify_user,
            local_only=eff_local_only,
            allow_focus_restore=allow_focus_restore,
        )
        if pasted_ok:
            is_local = proc_res.path == "fallback" or combined_stt.backend == "local_light"
            self.tray.set_state("offline" if is_local else "done", flash_back_ms=1500 if is_local else 900)
            self.sounds.play_done()
        else:
            self._update_tray_idle_badge()

        if proc_res.notice:
            self._notify_user(proc_res.notice, color="#3b82f6")

        total_s = time.perf_counter() - t_start
        with self._telemetry_lock:
            self._last_telemetry[f"voice:{mode}"] = (
                f"STT:{combined_stt.backend} + LLM:{proc_res.provider}/{proc_res.model} "
                f"({proc_res.path}, {total_s * 1000:.0f} ms)"
            )
        logger.info(
            "voice audio=%.1fs vad=%.2fs stt=%.2fs(%s) rules=%.3fs llm=%.2fs path=%s paste=%.2fs total=%.2fs mode=%s app=%s",
            audio_s,
            vad_s,
            stt_s,
            combined_stt.backend,
            proc_res.timings.get("rules_s", 0.0),
            proc_res.timings.get("llm_s", 0.0),
            proc_res.path,
            paste_ms / 1000.0,
            total_s,
            mode,
            eff_proc,
        )
        return proc_res

    # ---- Worker & lifecycle ----

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._work_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            is_counted = job.kind != "undo"
            with self._busy_lock:
                self._is_busy = True
                if is_counted and self._pending_jobs > 0:
                    self._pending_jobs -= 1
            try:
                if job.kind == "undo":
                    with self._reload_lock:
                        cur_settings = self.settings
                    perform_undo(
                        self.undo_mgr,
                        cur_settings,
                        on_notice=self._notify_user,
                        allow_focus_restore=job.from_tray,
                    )
                elif job.kind == "refine_text":
                    self.handle_text_trigger(job.mode)
                elif job.kind == "rerun":
                    self.process_utterance(
                        audio=None,
                        mode=job.mode,
                        prior_segments=list(job.prior_segments),
                        is_rerun=True,
                        target_hwnd=job.target_hwnd,
                        target_proc_name=job.target_proc_name,
                        target_local_only=job.target_local_only,
                        allow_focus_restore=job.from_tray,
                    )
                else:
                    if job.inc_thread is not None:
                        job.inc_thread.join(timeout=8.0)
                    with job.inc_lock:
                        prior = list(job.inc_results)
                    if (job.audio is None or job.audio.size == 0) and not prior:
                        self._update_tray_idle_badge()
                    else:
                        self.process_utterance(
                            audio=job.audio,
                            mode=job.mode,
                            prior_segments=prior,
                            is_rerun=False,
                            target_hwnd=job.target_hwnd,
                            target_proc_name=job.target_proc_name,
                            target_local_only=job.target_local_only,
                        )
            except Exception:
                logger.exception("Unhandled error in worker job (%s)", job.kind)
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
            finally:
                with self._busy_lock:
                    self._is_busy = False
                self._work_queue.task_done()

    def run(self) -> None:
        logger.info("Starting Affiner v2.0.0 (mode=%s, voice=%s)...", self.active_mode, self.settings.voice.enabled)
        self.overlay.start(wait_ready=True)
        run_setup_dialog_if_needed(
            force=False,
            config_path=self.config_path,
            on_saved=self.reload_all,
            ui_runner=self.overlay.run_on_ui_thread,
            wait=True,
            pause_recorder=self._pause_recorder_for_mic_test,
            resume_recorder=self._resume_recorder_after_mic_test,
        )
        self.tray.start()
        self.hotkeys.start()

        if self.settings.voice.enabled:
            threading.Thread(target=self.recorder.ensure_stream, daemon=True, name="mic-warmup").start()
        if self.settings.privacy.allow_cloud_text:
            threading.Thread(target=self.text_engine.warmup, daemon=True, name="startup-warmup").start()

        worker = threading.Thread(target=self._worker_loop, daemon=True, name="affiner-worker")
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
            self._stop_event.set()
            self._inc_stop.set()
            self.hotkeys.stop()
            self._ui_executor.shutdown(wait=False, cancel_futures=True)
            self.recorder.cancel()
            self.recorder.close_stream()
            worker = self._worker_thread
            if worker is not None and worker.is_alive() and worker is not threading.current_thread():
                worker.join(timeout=2.0)
            pending_backup = cancel_pending_clipboard_restore()
            if pending_backup is not None:
                restore_clipboard(pending_backup)
            self.overlay.stop()
            self.tray.stop()
            self.stt_router.close()
            self.text_engine.close()
            self.voice_engine.close()
            logger.info("Affiner stopped cleanly.")
        finally:
            self._shutdown_done.set()


def main() -> int:
    parser = argparse.ArgumentParser(description="Affiner — Unified Text & Voice Prompt Refiner")
    parser.add_argument(
        "--once",
        choices=["clean_only", "clean_plus_improved", "structured_json"],
        help="Run a single selected-text capture-process-replace cycle and exit",
    )
    args = parser.parse_args()

    lock = SingleInstanceLock()
    if not lock.acquire():
        print("Affiner is already running in the system tray.", file=sys.stderr)
        return 1

    try:
        app = AffinerOrchestrator(
            cli_notices_stderr=bool(args.once),
            lazy_typo_load=not bool(args.once),
        )
        if args.once:
            try:
                app.handle_text_trigger(args.once, sync_restore=True)
            finally:
                app.stop()
            return 0
        app.run()
        return 0
    finally:
        lock.release()


__all__ = [
    "AffinerOrchestrator",
    "IncrementalSegment",
    "KeyRedactingFormatter",
    "SingleInstanceLock",
    "main",
    "setup_logging",
]

if __name__ == "__main__":
    raise SystemExit(main())
