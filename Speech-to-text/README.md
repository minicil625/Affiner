# VoicePrompt AI (Cloud Free-Tier Edition)

**VoicePrompt AI** is an ultra-lightweight Windows speech-to-text & prompt refinement utility (`< 1%` idle CPU, `< 200 MB` RAM, **$0 cost**) that captures microphone audio via Push-to-Talk (`Ctrl+Win` hold) or Toggle (`Ctrl+Alt+Shift+Space`), trims silence locally with **Silero VAD**, transcribes speech using **Groq Whisper Turbo** (with **Gemini Audio** and optional local **`faster-whisper`** fallback), refines the transcript through **`promptcore`**, and auto-pastes the result directly into the active window while preserving your clipboard.

It shares its core engine (**`promptcore`**), API keys (Windows Credential Manager service **`PromptCore`**), and daily free-tier quota tracker (`%APPDATA%\PromptCore\usage.json`) with its sister project, **TextPrompt AI**.

---

## 1. Quick Start & Installation

### Prerequisites
- Windows 10 or Windows 11
- Working microphone
- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/) (`setup.ps1` prompts for confirmation before installing `uv` if missing)

### One-Command Setup
From PowerShell inside `Speech-to-text/`:

```powershell
# Default Cloud STT setup (downloads SHA-256-verified Silero VAD v5.1.2 ONNX into models/silero_vad.onnx):
.\scripts\setup.ps1

# Or include optional offline local faster-whisper (base.en / small.en int8):
.\scripts\setup.ps1 -WithLocalSTT
```

> **Custom Vocabulary:** `Speech-to-text/vocabulary.txt` is a lightweight user-override file layered automatically on top of the canonical base dictionary in `promptcore/promptcore/data/vocabulary.txt` (~225 tech terms & aliases). Edit it (or use **System Tray → Add Word to Vocabulary…**) to add custom terms without duplicating the built-in list.

### Verify STT & LLM Providers
```powershell
uv run python scripts/check_stt.py
uv run python ../promptcore/scripts/check_providers.py
```

### Run VoicePrompt AI
```powershell
uv run voiceprompt
```

---

## 2. Getting Free-Tier API Keys ($0 / No Credit Card)

Enter keys once in `setup.ps1`, the first-run wizard, or via **System Tray → Manage API Keys…** and both VoicePrompt AI and TextPrompt AI will share them automatically:

| Provider | Role in VoicePrompt AI | Free-Tier Sign-Up | Typical Free Limits |
|---|---|---|---|
| **Groq** | Primary STT (`whisper-large-v3-turbo`) + Mode 1/2 LLM | https://console.groq.com/keys | 20 RPM / 7,200 audio-s/hr STT · 30 RPM / 14,400 RPD LLM |
| **Google AI Studio (Gemini)** | Backup STT + Mode 3 JSON (`gemini-2.5-flash-lite`) + Single-Call Mode | https://aistudio.google.com/apikey | 15 RPM / 1,000 RPD (use a project with **no billing linked**) |
| **Cerebras** | Fast Mode 1 LLM fallback (`llama3.1-8b`) | https://cloud.cerebras.ai/ | 30 RPM / 14,400 RPD |
| **OpenRouter** | Backup `:free` LLM models | https://openrouter.ai/keys | 20 RPM / 50 RPD |

---

## 3. Hotkey Cheat-Sheet (Coexists with TextPrompt AI)

Both **VoicePrompt AI** and **TextPrompt AI** can run simultaneously without shortcut conflicts:

| Action | VoicePrompt AI (this app) | TextPrompt AI (sister app) |
|---|---|---|
| **Record / Trigger** | Hold **`Ctrl + Win`** (Push-to-Talk) or **`Ctrl + Alt + Shift + Space`** (Toggle) | `Ctrl + Alt + Space` |
| **One-Shot Structured JSON** | Hold **`Shift`** while pressing Push-to-Talk | `Ctrl + Alt + 3` |
| **Switch to Mode 1 (Clean Only)** | `Ctrl + Alt + Shift + 1` | `Ctrl + Alt + 1` |
| **Switch to Mode 2 (Clean + Improved)** | `Ctrl + Alt + Shift + 2` | `Ctrl + Alt + 2` |
| **Switch to Mode 3 (Structured JSON)** | `Ctrl + Alt + Shift + 3` | `Ctrl + Alt + 3` |
| **Cycle Active Mode** | `Ctrl + Alt + Shift + M` | `Ctrl + Alt + M` |
| **Re-run Last / Undo** | `Ctrl + Alt + Shift + R` (Re-run last transcript in active mode, 0 STT quota) | `Ctrl + Alt + Z` (Undo last replace) |

> **Note on `Ctrl + Win` Push-to-Talk:** Recording only begins after holding `Ctrl + Win` for `120 ms` with no other key pressed. If you press another key (such as `Ctrl + Win + D` or `Ctrl + Win + Left/Right` to switch virtual desktops), VoicePrompt cancels recording immediately so Windows shortcuts work normally. On release, VoicePrompt sends a neutral mask key-up (`0xE8`) so the Windows Start menu never pops open.

---

## 4. The 3 Output Modes

1. **Mode 1 — Clean (`clean_only`):**
   Strips vocalized pauses (`"um"`, `"uh"`), collapses word stutters (`"the the"`), converts spoken coding syntax (`"app dot py"` → `app.py`, `"git checkout dash b feature slash login"` → `` `git checkout -b feature/login` ``, `"camel case get user id"` → `getUserId`), resolves self-corrections (`"use sqlite wait actually postgres"` → `"Use PostgreSQL."`), and fixes technical capitalization.
2. **Mode 2 — Clean + Improved (`clean_plus_improved`):**
   Outputs the cleaned transcript followed by an `Enhanced Prompt:` section with clarifying context and edge-case reminders.
3. **Mode 3 — Structured JSON (`structured_json`):**
   Transforms your spoken intent into a schema-validated JSON object (`goal`, `context`, `requirements`, `constraints`, `steps`, `expected_output`).

---

## 5. Speech-to-Text Profiles & Privacy Controls

| Setting / Control | What It Does |
|---|---|
| `stt.profile: stt_cloud` *(default)* | Uses Groq Whisper Turbo → Gemini Audio → Local `base.en` fallback. |
| `stt.profile: stt_cloud_only` | Cloud STT only (Groq → Gemini), zero local model disk/RAM usage. |
| `stt.profile: stt_local_light` | Uses local `faster-whisper` (`base.en` int8 on CPU) as primary. |
| `stt.profile: stt_local_accurate` | Uses local `faster-whisper` (`small.en` int8 on CPU or `int8_float16` on CUDA). |
| `stt.allow_cloud_audio: false` | **Audio Privacy Gate:** Forces 100% local STT; zero audio bytes ever leave your PC. |
| `privacy.allow_cloud_text: false` | Forces 100% offline deterministic rule cleaning; zero text leaves your PC. |
| `privacy.exclude_training_providers: true` | Skips cloud free tiers that may train on free-tier inputs (e.g., unpaid Gemini / Mistral). |
| `privacy.excluded_apps` | When `KeePassXC.exe`, `1Password.exe`, or `Bitwarden.exe` is focused, both audio and text are forced offline automatically. |

---

## 6. Troubleshooting

- **`Ctrl + Win` & Start Menu:** Handled automatically via the 120 ms hold guard and `0xE8` mask key-up. You can also set `hotkeys.push_to_talk` to `"right_ctrl"` or `"mouse_x1"` in `config.yaml`.
- **Windows Terminal / PowerShell / Alacritty:** `config.yaml` automatically maps terminals to `ctrl+shift+v`.
- **Administrator Windows:** Windows UIPI blocks non-elevated apps from sending keystrokes to elevated windows. VoicePrompt detects this and shows *"Run VoicePrompt as admin to use in this window"*.
- **Build Standalone Executable:** Run `.\scripts\build.ps1` to produce `dist\VoicePromptAI\VoicePromptAI.exe`.
