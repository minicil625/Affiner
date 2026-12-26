# `promptcore` — Shared Deterministic Rule Engine & Cloud Free-Tier LLM Router

`promptcore` is the shared pure-Python core package powering both **TextPrompt AI** (`input_type="typed"`) and **VoicePrompt AI** (`input_type="transcript"`).

## Key Responsibilities

1. **Protected-Span Masking (`promptcore/masking.py`):**
   Replaces code fences, inline backticks, URLs, emails, Windows/Unix paths, filenames, CLI flags, semantic versions, `@mentions`, `#tags`, and `camelCase`/`snake_case`/`PascalCase` identifiers with unicode placeholders (`⟦0⟧`, `⟦1⟧`, …) before any rule or LLM sees the text.
2. **Deterministic Rule Pipeline (`promptcore/rules/`):**
   Executes in `< 5 ms`:
   - `fillers.py`: Strips vocalized pauses (`um`, `uh`, `er`, `hmm`), discourse fillers in filler positions, and word stutters (`the the`).
   - `spoken_syntax.py`: Converts `app dot py` $\to$ `app.py`, `dash b` $\to$ `-b`, `double dash force` $\to$ `--force`, `feature slash login` $\to$ `feature/login`, `camel case get user id` $\to$ `getUserId`, and wraps standalone CLI commands in backticks.
   - `shorthand.py` (`typed` only): Whole-word expansion (`pls` $\to$ `please`, `w/` $\to$ `with`, `b/c` $\to$ `because`, `thx` $\to$ `thanks`, etc.).
   - `corrections.py`: Resolves deterministic *"X, wait/actually, Y"* self-corrections and flags `has_correction_cue=True` when complex self-corrections require an LLM.
   - `capitalization.py`: Applies canonical tech vocabulary casing (~225 terms), sentence capitalization, and smart terminal punctuation.
3. **Canonical Tech Vocabulary (`promptcore/vocab.py` & `promptcore/data/vocabulary.txt`):**
   Ships a single canonical base dictionary of ~225 programming, AI, DevOps, and tool terms plus phonetic/alias mappings (`postgres => PostgreSQL`, `fast api => FastAPI`). Per-app `vocabulary.txt` files in `Text-improvement/` and `Speech-to-text/` layer cleanly on top as user overrides without duplicating the base list.
4. **Fast-Path Contract (`promptcore/signals.py`):**
   Skips the cloud API call completely in Mode 1 when `FastPathSignals` indicates all edits were handled deterministically.
5. **Multi-Provider Free-Tier Router (`promptcore/llm/`):**
   - 6 OpenAI-compatible presets (`groq`, `cerebras`, `gemini`, `openrouter`, `github_models`, `mistral`).
   - Persistent `httpx.Client(http2=True)` connection pooling + idle re-warming (`GET /models`).
   - Shared cross-process quota tracking in `%APPDATA%\PromptCore\usage.json` protected by `filelock`.
   - Shared API keys in Windows Credential Manager under service `PromptCore`.
   - Streamed Mode 1 with 600 ms first-token hedging and 20-char streaming early-abort guard.
6. **Shared Desktop Primitives (`promptcore/desktop/`):**
   Reusable Windows/Tkinter building blocks shared by both desktop apps:
   - `win32_keys.py` & `win32_process.py`: `SendInput` simulation, modifier release, foreground HWND / process lookup, and UIPI elevation detection.
   - `overlay.py` & `dialogs.py`: Non-focus-stealing floating status pill (`WS_EX_NOACTIVATE`) and thread-safe Tk dialogs.
   - `runtime.py`, `sounds.py`, & `config_io.py`: Single-instance named mutex, key-redacting rotating logger, audio cues, and comment-preserving YAML persistence.

## Running Tests & Benchmarks

```powershell
uv run pytest -q
uv run python scripts/check_providers.py
uv run python scripts/run_eval.py
```