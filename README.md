# Affiner

**Affiner** is a free, open-source, lightweight Windows desktop AI prompt-refinement tool built around a shared Python core engine (**`promptcore`**). One system-tray app handles both **selected text refinement** (via global hotkey) and **voice dictation** (via push-to-talk), turning messy typing or speech into clean, enhanced, or structured prompts anywhere on Windows.

---

## Repository Structure

| Directory | Component | Description |
|---|---|---|
| [`affiner/`](affiner/) | **Affiner Desktop App** (`affiner`) | Unified Windows system-tray app: global hotkey selection capture & paste, local SymSpell typo + language guard, 1-step Undo, optional Push-to-Talk (`Ctrl+Win`) & Toggle voice dictation, ONNX Silero VAD v5.1.2 silence trimming, Groq Whisper Turbo / Gemini Audio / optional local `faster-whisper` STT, and one unified API Keys & Setup window. |
| [`promptcore/`](promptcore/) | Shared Core Engine & Desktop Primitives | Protected-span masking (`⟦n⟧`), `< 10 ms` deterministic rules, canonical tech vocabulary (`promptcore/data/vocabulary.txt`), multi-provider LLM router (Groq, Gemini, OpenRouter, and custom OpenAI-compatible endpoints like Ollama/LM Studio with HTTP/2 pooling and sequential 429/5xx failover), and `promptcore.desktop` (Win32 hotkeys/keys/process/clipboard/elevation, single-thread Tk overlay/dialogs, runtime helpers, and read-only `config.yaml` + `state.json` persistence). |
| [`launch-video/`](launch-video/) | Launch Video v5 Pipeline | Deterministic 1080×1920 @ 60fps HTML/SVG + Playwright + FFmpeg renderer and Node.js 48 kHz procedural soundtrack generator (rendered `.mp4` files are excluded from Git). |

---

## Quick Start (Windows 10 / 11)

API keys are stored securely in **Windows Credential Manager** (service `PromptCore`), never in `config.yaml`. Tray toggles are saved automatically in `state.json` so your `config.yaml` stays untouched.

```powershell
cd affiner
.\scripts\setup.ps1                    # Cloud LLM + Cloud STT + Silero VAD v5.1.2 ONNX
# or: .\scripts\setup.ps1 -WithLocalSTT  # adds optional offline faster-whisper
uv run python scripts/check_setup.py
uv run affiner
```

On first launch (if no API key is configured yet), Affiner opens the **API Keys & Setup** dialog where you can paste a free-tier **Groq** key (covers both fast LLM refinement and Whisper STT), optional **Gemini** / **OpenRouter** backup keys, test your microphone, and toggle Voice Dictation.

---

## Default Hotkeys

All shortcuts are customizable in [`affiner/config.yaml`](affiner/config.yaml). Voice shortcuts and Push-to-Talk can be toggled on/off anytime from the system tray (**Voice Dictation → Enabled**).

| Action | Default Shortcut |
|---|---|
| **Refine Selected Text** | `Ctrl+Alt+Space` |
| **Voice Push-to-Talk (hold)** | Hold `Ctrl+Win` (hold `Shift` too for one-shot Mode 3 JSON) |
| **Voice Toggle Recording** | `Ctrl+Alt+Shift+Space` |
| **Mode 1 — Clean Only** | `Ctrl+Alt+1` |
| **Mode 2 — Enhanced Prompt** | `Ctrl+Alt+2` |
| **Mode 3 — Structured JSON** | `Ctrl+Alt+3` |
| **Cycle Active Mode** | `Ctrl+Alt+M` |
| **Undo Last Text Replace** | `Ctrl+Alt+Z` |
| **Re-run Last Voice Transcript** | `Ctrl+Alt+R` |

---

## Output Modes

1. **Mode 1 (`clean_only`, default):** Fixes typos, shorthand (`typed` only), vocal fillers, spoken coding syntax (`app dot py` → `app.py`, `dash b` → `-b`), self-corrections, and technical capitalization while protecting code blocks, URLs, file paths, and identifiers (`⟦n⟧`). Clean inputs take the `< 10 ms` local fast path with zero API calls.
2. **Mode 2 (`clean_plus_improved`):** Outputs a concise **Enhanced Prompt** tailored for AI coding assistants (ready to paste directly without duplicating the original text).
3. **Mode 3 (`structured_json`):** Converts natural language into schema-validated JSON (`goal`, `context`, `requirements`, `constraints`, `steps`, `expected_output`), with automatic 1-step repair retry on the next provider.

---

## Privacy & Security

- **Zero Secrets in Config:** API keys live strictly in Windows Credential Manager (`PromptCore`), never in `config.yaml`, and logs automatically redact keys and bearer tokens.
- **Excluded Apps:** When `KeePassXC.exe`, `1Password.exe`, or `Bitwarden.exe` is focused, both audio and text are forced 100% local (no cloud STT, LLM calls, pre-warming, or debug text logging).
- **Offline Controls:** Toggle **Allow Cloud Text** or **Allow Cloud Audio** live from the system tray menu (persisted to `state.json`), or edit `config.yaml` and click **Reload Config & Vocabulary**.

---

## Development, Testing & Packaging

### Run Test Suites
```powershell
cd promptcore && uv run pytest -q
cd affiner    && uv run pytest -q
```

### Build Standalone Windows Executable
```powershell
cd affiner && .\scripts\build.ps1   # dist\Affiner\Affiner.exe
```

See subproject READMEs for more details:
- [`affiner/README.md`](affiner/README.md)
- [`promptcore/README.md`](promptcore/README.md)
- [`launch-video/README.md`](launch-video/README.md)
