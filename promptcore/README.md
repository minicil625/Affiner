# `promptcore` — Shared Deterministic Rule Engine & Cloud Free-Tier LLM Router

`promptcore` is the shared pure-Python core package powering **Affiner** (`input_type="typed"` for selected text and `input_type="transcript"` for voice dictation).

## Key Responsibilities

1. **Protected-Span Masking (`promptcore/masking.py`):**
   Replaces code fences, inline backticks, URLs, emails, Windows/Unix paths, filenames, CLI flags, semantic versions, `@mentions`, `#tags`, and `camelCase`/`snake_case`/`PascalCase` identifiers with unicode placeholders (`⟦0⟧`, `⟦1⟧`, …) before any rule or LLM sees the text.
2. **Deterministic Rule Pipeline (`promptcore/rules/`):**
   Executes in `< 5 ms`:
   - `fillers.py`: Strips vocalized pauses (`um`, `uh`, `er`, `hmm`), discourse fillers in filler positions, and word stutters (`the the`).
   - `spoken_syntax.py`: Converts `app dot py` -> `app.py`, `dash b` -> `-b`, `double dash force` -> `--force`, `feature slash login` -> `feature/login`, `camel case get user id` -> `getUserId`, and wraps standalone CLI commands in backticks.
   - `shorthand.py` (`typed` only): Whole-word expansion (`pls` -> `please`, `w/` -> `with`, `b/c` -> `because`, `thx` -> `thanks`, etc.).
   - `corrections.py`: Resolves deterministic *"X, wait/actually, Y"* self-corrections and flags `has_correction_cue=True` when complex self-corrections require an LLM.
   - `capitalization.py`: Applies canonical tech vocabulary casing (~225 terms), sentence capitalization, and smart terminal punctuation.
3. **Canonical Tech Vocabulary (`promptcore/vocab.py` & `promptcore/data/vocabulary.txt`):**
   Ships a single canonical base dictionary of ~225 programming, AI, DevOps, and tool terms plus phonetic/alias mappings (`postgres => PostgreSQL`, `fast api => FastAPI`). `affiner/vocabulary.txt` layers cleanly on top as user overrides without duplicating the base list.
4. **Fast-Path Contract (`promptcore/signals.py`):**
   Skips the cloud API call completely in Mode 1 when `FastPathSignals` indicates all edits were handled deterministically.
5. **Multi-Provider Free-Tier Router (`promptcore/llm/`):**
   - 4 OpenAI-compatible presets: **Groq**, **Gemini**, **OpenRouter**, and **`custom`** (Ollama, LM Studio, vLLM, etc.).
   - Persistent `httpx.Client(http2=True)` connection pooling + idle re-warming (`GET /models`).
   - Sequential failover with reactive `429`/5xx/timeout cooldowns, `401`/`403` auth disable, and in-memory daily usage tracking.
   - Shared API keys in Windows Credential Manager under service `PromptCore`.
6. **Shared Desktop Primitives (`promptcore/desktop/`):**
   Reusable Windows/Tkinter building blocks for the desktop app:
   - `win32_keys.py`, `win32_hotkeys.py`, & `win32_process.py`: Native Win32 `RegisterHotKey`, `SendInput` simulation, modifier release, foreground HWND / process lookup, multi-format clipboard backup/restore, and UIPI elevation detection.
   - `overlay.py`, `tray.py`, & `dialogs.py`: Non-focus-stealing floating status pill (`WS_EX_NOACTIVATE`), system tray base class, and unified setup/API-key Tkinter dialog helpers.
   - `runtime.py`, `sounds.py`, `logging_setup.py`, & `config_io.py`: Single-instance named mutex, key-redacting rotating logger, procedural WAV audio cues, and read-only `config.yaml` + atomic `state.json` persistence.

## Running Tests

```powershell
uv run pytest -q
```