# Affiner Simplification & Over-Engineering Analysis

> **Project goal:** Build a free, open-source Windows prompt-refinement tool that anyone can use (not a commercial/enterprise product).
> - **Step 1:** Make it genuinely effortless and useful for daily personal use.
> - **Step 2:** Make it easy for other people to download, configure, and use freely.

Across `promptcore/`, `Text-improvement/`, and `Speech-to-text/`, the codebase currently contains **17,596 lines of production Python** (excluding tests and `launch-video/`). The internal engineering quality is already well beyond what a personal/community open-source tool requires—the main risk now is carrying unnecessary complexity, concurrency edge cases, and onboarding friction.

This document classifies every over-engineered area into three actionable groups.

---

## Group 1: Over-Engineered — Needs Real-World Testing First (Questionable ROI)

*Do not delete these blindly yet. Daily-drive Affiner for 1–2 weeks first, then cut any component that does not noticeably improve your real workflow.*

| Component | Location & Size | Why ROI Is Questionable | How to Decide |
|---|---|---|---|
| **SymSpell typo engine + language guard + JSON index cache** | [`Text-improvement/textprompt/typo.py`](Text-improvement/textprompt/typo.py) (**931 LOC** + `symspellpy`) | Largest file in TextPrompt; exists only to power the `<10 ms` offline fast-path instead of a ~300 ms free Groq call. Heuristic spell-checkers risk mangling dev slang or mixed English/Indonesian typing. | Run 1 week with `modes.fast_path: false` vs `true`. If ~300 ms feels instant or SymSpell mangles real typing, remove all 931 LOC + `symspellpy`. |
| **Heavy deterministic regex rule pipeline** | [`promptcore/promptcore/rules/`](promptcore/promptcore/rules/) + [`promptcore/promptcore/signals.py`](promptcore/promptcore/signals.py) + [`Speech-to-text/voiceprompt/stt/signals.py`](Speech-to-text/voiceprompt/stt/signals.py) (**~1,430 LOC**) | Attempts to mimic an LLM with brittle regexes and 100-word stopword lists (`"app dot py"`, `"wait actually"`, `"he don't"`, `"fast a p i"`). A fast 8B LLM handles all of these better in any language. | Only worth keeping if you regularly run **100% offline**. Otherwise, keep [`masking.py`](promptcore/promptcore/masking.py) + light filler/shorthand cleanup and let the LLM handle grammar/corrections/spoken syntax. |
| **Incremental long-dictation STT streaming** | [`Speech-to-text/voiceprompt/incremental.py`](Speech-to-text/voiceprompt/incremental.py) (119 LOC) + `IncrementalVADTracker` in [`vad.py`](Speech-to-text/voiceprompt/vad.py) + session/retry glue in [`voiceprompt/main.py`](Speech-to-text/voiceprompt/main.py) (**~570 LOC total**) | Only activates when speaking **>15 s continuously** with a 500 ms pause, yet introduces background threads, audio prefix-popping races, session IDs, and failed-chunk retry queues. Groq Whisper already transcribes a 30 s clip in `<1 s` in one shot. | Check whether you regularly dictate >20 s monologues. If most prompts are 3–15 s, deleting this dramatically simplifies [`voiceprompt/main.py`](Speech-to-text/voiceprompt/main.py) (1,144 LOC). |
| **Silero ONNX VAD vs. built-in NumPy RMS VAD** | [`Speech-to-text/voiceprompt/vad.py`](Speech-to-text/voiceprompt/vad.py) (**590 LOC** + ~26 MB `onnxruntime` + external `.onnx` download in `setup.ps1`) | `vad.py` already includes a pure-NumPy RMS fallback, and Whisper + [`stt/guards.py`](Speech-to-text/voiceprompt/stt/guards.py) handle light noise and hallucinations. Silero ONNX adds packaging size and an external model download. | Test with `use_silero=False` in your actual room (AC/fan/keyboard noise). If RMS trims cleanly, drop `onnxruntime` and the model download; if noisy environments cause bad trims, keep Silero. |
| **Offline `faster-whisper` local STT & 4 STT profiles** | [`Speech-to-text/voiceprompt/stt/local_light.py`](Speech-to-text/voiceprompt/stt/local_light.py) (**219 LOC**) + 4 profiles in [`voiceprompt/config.py`](Speech-to-text/voiceprompt/config.py) | Adds 4 overlapping settings (`stt.profile`, `stt.chain`, `stt.allow_cloud_audio`, `stt.local_model`) and optional install paths for an offline mode rarely used when prompting cloud AI tools. | Decide if offline dictation matters to you. Even if kept, collapse the 4 profiles into a single `offline_fallback: true/false` toggle. |
| **Mode 3 (`structured_json`) + custom schema loader** | [`promptcore/promptcore/prompt_engine.py`](promptcore/promptcore/prompt_engine.py) (`_process_mode3`) + [`schemas.py`](promptcore/promptcore/prompts/schemas.py) + extra hotkeys (**~250 LOC** + 8 few-shots) | Modern AI assistants perform just as well with Mode 2's enhanced prose/bullets (which are also easier to skim and tweak before pressing Enter). Also emits empty `{}`/`[]`/`""` fields. | Track whether you actually use Mode 3 during 2 weeks of real use. If unused, cut it (or at minimum drop external custom JSON schema loading). |

---

## Group 2: Over-Engineered — Keep For Now (Freeze, Don't Expand)

*Verbose or slightly over-built, but each solves a real Windows or LLM reliability problem and is already isolated and tested. Freeze these modules—do not spend time rewriting or expanding them.*

| Component | Location & Size | Why Keep As-Is |
|---|---|---|
| **Multi-format clipboard backup/restore & privacy markers** | [`promptcore/promptcore/desktop/win32_process.py`](promptcore/promptcore/desktop/win32_process.py) (**539 LOC**) | Verbose Win32 code (`CF_HDROP`, `CF_DIB`, Win+V privacy flags, UIPI elevation detection), but wiping a user's copied screenshot or file destroys trust immediately. |
| **Non-activating Tk overlay pill & single-thread dialog host** | [`promptcore/promptcore/desktop/overlay.py`](promptcore/promptcore/desktop/overlay.py) (**510 LOC**) & [`dialogs.py`](promptcore/promptcore/desktop/dialogs.py) (**515 LOC**) | Heavy for a small status pill, but without `WS_EX_NOACTIVATE` and a single Tk thread, Tkinter steals focus (breaking paste) or crashes on Windows. |
| **Protected-span masking (`⟦n⟧`)** | [`promptcore/promptcore/masking.py`](promptcore/promptcore/masking.py) (**318 LOC**) | 12 priority regexes + `verify()` is nontrivial, but guaranteeing the LLM never corrupts code blocks, URLs, file paths, or CLI flags is one of Affiner's core strengths. |
| **Push-to-Talk hold guard & `0xE8` Start-menu mask** | [`Speech-to-text/voiceprompt/hotkeys.py`](Speech-to-text/voiceprompt/hotkeys.py) (**543 LOC**) | Complex state machine, but necessary so holding `Ctrl+Win` does not trigger the Windows Start Menu or break virtual desktop shortcuts. |
| **Vocabulary matching & fuzzy LLM hints** | [`promptcore/promptcore/vocab.py`](promptcore/promptcore/vocab.py) (**368 LOC** + `rapidfuzz`) | Slightly heavy (95-word English blocklist + fuzzy matching), but injecting domain terms into Whisper and LLM prompts noticeably improves accuracy with minimal maintenance. |
| **Persistent HTTP connection pooling** | [`promptcore/promptcore/llm/net.py`](promptcore/promptcore/llm/net.py) (**168 LOC**) | Small, clean module; reusing one `httpx.Client` per provider saves 100–300 ms per trigger. |
| **STT hallucination guards** | [`Speech-to-text/voiceprompt/stt/guards.py`](Speech-to-text/voiceprompt/stt/guards.py) (**200 LOC**) | Pure functions with zero external complexity; effectively filters common Whisper silence hallucinations (`"Thank you for watching."`). |
| **In-memory LRU cache** | [`promptcore/promptcore/cache.py`](promptcore/promptcore/cache.py) (**72 LOC**) | Tiny, zero-dependency, bug-free. |

---

## Group 3: Over-Engineered — Better Off Removed / Simplified Now

*Disproportionately complex, low or negative value for a free open-source tool, and the biggest sources of concurrency/maintenance drag. Removing these cuts **~2,100+ LOC** and drops **2 dependencies (`filelock`, `watchdog`)** immediately.*

| # | Component | Location & Size | Why Remove / Simplify Now | Simpler Replacement |
|---|---|---|---|---|
| **1** | **Request hedging & EMA latency ranking** | [`promptcore/promptcore/llm/router.py`](promptcore/promptcore/llm/router.py) (**723 LOC → ~180 LOC**) | ~450 LOC of `ThreadPoolExecutor`, racing futures, cancel events, loser-usage locks, and EMA re-ranking just to race 2 free APIs after 600 ms. Wastes quota and creates hard-to-debug concurrency edge cases. | Simple sequential loop over the configured chain: try provider #1 → on `429`/5xx/timeout set a short cooldown → try provider #2. |
| **2** | **SSE streaming & mid-stream early-abort** | [`promptcore/promptcore/llm/openai_compat.py`](promptcore/promptcore/llm/openai_compat.py) (**429 LOC → ~200 LOC**) | Affiner never streams text into the cursor—it waits for the full reply before pasting anyway. Streaming existed only for TTFT hedging and 20-char early abort, while Groq 8B completes entire replies in ~200 ms. | Plain non-streaming `POST /chat/completions` + the existing post-response guard. |
| **3** | **Cross-process token-bucket rate limiter & `filelock` `usage.json`** | [`promptcore/promptcore/llm/rate_limiter.py`](promptcore/promptcore/llm/rate_limiter.py) (**352 LOC** + `filelock`) | Tracks sliding 60 s windows, Go-duration `x-ratelimit-*` headers, 10% safety margins, and inode-cached cross-process file locks—even though a single user rarely approaches Groq's 14,400 RPD and APIs already return HTTP `429`. | In-memory cooldown on HTTP `429` (`retry-after` or 60 s) + simple in-memory daily counter for the tray menu. Removes `filelock`. |
| **4** | **Single-call Gemini multimodal mode** | [`Speech-to-text/voiceprompt/single_call.py`](Speech-to-text/voiceprompt/single_call.py) (189 LOC) + single-call path in [`gemini_audio.py`](Speech-to-text/voiceprompt/stt/gemini_audio.py) (**~340 LOC total**) | Disabled by default (`single_call: false`), Gemini-only, duplicates Mode 1/2/3 guard validation from `PromptEngine`, and doesn't outperform Groq Whisper + Groq LLM. | Delete completely; use standard `STT → PromptEngine`. |
| **5** | **Hand-rolled comment-preserving YAML editor + `watchdog` hot-reload + `providers.yaml` 3-layer merge** | [`promptcore/promptcore/desktop/config_io.py`](promptcore/promptcore/desktop/config_io.py) (**569 LOC → ~120 LOC** + `watchdog`) | ~250 LOC manually parsing YAML quotes, flow braces, and block scalars solely because tray toggles rewrite `config.yaml`, plus a background file-watcher thread and `suppress_file()` hooks even though the tray already has a **Reload Config** item. | Persist mutable tray toggles (`active_mode`, privacy switches) in a small `state.json` (~15 LOC) so `config.yaml` stays read-only and user comments are preserved for free. Rely on the tray's manual **Reload Config** instead of `watchdog`. |
| **6** | **Long-input parallel chunking (`>150` words)** | [`promptcore/promptcore/chunking.py`](promptcore/promptcore/chunking.py) (**112 LOC**) + branch in [`prompt_engine.py`](promptcore/promptcore/prompt_engine.py) (**~160 LOC total**) | Modern models handle 8k–1M context easily and inputs are already capped at 6,000 chars (~1,000 words). Splitting a 200-word prompt hurts cross-sentence coherence and adds a `ThreadPoolExecutor` for negligible gain. | Send the full masked prompt in one LLM call. |
| **7** | **6 hardcoded free-tier provider presets** | [`promptcore/promptcore/llm/providers.py`](promptcore/promptcore/llm/providers.py), [`config.py`](promptcore/promptcore/config.py), `setup.ps1`, wizards | Maintaining 6 sets of hardcoded RPM/RPD/TPM/TPD limits and model slugs guarantees model rot and intimidates new users during setup. | Keep **Groq** (default), **Gemini** (backup), **OpenRouter** (optional), plus a generic **`custom`** OpenAI-compatible base URL/model option (lets open-source users plug in Ollama, LM Studio, or any endpoint). |
| **8** | **Unused vendoring script & thin re-export shims** | [`promptcore/scripts/vendor.ps1`](promptcore/scripts/vendor.ps1) (37 LOC) + thin wrapper shims (`keys.py`, `overlay.py`, `sounds.py` in both apps, ~270 LOC) | `vendor.ps1` only applies when splitting into multiple repos; 6 thin files just re-export `promptcore.desktop`. | Delete `vendor.ps1` and import `promptcore.desktop` directly. |

---

## Suggested Refactoring Order (Group 3)

Execute Group 3 in 4 small, independent passes so tests stay green at every step:

1. **Pass A — LLM core diet (~1,150 LOC removed):** Remove hedging, EMA latency ranking, SSE streaming/early-abort, and `chunking.py`; replace `rate_limiter.py` + `filelock` with simple in-memory `429` cooldown + daily request count.
2. **Pass B — VoicePrompt dead-weight trim (~340 LOC removed):** Delete `single_call.py` and the single-call multimodal code in `gemini_audio.py`.
3. **Pass C — Config & watcher simplification (~420 LOC removed):** Move mutable tray toggles to `state.json`, remove the hand-rolled YAML editor, `watchdog`, and 3-layer `providers.yaml` merge.
4. **Pass D — Provider & repo cleanup (~300 LOC removed):** Trim presets to Groq / Gemini / OpenRouter / Custom OpenAI-compatible, remove `vendor.ps1` and thin re-export wrappers.

---

## Open-Source Readiness Checklist (Before Step 2 Public Sharing)

- [ ] **Add a `LICENSE` file** (e.g., MIT) at the repository root—without one, others cannot legally use or redistribute the tool freely.
- [ ] **Daily-drive for 1–2 weeks** and decide on **Group 1** items (especially SymSpell, heavy regex rules, incremental STT, Silero ONNX, and Mode 3).
- [ ] **Decide on single app vs. two apps:** If you keep using both TextPrompt and VoicePrompt equally, merge them into a single `Affiner.exe` (one tray icon, one `config.yaml`, one mode state, toggles for Text/Voice) to eliminate the duplicated 118-line configs and 13 separate hotkeys.
- [ ] **60-second onboarding:** Simplify the Quick Start to *"Download prebuilt Windows `.zip` from GitHub Releases → paste 1 free Groq API key → press hotkey"*.
