# Affiner

**Affiner** is a $0-cost, ultra-lightweight Windows desktop AI prompt-refinement suite built around a shared Python core engine (**`promptcore`**). It pairs two coexisting system-tray utilities—**TextPrompt AI** (selected text) and **VoicePrompt AI** (push-to-talk speech)—so you can turn messy typing or speech into clean, enhanced, or structured prompts anywhere on Windows.

---

## Repository Structure

| Directory | Component | Description |
|---|---|---|
| [`promptcore/`](promptcore/) | Shared Core Engine & Desktop Primitives | Protected-span masking (`⟦n⟧`), `< 10 ms` deterministic rules, canonical tech vocabulary (`promptcore/data/vocabulary.txt`), multi-provider LLM router (Groq, Gemini, OpenRouter, and custom OpenAI-compatible endpoints like Ollama/LM Studio with HTTP/2 pooling and sequential 429/5xx failover), and `promptcore.desktop` (Win32 keys/process/elevation, single-thread Tk overlay/dialogs, runtime helpers, and read-only `config.yaml` + `state.json` persistence). |
| [`Text-improvement/`](Text-improvement/) | **TextPrompt AI** (`textprompt`) | Global hotkey selection capture, local SymSpell typo + language guard (safe `symspell.json` cache), fast-path local refinement, in-place paste, clipboard restoration, and 1-step Undo. |
| [`Speech-to-text/`](Speech-to-text/) | **VoicePrompt AI** (`voiceprompt`) | Push-to-Talk (`Ctrl+Win` hold) & Toggle recording, ONNX Silero VAD v5.1.2 silence trimming, Groq Whisper Turbo / Gemini Audio / optional local `faster-whisper` STT, incremental long-dictation transcription, and auto-paste. |
| [`launch-video/`](launch-video/) | Launch Video v5 Pipeline | Deterministic 1080×1920 @ 60fps HTML/SVG + Playwright + FFmpeg renderer and Node.js 48 kHz procedural soundtrack generator (rendered `.mp4` files are excluded from Git and built locally or attached to Releases). |
| [`PROJECT_EXPLAINED.md`](PROJECT_EXPLAINED.md) | Deep Technical Walkthrough | Beginner-friendly end-to-end walkthrough of the entire Affiner suite (`TextPrompt AI`, `VoicePrompt AI`, `promptcore`, `promptcore.desktop`, and `launch-video`). |

---

## Quick Start (Windows 10 / 11)

Both apps share API keys in **Windows Credential Manager** (service `PromptCore`), so you only enter free-tier keys once. Tray menu toggles are saved automatically in `state.json` while keeping your `config.yaml` untouched.

### 1. TextPrompt AI (Selected Text)
```powershell
cd Text-improvement
.\scripts\setup.ps1
uv run python ../promptcore/scripts/check_providers.py
uv run textprompt
```

### 2. VoicePrompt AI (Speech-to-Text)
```powershell
cd Speech-to-text
.\scripts\setup.ps1                  # Cloud STT + Silero VAD v5.1.2 ONNX
# or: .\scripts\setup.ps1 -WithLocalSTT  # adds optional offline faster-whisper
uv run python scripts/check_stt.py
uv run voiceprompt
```

---

## Coexisting Hotkeys

Both apps can run side-by-side without shortcut collisions:

| Action | TextPrompt AI | VoicePrompt AI |
|---|---|---|
| **Trigger / Record** | `Ctrl+Alt+Space` | Hold `Ctrl+Win` (PTT) or `Ctrl+Alt+Shift+Space` (Toggle) |
| **Mode 1 — Clean Only** | `Ctrl+Alt+1` (one-shot) | `Ctrl+Alt+Shift+1` (set active) |
| **Mode 2 — Enhanced Prompt** | `Ctrl+Alt+2` (one-shot) | `Ctrl+Alt+Shift+2` (set active) |
| **Mode 3 — Structured JSON** | `Ctrl+Alt+3` (one-shot) | `Ctrl+Alt+Shift+3` (set active) / Hold `Shift` + PTT |
| **Cycle Active Mode** | `Ctrl+Alt+M` | `Ctrl+Alt+Shift+M` |
| **Undo / Re-run Last** | `Ctrl+Alt+Z` (Undo last replace) | `Ctrl+Alt+Shift+R` (Re-run last transcript, 0 STT quota) |

---

## Output Modes

1. **Mode 1 (`clean_only`, default):** Fixes typos, shorthand (`typed` only), vocal fillers, spoken coding syntax (`app dot py` → `app.py`, `dash b` → `-b`), self-corrections, and technical capitalization while protecting code blocks, URLs, file paths, and identifiers (`⟦n⟧`). Clean inputs take the `< 10 ms` local fast path with zero API calls.
2. **Mode 2 (`clean_plus_improved`):** Outputs a concise **Enhanced Prompt** tailored for AI coding assistants (ready to paste directly without duplicating the original text).
3. **Mode 3 (`structured_json`):** Converts natural language into schema-validated JSON (`goal`, `context`, `requirements`, `constraints`, `steps`, `expected_output`), with automatic 1-step repair retry on the next provider.

---

## Privacy & Security

- **Zero Secrets in Config:** API keys live strictly in Windows Credential Manager (`PromptCore`), never in `config.yaml`, and logs automatically redact keys and bearer tokens.
- **Excluded Apps:** When `KeePassXC.exe`, `1Password.exe`, or `Bitwarden.exe` is focused, both audio and text are forced 100% local (no cloud STT, LLM calls, pre-warming, or debug text logging).
- **Offline Controls:** Toggle `stt.allow_cloud_audio`, `privacy.allow_cloud_text`, or `privacy.exclude_training_providers` live from the system tray menu (persisted to `state.json`) or edit `config.yaml` and click **Reload Config & Vocabulary**.

---

## Development, Testing & Packaging

### Run Test Suites
```powershell
cd promptcore       && uv run pytest -q
cd Speech-to-text   && uv run pytest -q
cd Text-improvement && uv run pytest -q
```

### Build Standalone Windows Executables
```powershell
cd Text-improvement && .\scripts\build.ps1   # dist\TextPromptAI\TextPromptAI.exe
cd Speech-to-text   && .\scripts\build.ps1   # dist\VoicePromptAI\VoicePromptAI.exe
```

See each subproject's README for full configuration details:
- [`promptcore/README.md`](promptcore/README.md)
- [`Text-improvement/README.md`](Text-improvement/README.md)
- [`Speech-to-text/README.md`](Speech-to-text/README.md)
- [`launch-video/README.md`](launch-video/README.md)
