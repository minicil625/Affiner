"""
`textprompt/main.py` — Main entry point and background orchestrator (Task 1.4, Task 3.5, Task 6.2).
Architecture:
  - Named Win32 single-instance mutex (`Global\\TextPromptAI_SingleInstance_Mutex`)
  - Rotating log in `%APPDATA%\\TextPrompt\\logs\\textprompt.log` with automatic API key redaction
  - Hotkey thread (`RegisterHotKey`) -> `queue.Queue` -> 1 worker thread (capture -> process -> replace)
  - Live `watchdog` hot-reloading of `config.yaml`, `vocabulary.txt`, `shorthand.txt`, and `providers.yaml`
"""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Final

from promptcore.desktop.runtime import KeyRedactingFormatter
from promptcore.desktop.runtime import SingleInstanceLock as _SharedSingleInstanceLock
from promptcore.desktop.runtime import setup_logging as _shared_setup_logging
from promptcore.desktop.win32_process import cancel_pending_clipboard_restore
from promptcore.prompt_engine import ProcessResult, PromptEngine
from promptcore.prompts.builder import ModeName
from promptcore.rules.shorthand import load_shorthand_file
from promptcore.secrets import clear_cache as clear_secret_cache
from promptcore.vocab import Vocabulary
from textprompt.config import (
    AppSettings,
    ConfigWatcher,
    get_textprompt_appdata_dir,
    get_user_config_dir,
    load_app_settings,
    save_config_field,
)
from textprompt.hotkeys import HotkeyEvent, HotkeyManager
from textprompt.injector import UndoManager, perform_undo, replace_selection
from textprompt.overlay import StatusOverlay
from textprompt.sounds import SoundPlayer
from textprompt.text_capture import capture_selection, get_foreground_window_info, restore_clipboard
from textprompt.tray_app import TrayApp
from textprompt.typo import TypoEngine
from textprompt.wizard import run_first_run_wizard_if_needed

logger = logging.getLogger("textprompt")

MUTEX_NAME: Final[str] = "Global\\TextPromptAI_SingleInstance_Mutex"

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
    "clean_plus_improved": "Cleaning & Improving…",
    "structured_json": "Structuring JSON…",
}


def setup_logging() -> Path:
    return _shared_setup_logging(get_textprompt_appdata_dir(), "textprompt.log")


class SingleInstanceLock(_SharedSingleInstanceLock):
    """Acquires a named Win32 mutex so only one instance of TextPrompt AI runs at a time."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        super().__init__(name=name)


class TextPromptOrchestrator:
    """
    Coordinates hotkeys, selection capture, `PromptEngine`, clipboard injection,
    tray state, overlay pill, and live config hot-reload.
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
        self.vocab_path = self.project_dir / "vocabulary.txt"
        self.shorthand_path = self.project_dir / "shorthand.txt"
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
        self.undo_mgr = UndoManager()

        vocab = Vocabulary.from_file(self.vocab_path)
        shorthand_keys = set(load_shorthand_file(self.shorthand_path).keys())
        pickle_cache = get_textprompt_appdata_dir() / "symspell.json"
        self.typo_engine = TypoEngine(
            extra_dictionaries=self.settings.typo.extra_dictionaries,
            vocab=vocab,
            shorthand_keys=shorthand_keys,
            enabled=self.settings.typo.enabled,
            lazy_load=lazy_typo_load,
            pickle_cache_path=pickle_cache,
        )

        self.engine = PromptEngine(
            settings=self.settings,
            input_type="typed",
            vocab_path=self.vocab_path,
            shorthand_path=self.shorthand_path,
            typo_hook=self.typo_engine.process_masked_text if self.settings.typo.enabled else None,
            on_notice=self._notify_user,
        )

        self._work_queue: queue.Queue[HotkeyEvent] = queue.Queue()
        self._ui_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hotkey-ui")
        self._busy_lock = threading.Lock()
        self._is_busy = False
        self._pending_jobs = 0
        self._stop_lock = threading.Lock()
        self._stopping = False
        self._stop_event = threading.Event()
        self._shutdown_done = threading.Event()
        self._worker_thread: threading.Thread | None = None

        self.hotkeys = HotkeyManager(
            hotkeys_cfg=self.settings.hotkeys,
            on_trigger=self._on_hotkey_pressed,
            on_warning=self._notify_user,
        )
        self.tray = TrayApp(
            get_active_mode=lambda: self.active_mode,
            set_active_mode=self.set_active_mode,
            get_last_telemetry=self._get_last_telemetry_snapshot,
            get_daily_usage=self.engine.router.rate_limiter.get_daily_summary,
            get_privacy_flags=lambda: (
                self.settings.privacy.allow_cloud_text,
                self.settings.privacy.exclude_training_providers,
            ),
            toggle_allow_cloud=self._toggle_allow_cloud,
            toggle_exclude_training=self._toggle_exclude_training,
            is_paused=lambda: self.hotkeys.paused,
            toggle_pause=lambda: self.hotkeys.set_paused(not self.hotkeys.paused),
            on_undo=lambda: self._work_queue.put(HotkeyEvent(action="undo_tray", mode=None, timestamp=time.perf_counter())),
            on_reload=self.reload_all,
            on_quit=self.stop,
            config_path=self.config_path,
            vocab_path=self.vocab_path,
            log_path=self.log_path,
            ui_runner=self.overlay.run_on_ui_thread,
            on_vocab_added=self._on_vocabulary_word_added,
            before_vocab_write=lambda: self.watcher.suppress_file("vocabulary.txt"),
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
                "run_active": hk.run_active,
                "mode_1": hk.mode_1,
                "mode_2": hk.mode_2,
                "mode_3": hk.mode_3,
                "cycle_mode": hk.cycle_mode,
                "undo_last": hk.undo_last,
            }

    def _get_last_telemetry_snapshot(self) -> dict[str, str]:
        with self._telemetry_lock:
            return dict(self._last_telemetry)

    def _on_vocabulary_word_added(self, word: str) -> None:
        self.watcher.suppress_file("vocabulary.txt")
        self.reload_all()
        self._notify_user(f"Added '{word}' to vocabulary", color="#10b981")

    def _notify_user(self, message: str, color: str = "#f59e0b") -> None:
        logger.info("Notice: %s", message)
        if self._cli_notices_stderr:
            print(message, file=sys.stderr)
        self.overlay.show_toast(message, duration_ms=1500, color=color)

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

    def _toggle_allow_cloud(self) -> None:
        with self._reload_lock:
            new_val = not self.settings.privacy.allow_cloud_text
            self.settings.privacy.allow_cloud_text = new_val
            self.watcher.suppress_file("config.yaml")
            save_config_field(self.config_path, "privacy", "allow_cloud_text", new_val)
        self.tray.set_state("idle" if new_val else "offline")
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

    def _on_watched_file_changed(self, changed_path: Path) -> None:
        fname = changed_path.name.lower()
        logger.info("Detected change in %s; hot-reloading...", fname)
        self.reload_all()

    def reload_all(self) -> None:
        """Hot-reload `config.yaml`, `vocabulary.txt`, `shorthand.txt`, and `providers.yaml`."""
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

            vocab = Vocabulary.from_file(self.vocab_path)
            shorthand_map = load_shorthand_file(self.shorthand_path)
            self.engine.pipeline.vocab = vocab
            self.engine.pipeline.shorthand_map = shorthand_map
            self.engine.pipeline.sentence_punctuation = new_settings.modes.sentence_punctuation
            self.typo_engine.set_enabled(
                new_settings.typo.enabled,
                extra_dictionaries=new_settings.typo.extra_dictionaries,
            )
            self.typo_engine.refresh_vocabulary(vocab, shorthand_keys=set(shorthand_map.keys()))
            self.engine.typo_hook = (
                self.typo_engine.process_masked_text if new_settings.typo.enabled else None
            )

            self.overlay.enabled = new_settings.ui.overlay
            self.sounds.enabled = new_settings.ui.sounds
            self.sounds.done_sound = new_settings.ui.done_sound

            if new_settings.hotkeys != old_hotkeys:
                hotkeys_to_reload = new_settings.hotkeys

            self.engine.cache.clear()
            idle_state = self.tray.get_idle_state()

        # Reload OS hotkeys & tray badge outside _reload_lock to prevent AB-BA deadlock
        # with _on_hotkey_pressed running on the Win32 hotkey thread.
        if hotkeys_to_reload is not None:
            self.hotkeys.reload(hotkeys_to_reload)
        with self._busy_lock:
            busy_now = self._is_busy
        if not busy_now:
            self.tray.set_state(idle_state)
        logger.info("Hot-reload complete.")

    def _prewarm_if_allowed(self, target_mode: ModeName, cur_settings: AppSettings) -> None:
        if not cur_settings.privacy.allow_cloud_text:
            return
        _, fg_proc, _ = get_foreground_window_info()
        if not cur_settings.is_app_excluded(fg_proc):
            self.engine.prewarm(target_mode)

    def _on_hotkey_pressed(self, event: HotkeyEvent) -> None:
        # Offload UI/disk actions so the Win32 GetMessageW hotkey thread never blocks
        if event.action == "cycle_mode":
            self._ui_executor.submit(self.cycle_active_mode)
            return
        if event.action == "undo_last":
            # Dispatch undo onto worker thread so it never blocks Win32 GetMessageW or races clipboard
            self._work_queue.put(HotkeyEvent(action="undo_last", mode=None, timestamp=event.timestamp))
            return

        target_mode: ModeName = (event.mode or self.active_mode)  # type: ignore[assignment]
        # Pre-warm primary provider off the hotkey thread (§4.7, Task 1.1), respecting privacy & excluded_apps
        with self._reload_lock:
            cur_settings = self.settings
        if cur_settings.privacy.allow_cloud_text:
            self._ui_executor.submit(self._prewarm_if_allowed, target_mode, cur_settings)

        with self._busy_lock:
            if (self._is_busy or self._pending_jobs > 0) and cur_settings.ui.busy_behavior == "ignore":
                self.overlay.show_toast("Busy refining…", duration_ms=700, color="#f59e0b")
                return
            self._pending_jobs += 1

        self._work_queue.put(
            HotkeyEvent(action=event.action, mode=target_mode, timestamp=event.timestamp)
        )

    def handle_trigger_once(self, mode: ModeName, *, sync_restore: bool = False) -> ProcessResult | None:
        """
        Execute a single `capture -> process -> replace` cycle on the worker thread.
        """
        t_trigger = time.perf_counter()
        with self._reload_lock:
            settings_snap = self.settings
        cap = capture_selection(settings_snap)

        if cap.is_elevated:
            self.tray.set_state("error", flash_back_ms=1200)
            self.sounds.play_error()
            self._notify_user("Run TextPrompt as admin to use in this window", color="#ef4444")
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
                f"Selection too long ({orig_len:,} > {settings_snap.capture.max_chars:,} chars); aborted to prevent data loss",
                color="#ef4444",
            )
            return None

        if settings_snap.debug_log_text and not cap.local_only:
            logger.info("Captured text (%d chars): %r", len(cap.text), cap.text)

        self.tray.set_state("refining")
        self.overlay.show_progress(MODE_PROGRESS_TEXT.get(mode, "Cleaning…"), delay_ms=150)

        try:
            proc_res = self.engine.process(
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
        if getattr(cap, "had_trailing_newline", False) and paste_output and not paste_output.endswith("\n"):
            paste_output = f"{paste_output}\n"

        pasted_ok, paste_ms = replace_selection(
            text=paste_output,
            backup=cap.backup,
            target_hwnd=cap.hwnd,
            process_name=cap.process_name,
            settings=settings_snap,
            on_notice=self._notify_user,
            sync_restore=sync_restore,
            local_only=cap.local_only,
        )

        if pasted_ok:
            if not cap.local_only:
                orig_for_undo = (
                    f"{cap.text}\n"
                    if getattr(cap, "had_trailing_newline", False)
                    else cap.text
                )
                self.undo_mgr.record(
                    original_text=orig_for_undo,
                    replaced_text=paste_output,
                    hwnd=cap.hwnd,
                    process_name=cap.process_name,
                )
            if proc_res.path == "fallback":
                self.tray.set_state("offline", flash_back_ms=1500)
            else:
                self.tray.set_state("done", flash_back_ms=900)
            self.sounds.play_done()
        else:
            self.tray.set_state(self.tray.get_idle_state())

        if proc_res.notice:
            self._notify_user(proc_res.notice, color="#3b82f6")

        total_s = time.perf_counter() - t_trigger
        capture_s = cap.capture_ms / 1000.0
        rules_s = proc_res.timings.get("rules_s", 0.0)
        llm_s = proc_res.timings.get("llm_s", 0.0)
        paste_s = paste_ms / 1000.0

        with self._telemetry_lock:
            self._last_telemetry[mode] = (
                f"{proc_res.provider}/{proc_res.model} ({proc_res.path}, {total_s * 1000:.0f} ms)"
            )

        # Exact Task 1.4 per-trigger timing log
        logger.info(
            "capture=%.3fs rules=%.3fs llm=%.3fs path=%s provider=%s paste=%.3fs total=%.3fs mode=%s app=%s",
            capture_s,
            rules_s,
            llm_s,
            proc_res.path,
            proc_res.provider,
            paste_s,
            total_s,
            mode,
            cap.process_name,
        )
        return proc_res

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                event = self._work_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            is_trigger = event.action not in ("undo_last", "undo_tray")
            with self._busy_lock:
                self._is_busy = True
                if is_trigger and self._pending_jobs > 0:
                    self._pending_jobs -= 1
            try:
                if event.action == "undo_last":
                    with self._reload_lock:
                        cur_settings = self.settings
                    perform_undo(
                        self.undo_mgr,
                        cur_settings,
                        on_notice=self._notify_user,
                        allow_focus_restore=False,
                    )
                elif event.action == "undo_tray":
                    with self._reload_lock:
                        cur_settings = self.settings
                    perform_undo(
                        self.undo_mgr,
                        cur_settings,
                        on_notice=self._notify_user,
                        allow_focus_restore=True,
                    )
                else:
                    target_mode: ModeName = (event.mode or self.active_mode)  # type: ignore[assignment]
                    self.handle_trigger_once(target_mode)
            except Exception:
                logger.exception("Unhandled error during trigger execution")
                self.tray.set_state("error", flash_back_ms=1200)
                self.sounds.play_error()
            finally:
                with self._busy_lock:
                    self._is_busy = False
                self._work_queue.task_done()

    def run(self) -> None:
        logger.info("Starting TextPrompt AI v1.1.0 (active_mode=%s)...", self.active_mode)
        self.overlay.start(wait_ready=True)
        run_first_run_wizard_if_needed(
            force=False,
            on_saved=self.reload_all,
            ui_runner=self.overlay.run_on_ui_thread,
            wait=True,
        )
        self.tray.start()
        self.watcher.start()
        self.hotkeys.start()

        # Warm provider connections in background at startup (§4.7)
        if self.settings.privacy.allow_cloud_text:
            threading.Thread(target=self.engine.warmup, daemon=True, name="startup-warmup").start()

        worker = threading.Thread(target=self._worker_loop, daemon=True, name="capture-worker")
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
            # Signal worker loop to stop dequeuing new jobs BEFORE closing routers/clients
            self._stop_event.set()
            self.hotkeys.stop()
            self._ui_executor.shutdown(wait=False, cancel_futures=True)
            worker = self._worker_thread
            if worker is not None and worker.is_alive() and worker is not threading.current_thread():
                worker.join(timeout=2.0)
            # Flush any pending delayed clipboard restore so quitting right after paste never loses clipboard
            pending_backup = cancel_pending_clipboard_restore()
            if pending_backup is not None:
                restore_clipboard(pending_backup)
            self.watcher.stop()
            self.overlay.stop()
            self.tray.stop()
            self.engine.close()
            logger.info("TextPrompt AI stopped cleanly.")
        finally:
            # Signal main loop to exit AFTER teardown finishes so daemon tray thread isn't killed mid-stop
            self._shutdown_done.set()


def main() -> int:
    parser = argparse.ArgumentParser(description="TextPrompt AI (Cloud Free-Tier Edition)")
    parser.add_argument(
        "--once",
        choices=["clean_only", "clean_plus_improved", "structured_json"],
        help="Run a single capture-process-replace cycle and exit",
    )
    args = parser.parse_args()

    lock = SingleInstanceLock()
    if not lock.acquire():
        print("TextPrompt AI is already running in the system tray.", file=sys.stderr)
        return 1

    try:
        app = TextPromptOrchestrator(
            cli_notices_stderr=bool(args.once),
            lazy_typo_load=not bool(args.once),
        )
        if args.once:
            try:
                app.handle_trigger_once(args.once, sync_restore=True)
            finally:
                app.stop()
            return 0
        app.run()
        return 0
    finally:
        lock.release()


__all__ = [
    "KeyRedactingFormatter",
    "SingleInstanceLock",
    "TextPromptOrchestrator",
    "main",
    "setup_logging",
]

if __name__ == "__main__":
    raise SystemExit(main())