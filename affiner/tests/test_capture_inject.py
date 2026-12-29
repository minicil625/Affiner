"""
Unit tests for `affiner/config.py`, `hotkeys.py`, `capture_inject.py`, and `tray_app.py`.
Uses monkeypatching so tests run deterministically on any OS without modifying the user's real clipboard.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

import affiner.capture_inject as ci_mod
from affiner.capture_inject import (
    CaptureResult,
    ClipboardBackup,
    UndoManager,
    capture_selection,
    inject_text,
    perform_undo,
)
from affiner.config import AppSettings, load_app_settings
from affiner.hotkeys import shortcut_to_win32_modifiers_and_vk
from affiner.tray_app import TrayApp
from promptcore.desktop import win32_process as wp
from promptcore.desktop.win32_keys import (
    VK_CONTROL,
    VK_MENU,
    VK_SHIFT,
    VK_SPACE,
    parse_shortcut_vks,
)


def _make_tray(tmp_path: Path, **overrides: object) -> TrayApp:
    kwargs: dict[str, object] = {
        "get_active_mode": lambda: "clean_only",
        "set_active_mode": lambda _: None,
        "is_voice_enabled": lambda: True,
        "toggle_voice_enabled": lambda: None,
        "get_stt_profile": lambda: "stt_cloud",
        "set_stt_profile": lambda _: None,
        "get_last_telemetry": dict,
        "get_daily_usage": dict,
        "get_privacy_flags": lambda: (False, False),
        "toggle_allow_cloud_text": lambda: None,
        "toggle_allow_cloud_audio": lambda: None,
        "is_paused": lambda: False,
        "toggle_pause": lambda: None,
        "on_undo": lambda: None,
        "on_rerun_last": lambda: None,
        "on_reload": lambda: None,
        "on_quit": lambda: None,
        "config_path": tmp_path / "config.yaml",
        "vocab_path": tmp_path / "vocabulary.txt",
        "log_path": tmp_path / "affiner.log",
    }
    kwargs.update(overrides)
    return TrayApp(**kwargs)  # type: ignore[arg-type]


def test_app_settings_loads_and_resolves_per_app_terminal_rules() -> None:
    cfg_path = Path(__file__).resolve().parent.parent / "config.yaml"
    settings = load_app_settings(cfg_path)

    assert settings.modes.default == "clean_only"
    assert settings.voice.enabled is True
    assert settings.capture.get_copy_shortcut("WindowsTerminal.exe") == "ctrl+shift+c"
    assert settings.capture.get_copy_shortcut("chrome.exe") == "ctrl+c"
    assert settings.paste.get_paste_shortcut("WindowsTerminal.exe") == "ctrl+shift+v"
    assert settings.paste.get_paste_shortcut("Code.exe") == "ctrl+v"
    assert settings.is_app_excluded("KeePassXC.exe") is True
    assert settings.is_app_excluded("chrome.exe") is False


def test_shortcut_parsing_and_win32_hotkey_conversions() -> None:
    mods, vk = parse_shortcut_vks("ctrl+alt+space")
    assert mods == [VK_CONTROL, VK_MENU]
    assert vk == VK_SPACE

    mods2, vk2 = parse_shortcut_vks("ctrl+shift+c")
    assert mods2 == [VK_CONTROL, VK_SHIFT]
    assert vk2 == ord("C")

    win_mods, win_vk = shortcut_to_win32_modifiers_and_vk("ctrl+alt+1")
    assert win_vk == ord("1")
    assert win_mods & 0x0002  # MOD_CONTROL
    assert win_mods & 0x0001  # MOD_ALT
    assert win_mods & 0x4000  # MOD_NOREPEAT


def test_capture_selection_detects_sequence_change_and_enforces_max_chars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seq_counter = {"val": 100}
    sent_shortcuts: list[str] = []

    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (12345, "WindowsTerminal.exe", False))
    monkeypatch.setattr(
        ci_mod,
        "backup_clipboard",
        lambda mode="all": ClipboardBackup(formats={13: "original_clipboard"}),
    )
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: seq_counter["val"])
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)

    def _fake_send_shortcut(sc: str) -> None:
        sent_shortcuts.append(sc)
        seq_counter["val"] += 1

    monkeypatch.setattr(ci_mod, "send_shortcut", _fake_send_shortcut)
    monkeypatch.setattr(ci_mod, "read_clipboard_unicode_text", lambda: "hello world from terminal\r\n")

    settings = AppSettings()
    settings.capture.max_chars = 11
    res = capture_selection(settings)

    assert res.empty is False
    assert sent_shortcuts == ["ctrl+shift+c"]
    assert res.text == "hello world"
    assert res.truncated is True
    assert res.hwnd == 12345
    assert res.process_name == "WindowsTerminal.exe"


def test_capture_selection_restores_clipboard_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored: list[ClipboardBackup] = []
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (12345, "notepad.exe", False))
    monkeypatch.setattr(
        ci_mod,
        "backup_clipboard",
        lambda mode="all": ClipboardBackup(formats={13: "keep_me"}),
    )
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: 42)
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _: None)
    monkeypatch.setattr(ci_mod, "restore_clipboard", lambda b: restored.append(b) or True)

    settings = AppSettings()
    settings.capture.copy_timeout_ms = 50
    res = capture_selection(settings)

    assert res.empty is True
    assert len(restored) == 1
    assert restored[0].formats[13] == "keep_me"


def test_inject_text_aborts_paste_when_foreground_hwnd_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written_texts: list[str] = []
    sent_shortcuts: list[str] = []
    notices: list[str] = []

    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda t: written_texts.append(t) or True)
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (99999, "slack.exe", False))
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda s: sent_shortcuts.append(s))

    settings = AppSettings()
    settings.paste.restore_clipboard = False
    pasted, _ = inject_text(
        text="Cleaned output.",
        target_hwnd=12345,
        process_name="chrome.exe",
        settings=settings,
        backup=ClipboardBackup(),
        on_notice=notices.append,
    )

    assert pasted is False
    assert written_texts == ["Cleaned output."]
    assert sent_shortcuts == []
    assert any("Window changed" in n for n in notices)


def test_undo_manager_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    pasted_texts: list[str] = []
    sent_shortcuts: list[str] = []
    notices: list[str] = []
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (100, "Code.exe", False))
    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda t: pasted_texts.append(t) or True)
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda s: sent_shortcuts.append(s))

    settings = AppSettings()
    settings.paste.restore_clipboard = False

    # 1. GUI editor undo uses native Ctrl+Z and does NOT touch the clipboard
    undo_mgr = UndoManager()
    undo_mgr.record("raw original text", "Cleaned text.", 100, "Code.exe")
    assert undo_mgr.has_undo() is True

    ok = perform_undo(undo_mgr, settings, on_notice=notices.append)
    assert ok is True
    assert sent_shortcuts == ["ctrl+z"]
    assert pasted_texts == []
    assert undo_mgr.has_undo() is False

    # 2. Terminal undo copies original text to clipboard instead of appending via Ctrl+Shift+V
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (200, "WindowsTerminal.exe", False))
    undo_mgr.record("ls -la", "List files.", 200, "WindowsTerminal.exe")
    ok_term = perform_undo(undo_mgr, settings, on_notice=notices.append)
    assert ok_term is True
    assert pasted_texts == ["ls -la"]
    assert sent_shortcuts == ["ctrl+z"]
    assert any("Terminal undo" in n for n in notices)

    # 3. Foreground HWND == 0 aborts paste/undo safely
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (0, "unknown.exe", False))
    undo_mgr.record("before zero", "After zero.", 300, "Code.exe")
    ok_zero = perform_undo(undo_mgr, settings, on_notice=notices.append)
    assert ok_zero is False
    assert pasted_texts[-1] == "before zero"
    assert sent_shortcuts == ["ctrl+z"]


def test_inject_text_sync_restore_runs_before_returning(monkeypatch: pytest.MonkeyPatch) -> None:
    restored: list[ClipboardBackup] = []
    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda _t: True)
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (555, "notepad.exe", False))
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _s: None)
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: 7)
    monkeypatch.setattr(ci_mod, "restore_clipboard", lambda b: restored.append(b) or True)

    settings = AppSettings()
    settings.paste.restore_clipboard = True
    settings.paste.restore_delay_ms = 50
    backup = ClipboardBackup(formats={13: "prior"})

    pasted, _ = inject_text(
        text="Refined.",
        target_hwnd=555,
        process_name="notepad.exe",
        settings=settings,
        backup=backup,
        sync_restore=True,
    )
    assert pasted is True
    assert len(restored) == 1
    assert restored[0] is backup


def test_tray_app_flash_timer_cancels_and_reverts_to_offline(tmp_path: Path) -> None:
    tray = _make_tray(tmp_path, get_privacy_flags=lambda: (False, False))
    tray.set_state("done", flash_back_ms=60)
    time.sleep(0.15)
    assert tray._state == "offline"

    tray.set_state("done", flash_back_ms=200)
    tray.set_state("processing")
    assert tray._flash_timer is None
    assert tray._state == "processing"
    tray.stop()


def test_affiner_window_change_resets_tray_state_from_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import affiner.main as af_main

    orch = af_main.AffinerOrchestrator(project_dir=tmp_path)
    orch.settings.privacy.allow_cloud_text = False
    orch.settings.stt.allow_cloud_audio = False
    orch.text_engine.settings = orch.settings

    monkeypatch.setattr(
        af_main,
        "capture_selection",
        lambda _s: CaptureResult(
            text="pls fix app.py",
            backup=ClipboardBackup(),
            hwnd=12345,
            process_name="notepad.exe",
            local_only=True,
            empty=False,
        ),
    )
    monkeypatch.setattr(af_main, "inject_text", lambda **kwargs: (False, 1.5))

    res = orch.handle_text_trigger("clean_only")
    assert res is not None
    assert orch.tray._state == "offline"
    orch.stop()


def test_back_to_back_trigger_cancels_pending_restore_timer_and_preserves_original_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored: list[ClipboardBackup] = []
    seq = {"val": 50}
    backup_calls = {"count": 0}

    monkeypatch.setattr(ci_mod, "write_clipboard_unicode_text", lambda _t: True)
    monkeypatch.setattr(ci_mod, "get_foreground_window_info", lambda: (777, "notepad.exe", False))
    monkeypatch.setattr(ci_mod, "release_modifiers", lambda **_: None)
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _s: None)
    monkeypatch.setattr(ci_mod, "get_clipboard_sequence_number", lambda: seq["val"])
    monkeypatch.setattr(ci_mod, "restore_clipboard", lambda b: restored.append(b) or True)

    settings = AppSettings()
    settings.paste.restore_clipboard = True
    settings.paste.restore_delay_ms = 250
    original_backup = ClipboardBackup(formats={13: "original-user-clipboard"})

    pasted, _ = inject_text(
        text="Output 1",
        target_hwnd=777,
        process_name="notepad.exe",
        settings=settings,
        backup=original_backup,
        sync_restore=False,
    )
    assert pasted is True
    assert original_backup.seq_after_paste == 50

    monkeypatch.setattr(
        ci_mod,
        "backup_clipboard",
        lambda mode="all": backup_calls.__setitem__("count", backup_calls["count"] + 1) or ClipboardBackup(),
    )
    monkeypatch.setattr(ci_mod, "send_shortcut", lambda _s: seq.__setitem__("val", seq["val"] + 1))
    monkeypatch.setattr(ci_mod, "read_clipboard_unicode_text", lambda: "second selection")

    cap2 = capture_selection(settings)
    assert cap2.text == "second selection"
    assert cap2.backup is original_backup
    assert backup_calls["count"] == 0

    time.sleep(0.32)
    assert restored == []
    wp.cancel_pending_clipboard_restore()


def test_clipboard_backup_preserves_hdrop_and_synthesized_dib_for_bitmap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeWin32Clipboard:
        def __init__(self) -> None:
            self._formats = [wp.CF_BITMAP, wp.CF_HDROP]
            self.written: dict[int, object] = {}

        def EnumClipboardFormats(self, fmt: int) -> int:
            if fmt == 0:
                return self._formats[0]
            idx = self._formats.index(fmt)
            return self._formats[idx + 1] if idx + 1 < len(self._formats) else 0

        def GetClipboardData(self, fmt: int) -> object:
            if fmt == wp.CF_HDROP:
                return (r"C:\Temp\a.txt", r"C:\Temp\b.png")
            if fmt == wp.CF_DIB:
                return b"FAKE_DIB_HEADER_AND_PIXELS"
            raise KeyError(fmt)

        def EmptyClipboard(self) -> None:
            self.written.clear()

        def SetClipboardData(self, fmt: int, data: object) -> None:
            self.written[fmt] = data

        def CloseClipboard(self) -> None:
            return None

    fake_cb = _FakeWin32Clipboard()
    monkeypatch.setattr(wp, "IS_WINDOWS", True)
    monkeypatch.setattr(wp, "win32clipboard", fake_cb, raising=False)
    monkeypatch.setattr(wp, "open_clipboard_with_retry", lambda **_: True)
    monkeypatch.setattr(wp, "get_clipboard_sequence_number", lambda: 10)

    backup = wp.backup_clipboard(mode="all")
    assert wp.CF_HDROP in backup.formats
    assert wp.CF_DIB in backup.formats
    assert backup.formats[wp.CF_DIB] == b"FAKE_DIB_HEADER_AND_PIXELS"

    hdrop_payload = backup.formats[wp.CF_HDROP]
    assert isinstance(hdrop_payload, bytes)
    expected = wp.build_hdrop_bytes((r"C:\Temp\a.txt", r"C:\Temp\b.png"))
    assert hdrop_payload == expected

    backup.seq_after_paste = 11
    monkeypatch.setattr(wp, "get_clipboard_sequence_number", lambda: 11)
    assert wp.restore_clipboard(backup) is True
    assert fake_cb.written[wp.CF_HDROP] == expected
    assert fake_cb.written[wp.CF_DIB] == b"FAKE_DIB_HEADER_AND_PIXELS"
