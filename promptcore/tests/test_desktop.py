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


