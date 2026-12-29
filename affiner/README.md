# Affiner Desktop App

Unified Windows system-tray application for **text refinement** (hotkey-triggered on selected text) and **voice dictation** (push-to-talk with Silero VAD + STT + prompt refinement).

See the repository root [README.md](../README.md) for full setup, hotkeys, and configuration details.

## Quick Commands

```powershell
# First-time setup
.\scripts\setup.ps1

# Verify API keys & environment
uv run python scripts/check_setup.py

# Run Affiner
uv run affiner

# Build standalone Windows executable
.\scripts\build.ps1
```
