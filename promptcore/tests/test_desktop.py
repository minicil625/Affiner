"""
Unit tests for shared `promptcore.desktop` primitives and `RateLimiter` caching (Phase 3).
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from promptcore.config import ProviderLimits
from promptcore.desktop.config_io import ConfigWatcher, format_yaml_scalar, save_config_field
from promptcore.desktop.runtime import setup_logging
from promptcore.desktop.win32_process import ClipboardBackup, restore_clipboard
from promptcore.llm.rate_limiter import RateLimiter


def test_format_yaml_scalar_and_atomic_save_config_field_preserves_nested_keys(tmp_path: Path) -> None:
    assert format_yaml_scalar('say "hi"\nnext') == '"say \\"hi\\"\\nnext"'
    assert format_yaml_scalar(True) == "true"

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "# User comment\n"
        "stt:\n"
        "  nested:\n"
        "    profile: keep_nested\n"
        "  profile: stt_cloud  # inline comment\n"
        "modes:\n"
        "  default: clean_only\n",
        encoding="utf-8",
    )

    ok = save_config_field(cfg, "stt", "profile", "stt_local_light")
    assert ok is True

    text = cfg.read_text(encoding="utf-8")
    assert "# User comment" in text
    assert "# inline comment" in text
    parsed = yaml.safe_load(text)
    assert parsed["stt"]["profile"] == "stt_local_light"
    assert parsed["stt"]["nested"]["profile"] == "keep_nested"


def test_config_watcher_handles_atomic_on_moved_and_suppress(tmp_path: Path) -> None:
    events: list[Path] = []
    done = threading.Event()

    def _on_change(path: Path) -> None:
        events.append(path)
        done.set()

    watcher = ConfigWatcher(
        project_dir=tmp_path,
        watched_filenames={"config.yaml"},
        appdata_dir=tmp_path,
        on_file_changed=_on_change,
        debounce_s=0.05,
    )
    watcher.start()
    try:
        # Simulate an atomic-save editor (write temp file -> rename over config.yaml)
        assert watcher._handler is not None
        watcher._handler.on_moved(
            SimpleNamespace(
                is_directory=False,
                src_path=str(tmp_path / ".config.yaml.tmp"),
                dest_path=str(tmp_path / "config.yaml"),
            )
        )
        assert done.wait(timeout=1.0)
        assert len(events) == 1
        assert events[0].name == "config.yaml"

        # Suppress internal save and confirm on_moved is ignored
        watcher.suppress_file("config.yaml", duration_s=1.0)
        watcher._handler.on_moved(
            SimpleNamespace(
                is_directory=False,
                src_path=str(tmp_path / ".config.yaml.tmp"),
                dest_path=str(tmp_path / "config.yaml"),
            )
        )
        assert len(events) == 1
    finally:
        watcher.stop()


def test_setup_logging_is_idempotent_and_windowed_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_logger = logging.getLogger()
    orig_handlers = list(root_logger.handlers)
    try:
        root_logger.handlers.clear()
        monkeypatch.setattr(sys, "stdout", None)

        log1 = setup_logging(tmp_path, "app.log")
        count_after_first = len(root_logger.handlers)
        log2 = setup_logging(tmp_path, "app.log")

        assert log1 == log2
        # Only RotatingFileHandler attached (no StreamHandler when sys.stdout is None), and no duplicates
        assert count_after_first == 1
        assert len(root_logger.handlers) == 1
    finally:
        for h in list(root_logger.handlers):
            h.close()
        root_logger.handlers[:] = orig_handlers


def test_restore_clipboard_skips_when_backup_failed() -> None:
    failed_backup = ClipboardBackup(formats={}, backup_ok=False)
    assert restore_clipboard(failed_backup) is False


def test_rate_limiter_caches_daily_usage_by_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage_file = tmp_path / "usage.json"
    limiter = RateLimiter(
        limits_by_provider={"groq": ProviderLimits(rpm=30, rpd=10, tpm=10000, tpd=100000)},
        usage_file=usage_file,
        safety_margin=0.10,
    )

    disk_reads = 0
    orig_read = limiter._read_usage_disk

    def _counting_read(today: str) -> dict:
        nonlocal disk_reads
        disk_reads += 1
        return orig_read(today)

    monkeypatch.setattr(limiter, "_read_usage_disk", _counting_read)

    # Multiple has_capacity() checks with no file present should hit disk 0 times
    assert limiter.has_capacity("groq") is True
    assert limiter.has_capacity("groq") is True
    assert disk_reads == 0

    # record_usage writes file and refreshes cache; subsequent has_capacity() uses cache
    limiter.record_usage("groq", "llama-3.3-70b-versatile", input_tokens=10, output_tokens=10)
    reads_after_record = disk_reads
    assert limiter.has_capacity("groq") is True
    assert limiter.has_capacity("groq") is True
    assert disk_reads == reads_after_record

    # External write bumps mtime_ns -> cache refreshes and observes exhausted RPD
    time.sleep(0.01)
    usage_file.write_text(
        '{"date": "' + time.strftime("%Y-%m-%d", time.gmtime()) + '", "providers": {"groq": {"requests": 10, "tokens": 100}}}',
        encoding="utf-8",
    )
    assert limiter.has_capacity("groq") is False
    assert disk_reads == reads_after_record + 1


def test_config_watcher_trailing_edge_debounce_and_pending_suppress(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("", encoding="utf-8")
    seen_contents: list[str] = []
    fired = threading.Event()

    def _on_change(path: Path) -> None:
        seen_contents.append(path.read_text(encoding="utf-8"))
        fired.set()

    watcher = ConfigWatcher(
        project_dir=tmp_path,
        watched_filenames={"config.yaml"},
        appdata_dir=tmp_path,
        on_file_changed=_on_change,
        debounce_s=0.06,
    )
    watcher.start()
    try:
        assert watcher._handler is not None
        # Event 1: editor truncates file; trailing-edge debounce must wait instead of firing immediately
        watcher._handler.on_modified(SimpleNamespace(is_directory=False, src_path=str(cfg)))
        assert seen_contents == []

        # Event 2 (20 ms later): editor writes final contents -> resets timer and reads final content once
        time.sleep(0.02)
        cfg.write_text("modes:\n  default: clean_only\n", encoding="utf-8")
        watcher._handler.on_modified(SimpleNamespace(is_directory=False, src_path=str(cfg)))

        assert fired.wait(timeout=1.0)
        assert seen_contents == ["modes:\n  default: clean_only\n"]

        # Suppressing while a debounce timer is already scheduled cancels the pending callback
        fired.clear()
        watcher._handler.on_modified(SimpleNamespace(is_directory=False, src_path=str(cfg)))
        watcher.suppress_file("config.yaml", duration_s=0.5)
        assert not fired.wait(timeout=0.12)
        assert len(seen_contents) == 1
    finally:
        watcher.stop()


def test_check_providers_script_imports_and_specs_bundle_promptcore_data() -> None:
    import importlib.util

    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "promptcore" / "scripts" / "check_providers.py"
    spec = importlib.util.spec_from_file_location("check_providers_smoke", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.check_and_benchmark)

    for rel_spec in ("Text-improvement/textprompt.spec", "Speech-to-text/voiceprompt.spec"):
        spec_file = repo_root / rel_spec
        if spec_file.exists():
            assert 'collect_data_files("promptcore")' in spec_file.read_text(encoding="utf-8")


def test_rate_limiter_update_limits_refreshes_quotas_and_preserves_extra_buckets(tmp_path: Path) -> None:
    limiter = RateLimiter(
        limits_by_provider={
            "groq": ProviderLimits(rpm=30, rpd=100, tpm=10000, tpd=100000),
            "groq_stt": ProviderLimits(rpm=20, rpd=2000, tpm=60000, tpd=500000),
        },
        usage_file=tmp_path / "usage.json",
        safety_margin=0.10,
    )
    limiter.update_limits(
        {"groq": ProviderLimits(rpm=60, rpd=500, tpm=20000, tpd=200000)},
        safety_margin=0.20,
    )
    assert limiter.limits["groq"].rpm == 60
    assert limiter.limits["groq"].rpd == 500
    assert limiter.limits["groq_stt"].rpm == 20
    assert limiter.safety_margin == 0.20


def test_status_overlay_does_not_leak_queue_when_tk_unavailable_or_stopped() -> None:
    from promptcore.desktop.overlay import StatusOverlay

    overlay = StatusOverlay(enabled=True)
    # Simulate headless / failed Tk startup
    overlay._tk_available = False
    overlay._ready.set()

    overlay.show_recording("Listening")
    overlay.update_level(0.5)
    overlay.show_progress("Refining…")
    overlay.show_toast("Done")
    overlay.hide()
    overlay.hide_progress()
    assert overlay._cmd_queue.empty()
    assert overlay.run_on_ui_thread(lambda _root: None) is False

    # Simulate stopped overlay also rejecting new commands
    overlay2 = StatusOverlay(enabled=True)
    overlay2.stop()
    overlay2.show_toast("Ignored after stop")
    overlay2.show_progress("Ignored after stop")
    assert overlay2._cmd_queue.empty()


def test_overlay_pill_geometry_and_level_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    import promptcore.desktop.overlay as overlay_mod
    from promptcore.desktop.overlay import _compute_pill_geometry, _render_level_bar

    monkeypatch.setattr(overlay_mod, "get_caret_screen_position", lambda: None)
    monkeypatch.setattr(overlay_mod, "get_monitor_work_area", lambda _pt=None: (0, 0, 1920, 1040))

    x, y = _compute_pill_geometry(200, 40, 1920, 1080, use_caret=False)
    assert x == (1920 - 200) // 2
    assert y == 1040 - 40 - 72

    # Negative multi-monitor caret coordinates stay clamped inside left monitor
    monkeypatch.setattr(overlay_mod, "get_caret_screen_position", lambda: (-1900, 50))
    monkeypatch.setattr(overlay_mod, "get_monitor_work_area", lambda _pt=None: (-1920, 0, 0, 1040))
    cx, cy = _compute_pill_geometry(200, 40, 1920, 1080, use_caret=True)
    assert cx == -1900
    assert cy == 62

    assert _render_level_bar(-0.5, slots=8) == "▯" * 8
    assert _render_level_bar(1.5, slots=8) == "▮" * 8
    assert len(_render_level_bar(0.5, slots=8)) == 8


def test_sound_player_generates_valid_wav_and_respects_flags() -> None:
    import io
    import wave

    from promptcore.desktop.sounds import SoundPlayer, _build_sine_wav

    wav_bytes = _build_sine_wav(523.25, duration_ms=50, volume=0.2)
    assert wav_bytes[:4] == b"RIFF"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 22050
        assert wf.getnframes() == int(22050 * 0.05)

    played: list[bytes] = []
    player = SoundPlayer(enabled=True, done_sound=False)
    player._play_bytes = played.append  # type: ignore[method-assign]
    player.play_done()
    assert played == []
    player.done_sound = True
    player.play_done()
    assert len(played) == 1


def test_key_redacting_formatter_scrubs_configured_and_raw_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    import promptcore.secrets as secrets_mod
    from promptcore.desktop.runtime import KeyRedactingFormatter

    monkeypatch.setattr(
        secrets_mod,
        "get",
        lambda provider: "custom-secret-token-9999" if provider == "groq" else None,
    )
    fmt = KeyRedactingFormatter("%(levelname)s: %(message)s")
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Failed auth Authorization: Bearer raw_bearer_xyz with key custom-secret-token-9999 and gsk_abcdefghijklmno",
        args=(),
        exc_info=None,
    )
    out = fmt.format(rec)
    assert "custom-secret-token-9999" not in out
    assert "raw_bearer_xyz" not in out
    assert "gsk_abcdefghijklmno" not in out
    assert "[REDACTED:groq]" in out
    assert "Bearer [REDACTED]" in out


def test_dialogs_vocab_append_and_delete_key_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import promptcore.desktop.dialogs as dialogs_mod
    from promptcore.desktop.dialogs import append_vocabulary_entry, delete_provider_key_status

    vocab_file = tmp_path / "nested" / "vocabulary.txt"
    before_calls: list[bool] = []

    assert append_vocabulary_entry(vocab_file, "   \n  ") is None
    assert not vocab_file.exists()

    written = append_vocabulary_entry(
        vocab_file,
        "  postgres => PostgreSQL \n injected_line  ",
        before_write=lambda: before_calls.append(True),
    )
    assert written == "postgres => PostgreSQL injected_line"
    assert before_calls == [True]
    lines = [line for line in vocab_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines == ["postgres => PostgreSQL injected_line"]

    # Delete key failure vs env-var fallback vs success
    monkeypatch.setattr(dialogs_mod, "delete_key", lambda _p: False)
    monkeypatch.setattr(dialogs_mod, "get_secret", lambda _p: None)
    ok, color, msg = delete_provider_key_status("groq")
    assert ok is False
    assert color == "#ef4444"
    assert "Could not delete" in msg

    monkeypatch.setattr(dialogs_mod, "delete_key", lambda _p: True)
    monkeypatch.setattr(dialogs_mod, "get_secret", lambda _p: "env-key-still-set")
    ok2, color2, msg2 = delete_provider_key_status("groq")
    assert ok2 is True
    assert color2 == "#f59e0b"
    assert "environment variable" in msg2

    monkeypatch.setattr(dialogs_mod, "delete_key", lambda _p: True)
    monkeypatch.setattr(dialogs_mod, "get_secret", lambda _p: None)
    ok3, color3, msg3 = delete_provider_key_status("groq")
    assert ok3 is True
    assert color3 == "#3b82f6"
    assert "Removed API key" in msg3


def test_base_tray_app_lifecycle_flash_timer_and_badge_icons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    import threading
    import time
    from types import ModuleType
    from typing import Any

    from PIL import Image

    from promptcore.desktop.tray import BaseTrayApp, draw_badge_icon

    img_v = draw_badge_icon("#dc2626", "#f87171", monogram="V", size=64)
    img_x = draw_badge_icon("#dc2626", "#f87171", monogram="V", size=64, x_mark=True)
    assert img_v.size == (64, 64)
    assert img_x.size == (64, 64)
    assert img_v.tobytes() != img_x.tobytes()

    started_evt = threading.Event()
    stopped_evt = threading.Event()

    class _FakeIcon:
        def __init__(self, name: str, icon: Image.Image, title: str, menu: Any = None) -> None:
            self.name = name
            self.icon = icon
            self.title = title
            self.menu = menu

        def run(self) -> None:
            started_evt.set()
            stopped_evt.wait(timeout=2.0)

        def stop(self) -> None:
            stopped_evt.set()

    fake_pystray = ModuleType("pystray")
    fake_pystray.Icon = _FakeIcon  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pystray", fake_pystray)

    class _DummyTray(BaseTrayApp[str]):
        def _create_icon_image(self, state: str) -> Image.Image:
            return draw_badge_icon("#71717a", "#a1a1aa", monogram="T", x_mark=(state == "error"))

        def _build_menu(self) -> Any:
            return None

    tray = _DummyTray(
        icon_name="Dummy",
        icon_title="Dummy Tray",
        get_idle_state=lambda: "idle",
    )
    tray.start()
    assert started_evt.wait(timeout=1.0)
    tray.set_state("done", flash_back_ms=50)
    assert tray._state == "done"
    time.sleep(0.12)
    assert tray._state == "idle"

    tray.set_state("error", flash_back_ms=500)
    tray.stop()
    assert tray._flash_timer is None
    assert tray._icon is None
    assert stopped_evt.is_set()


def test_rate_limiter_non_finite_headers_and_prompt_cache_lru() -> None:
    import math

    from promptcore.cache import PromptCache
    from promptcore.desktop.config_io import is_app_excluded
    from promptcore.llm.rate_limiter import _parse_int_header, parse_duration_seconds

    assert _parse_int_header({"x-ratelimit-remaining-requests": "inf"}, "x-ratelimit-remaining-requests") is None
    assert _parse_int_header({"x-ratelimit-remaining-requests": "nan"}, "x-ratelimit-remaining-requests") is None
    assert _parse_int_header({"x-ratelimit-remaining-requests": "42"}, "x-ratelimit-remaining-requests") == 42

    assert parse_duration_seconds("inf") is None
    assert parse_duration_seconds("-inf") is None
    assert parse_duration_seconds("NaN") is None
    assert parse_duration_seconds("1e500") is None
    assert parse_duration_seconds("-5") == 0.0
    parsed = parse_duration_seconds("2m30s")
    assert parsed is not None and math.isclose(parsed, 150.0)

    cache = PromptCache(capacity=2)
    cache.put(mode="clean_only", input_type="typed", text="a", output="A", provider="groq", model="m1")
    cache.put(mode="clean_only", input_type="typed", text="b", output="B", provider="groq", model="m1")
    # Touch "a" so "b" becomes LRU
    assert cache.get(mode="clean_only", input_type="typed", text="a", provider="groq", model="m1") == "A"
    assert cache.get(mode="clean_only", input_type="typed", text="a", provider="gemini", model="m1") is None
    cache.put(mode="clean_only", input_type="typed", text="c", output="C", provider="groq", model="m1")
    assert cache.get(mode="clean_only", input_type="typed", text="b") is None
    assert cache.get(mode="clean_only", input_type="typed", text="a") == "A"
    assert cache.get(mode="clean_only", input_type="typed", text="c") == "C"

    assert is_app_excluded("KeePass.EXE ", ["keepass.exe"]) is True
    assert is_app_excluded("", ["keepass.exe"]) is False



