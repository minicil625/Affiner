# Affiner Simplification & Over-Engineering Analysis

> **Project goal:** Build a free, open-source Windows prompt-refinement tool that anyone can use (not a commercial/enterprise product).
> - **Step 1:** Make it genuinely effortless and useful for daily personal use.
> - **Step 2:** Make it easy for other people to download, configure, and use freely.

---

## Current Codebase Footprint (Post Round-2 Refactor)

After completing **Group 3 Round 1 (Passes A–D)** and **Group 3 Round 2 (Passes E–H)** (plus Mode 2 single-output cleanup), production Python dropped from **17,596 LOC → 15,279 LOC → 13,185 LOC** (`wc -l`, **−4,411 production LOC / −25.1%**), helper scripts dropped from **~1,246 LOC → 99 LOC** (one unified `check_setup.py`), `filelock` + `watchdog` were dropped, and the two separate desktop apps (`Text-improvement` + `Speech-to-text`) are now merged into a single unified [`affiner/`](affiner/) app.

Where the remaining **13,185 production LOC** (`wc -l` across `promptcore/promptcore` and `affiner/affiner`) live today:

| Subsystem | Production LOC | Share | Notes |
|---|---:|---:|---|
| [`affiner/affiner/`](affiner/affiner/) (unified desktop app) | **4,838** | 36.7% | `main.py` 1,192; `typo.py` 931; `vad.py` 590; `hotkeys.py` 488; `capture_inject.py` 353; `wizard.py` 333; `audio_recorder.py` 321; `tray_app.py` 263; `config.py` 243; `incremental.py` 119 |
| [`promptcore/promptcore/desktop/`](promptcore/promptcore/desktop/) | **2,523** | 19.1% | `win32_process.py` 539; `overlay.py` 510; `win32_keys.py` 311; `tray.py` 298; `dialogs.py` 270; `config_io.py` 216; `win32_hotkeys.py` 148; `runtime.py` 129; `sounds.py` 82 |
| [`promptcore/promptcore/`](promptcore/promptcore/) (core modules) | **1,828** | 13.9% | `prompt_engine.py` 668; `vocab.py` 368; `masking.py` 318; `secrets.py` 185; `config.py` 145; `cache.py` 72; `signals.py` 67 |
| [`affiner/affiner/stt/`](affiner/affiner/stt/) | **1,353** | 10.3% | `router.py` 300; `local_light.py` 219; `gemini_audio.py` 200; `guards.py` 200; `groq_whisper.py` 183; `base.py` 135; `signals.py` 81 |
| [`promptcore/promptcore/rules/`](promptcore/promptcore/rules/) | **1,286** | 9.8% | `shorthand.py` 291; `spoken_syntax.py` 260; `pipeline.py` 249; `corrections.py` 213; `capitalization.py` 182; `fillers.py` 85 |
| [`promptcore/promptcore/llm/`](promptcore/promptcore/llm/) | **1,013** | 7.7% | `openai_compat.py` 253; `router.py` 241; `net.py` 203; `rate_limiter.py` 118; `base.py` 97; `providers.py` 71 |
| [`promptcore/promptcore/prompts/`](promptcore/promptcore/prompts/) | **344** | 2.6% | `builder.py` 202 (trimmed to 3 examples per mode); `schemas.py` 123 |
| **Total Production Python** | **13,185** | **100%** | Plus [`affiner/scripts/check_setup.py`](affiner/scripts/check_setup.py) (**99 LOC**) and [`launch-video/`](launch-video/) (**1.1 MB**) |

> **Key Takeaway:** All clear Group 3 dead weight, duplication, and UI/config bloat has now been removed. The remaining large blocks are **Group 1** items to evaluate during 1–2 weeks of daily driving.

### Post-Merge Reclassification Summary (Impact of Unifying Into One App)

Reviewing the unified [`affiner/`](affiner/) architecture produced **two reclassifications** and shifted the ROI of **three Group 1 items**:

1. **Moved Group 2 → Group 1 — Vocabulary matching & fuzzy hints ([`vocab.py`](promptcore/promptcore/vocab.py), 368 LOC + `rapidfuzz`):** Canonical tech casing and SymSpell exemptions are only needed if you keep Group 1's offline fast-path (#1 SymSpell & #2 regex rules), and modern cloud LLMs already recognize standard tech terms without fuzzy `rapidfuzz` hints. For cloud usage, passing custom project words from `vocabulary.txt` to Whisper's `initial_prompt` takes ~25 LOC with zero `rapidfuzz` dependency.
2. **New Group 2 item — `promptcore.desktop` single-consumer indirection (1,061 LOC):** `BaseTrayApp[T]` (`tray.py`), `dialogs.py`, `config_io.py`, `win32_hotkeys.py`, and `runtime.py` were factored out specifically so *two* desktop apps could share them. Now they have only **one** consumer (`affiner/`). Keep frozen in **Group 2** for now (collapsing `promptcore/desktop/` into `affiner/` would mostly move ~800 LOC and only delete ~200–300 LOC of glue, while keeping `promptcore` separate preserves fast 1.6 s headless tests).
3. **Group 1 #8 (`UndoManager`) & #10 (`Re-run Last Voice Transcript`) — Stronger cut candidates:** In a single unified tray menu they create awkward mode-specific asymmetry (a text-only *Undo* next to a voice-only *Re-run Last*, while native `Ctrl+Z` already undoes both text and voice pastes in standard GUI apps).
4. **Group 1 #7 (`StatusOverlay`) — Narrower ROI question:** No longer duplicated across two processes; its value now hinges almost solely on whether you want the **live mic-level pill during Voice PTT** (text refinement finishes in <1 s). Still stays in Group 1 because removing it also removes all single-thread Tk `ui_runner` marshalling across `dialogs.py` and `wizard.py` (~630 LOC total).
5. **Group 2 items strengthened by the merge:** [`net.py`](promptcore/promptcore/llm/net.py) (one shared HTTP/2 pool across Text LLM, Voice LLM, and Groq STT) and [`win32_process.py`](promptcore/promptcore/desktop/win32_process.py) (one shared multi-format clipboard backup/restore path for both text and voice paste) both deliver *higher* value per line in the unified app.

---

## Group 1: Over-Engineered — Needs Real-World Testing First (Questionable ROI)

*Status: **Pending 1–2 weeks of daily driving** (**~5,110 LOC / ~38.7%** of production Python, deduplicated). Do not delete blindly—test each item in your real workflow and cut any component whose practical value doesn't justify its complexity.*

| # | Component | Location & Size | Why ROI Is Questionable | How to Decide |
|---|---|---|---|---|
| **1** | **SymSpell typo engine + language guard + JSON index cache** | [`affiner/affiner/typo.py`](affiner/affiner/typo.py) (**931 LOC** + `symspellpy`) | Largest specialist module in `affiner`; exists solely to power the `<10 ms` offline fast-path instead of a ~300 ms free Groq call. Heuristic spell-checkers risk mangling dev slang or mixed English/Indonesian typing. | Run 1 week with `modes.fast_path: false` vs `true`. If ~300 ms feels instant or SymSpell mangles real typing, remove all 931 LOC + `symspellpy`. |
| **2** | **Heavy deterministic regex rule pipeline** | [`promptcore/promptcore/rules/`](promptcore/promptcore/rules/) + [`signals.py`](promptcore/promptcore/signals.py) + [`stt/signals.py`](affiner/affiner/stt/signals.py) (**~1,434 LOC**) | Attempts to mimic an LLM with brittle regexes and 100-word stopword lists (`"app dot py"`, `"wait actually"`, `"he don't"`, `"fast a p i"`). A fast 8B LLM handles all of these better in any language. | Only worth keeping if you regularly run **100% offline**. Otherwise keep [`masking.py`](promptcore/promptcore/masking.py) + light cleanup and let the LLM handle grammar, corrections, and spoken syntax. |
| **3** | **Incremental long-dictation STT streaming** | [`affiner/affiner/incremental.py`](affiner/affiner/incremental.py) (119 LOC) + `IncrementalVADTracker` in [`vad.py`](affiner/affiner/vad.py) + `peek_active_slice`/`pop_prefix_samples` in [`audio_recorder.py`](affiner/affiner/audio_recorder.py) + worker glue in [`affiner/main.py`](affiner/affiner/main.py) (**~650 LOC total**) | Only activates when speaking **>15 s continuously** with a 500 ms pause, yet introduces background threads, `bisect` chunk slicing, session IDs, and failed-chunk retry queues. Groq Whisper already transcribes a 30 s clip in `<1 s` in one shot. | Check whether you regularly dictate >20 s monologues. If most prompts are 3–15 s, deleting this dramatically simplifies [`affiner/main.py`](affiner/affiner/main.py) (1,192 LOC) and [`audio_recorder.py`](affiner/affiner/audio_recorder.py) (321 LOC). |
| **4** | **Silero ONNX VAD vs. built-in NumPy RMS VAD** | [`affiner/affiner/vad.py`](affiner/affiner/vad.py) (**590 LOC** + ~26 MB `onnxruntime` + external `.onnx` download in `setup.ps1`) | `vad.py` already includes a pure-NumPy RMS fallback, and Whisper + [`stt/guards.py`](affiner/affiner/stt/guards.py) handle light noise and hallucinations. Silero ONNX adds packaging weight and an external download step. | Test with `use_silero=False` in your actual room (AC/fan/keyboard noise). If RMS trims cleanly, drop `onnxruntime` and the `.onnx` download; if noisy rooms cause bad trims, keep Silero. |
| **5** | **Offline `faster-whisper` local STT & 4 STT profiles** | [`affiner/affiner/stt/local_light.py`](affiner/affiner/stt/local_light.py) (**219 LOC**) + 4 profiles in [`affiner/config.py`](affiner/affiner/config.py) | Adds 4 overlapping settings (`stt.profile`, `stt.chain`, `stt.allow_cloud_audio`, `stt.local_model`) and optional install paths for an offline mode rarely used when prompting cloud AI tools. | Decide if offline dictation matters to you. Even if kept, collapse the 4 profiles into a single `offline_fallback: true/false` toggle. |
| **6** | **Mode 3 (`structured_json`) + custom schema loader** | [`prompt_engine.py`](promptcore/promptcore/prompt_engine.py) (`_process_mode3`, ~120 LOC) + [`schemas.py`](promptcore/promptcore/prompts/schemas.py) (123 LOC) + extra hotkeys & few-shots (**~350 LOC**) | Modern AI assistants perform just as well with Mode 2's enhanced prose/bullets (easier to skim and edit before pressing Enter). Custom external JSON schema loading + 1-step repair retry adds extra surface area. | Track whether you actually use Mode 3 during 2 weeks of real use. If unused, cut Mode 3 (or at minimum drop external custom JSON schema loading). |
| **7** | **Floating Tkinter `StatusOverlay` pill + Caret tracking** | [`promptcore/promptcore/desktop/overlay.py`](promptcore/promptcore/desktop/overlay.py) (**510 LOC**) + cross-thread `ui_runner` glue across `dialogs.py` & `wizard.py` (**~120 extra LOC**) | Beyond its own 510 LOC of Win32 `WS_EX_NOACTIVATE` + `GetGUIThreadInfo` caret tracking (which fails in Electron/Chromium/VS Code/Windows Terminal and falls back to bottom-center anyway), `StatusOverlay` is the **sole reason** dialogs/wizards need single-thread Tk marshalling (`run_on_ui_thread`, `owns_root`, `launch_wizard_with_runner`). Post-merge, its value rests almost entirely on the Voice PTT mic-level bar. | Run 1 week with `ui.overlay: false`. If tray icon color + start/stop chimes are enough feedback during Voice PTT, remove `overlay.py` and all `ui_runner` marshalling (~630 LOC). |
| **8** | **1-step `UndoManager` & `Ctrl+Alt+Z` hotkey** *(stronger cut candidate post-merge)* | [`affiner/affiner/capture_inject.py`](affiner/affiner/capture_inject.py) (**~110 LOC**) + hotkey + tray item | In all standard GUI apps (`ctrl+v`), `perform_undo()` literally just sends **`Ctrl+Z`**—which already undoes both text and voice pastes natively. Post-merge, keeping a text-only Undo item in the unified tray menu creates asymmetry with voice dictation. | Notice over 2 weeks whether you naturally press `Ctrl+Z` or ever reach for `Ctrl+Alt+Z`. If you just use `Ctrl+Z`, delete `UndoManager` and `perform_undo()`. |
| **9** | **In-memory `PromptCache` LRU + `_settings_fingerprint` + session telemetry** | [`promptcore/promptcore/cache.py`](promptcore/promptcore/cache.py) (72 LOC) + `_settings_fingerprint()` in [`prompt_engine.py`](promptcore/promptcore/prompt_engine.py) (~65 LOC) + `_last_telemetry` (~40 LOC) | Humans almost never type or dictate the exact character-for-character same prompt twice in one session—yet `PromptEngine` maintains a fingerprint hashing settings and file `mtime_ns` just to avoid stale cache hits. | Check logs after 2 weeks: if `path=cache` is near 0% outside manual testing, remove `PromptCache` and `_settings_fingerprint()`. |
| **10** | **`Re-run Last Voice Transcript` (`Ctrl+Alt+R`) + `_LastTranscriptState`** *(stronger cut candidate post-merge)* | [`affiner/affiner/main.py`](affiner/affiner/main.py) (**~110 LOC**, including `from_tray` focus restore) | Adds atomic state snapshots, privacy pinning, and `SetForegroundWindow` focus tricks just to re-run the previous voice utterance in another mode—and adds a voice-only history item to the unified tray menu alongside text-only Undo. | Track if you actually press `Ctrl+Alt+R` over 2 weeks. If you pick the right mode up front (or just re-speak in 3 s), remove it together with #8. |
| **11** | **Vocabulary matching & fuzzy LLM hints** *(reclassified from Group 2)* | [`promptcore/promptcore/vocab.py`](promptcore/promptcore/vocab.py) (**368 LOC** + `rapidfuzz`) | Ships a 95-word English blocklist, canonical tech-casing map, and `rapidfuzz` fuzzy matcher mainly to serve SymSpell (#1) and offline regex rules (#2). Modern cloud LLMs already recognize `FastAPI`, `PostgreSQL`, and `kubectl` without fuzzy hint injection. | Tied to #1 and #2: if you keep offline fast-path, keep `vocab.py`; if you rely on cloud LLMs, replace all 368 LOC + `rapidfuzz` with ~25 LOC reading custom words from `vocabulary.txt` for Whisper's `initial_prompt`. |

---

## Group 2: Over-Engineered — Keep For Now (Freeze, Don't Expand)

*Status: **Frozen** (**~3,065 LOC / ~23.3%** of production Python, deduplicated). Verbose or slightly over-built, but each solves a real Windows, privacy, or LLM reliability problem (or would cause unnecessary churn to dismantle right now) and is already isolated and tested. Do not spend time rewriting or expanding these.*

| Component | Location & Size | Why Keep As-Is |
|---|---|---|
| **`promptcore.desktop` two-app abstraction boundary** *(New post-merge)* | [`tray.py`](promptcore/promptcore/desktop/tray.py) (298), [`dialogs.py`](promptcore/promptcore/desktop/dialogs.py) (270), [`config_io.py`](promptcore/promptcore/desktop/config_io.py) (216), [`win32_hotkeys.py`](promptcore/promptcore/desktop/win32_hotkeys.py) (148), [`runtime.py`](promptcore/promptcore/desktop/runtime.py) (129) (**1,061 LOC**) | Originally abstracted (`BaseTrayApp[T]`, `load_merged_settings`, `launch_wizard_with_runner`, `run_win32_hotkey_loop`) so two separate apps could share them; now has only **one** consumer (`affiner/`). Frozen because relocating 2.5k LOC across packages is high churn for ~200–300 LOC savings and keeping `promptcore` separate preserves 1.6 s headless core tests. Only collapse into `affiner/` if you later rewrite the desktop UI or remove `StatusOverlay`. |
| **Multi-format clipboard backup/restore & privacy markers** | [`promptcore/promptcore/desktop/win32_process.py`](promptcore/promptcore/desktop/win32_process.py) (**539 LOC**) | Verbose Win32 code (`CF_HDROP`, `CF_DIB`, Win+V privacy flags, UIPI elevation detection), but wiping a user's copied screenshot or file destroys trust immediately—and post-merge it protects **both** Text and Voice pastes via one unified `inject_text()` path. |
| **Protected-span masking (`⟦n⟧`)** | [`promptcore/promptcore/masking.py`](promptcore/promptcore/masking.py) (**318 LOC**) | 12 priority regexes + `verify()` is nontrivial, but guaranteeing the LLM never corrupts code blocks, URLs, file paths, or CLI flags is one of Affiner's core strengths. |
| **Audio pre-roll / post-roll ring buffer** | [`affiner/affiner/audio_recorder.py`](affiner/affiner/audio_recorder.py) (core ~249 LOC of 321) | Keeps first and last syllables from clipping on Push-to-Talk. *(Incremental `peek_active_slice`/`pop_prefix_samples` methods are counted under Group 1 #3.)* |
| **Push-to-Talk hold guard & `0xE8` Start-menu mask** | [`affiner/affiner/hotkeys.py`](affiner/affiner/hotkeys.py) (PTT section, ~230 LOC of 488) | Complex state machine, but necessary so holding `Ctrl+Win` does not open the Windows Start Menu or break virtual desktop shortcuts. When `voice.enabled` is toggled off in the tray, PTT hooks and mic streams are completely stopped (0 idle overhead). |
| **Persistent HTTP connection pooling** | [`promptcore/promptcore/llm/net.py`](promptcore/promptcore/llm/net.py) (**203 LOC**) | Small, clean module; even higher ROI post-merge since Text LLM, Voice LLM, and Groq Whisper STT now share one warm `httpx.Client` pool in a single process. |
| **STT hallucination guards** | [`affiner/affiner/stt/guards.py`](affiner/affiner/stt/guards.py) (**200 LOC**) | Pure functions with zero external complexity; effectively filters common Whisper silence hallucinations (`"Thank you for watching."`). |
| **Keyring secret caching & log redaction** | [`promptcore/promptcore/secrets.py`](promptcore/promptcore/secrets.py) (**185 LOC**) | Small, self-contained, prevents API keys from ever leaking into logs or `config.yaml`. |
| **Procedural WAV audio cues** | [`promptcore/promptcore/desktop/sounds.py`](promptcore/promptcore/desktop/sounds.py) (**82 LOC**) | Tiny, stdlib-only (`wave` + `winsound`), zero external assets or maintenance burden. |

---

## Group 3 (Round 2 — Completed Archive)

*Status: **Completed.** Cut production Python from **15,279 → 13,185 LOC** (**−2,094 production LOC**) and helper scripts from **~1,246 → 99 LOC**, while merging the two separate apps into one unified [`affiner/`](affiner/) desktop app.*

| # | Status | Component | Before → After | What Was Done |
|---|---|---|---|---|
| **1** | Done | **Two duplicated desktop apps (`Text-improvement` & `Speech-to-text`)** | 2 apps (`textprompt` + `voiceprompt`, 7,813 LOC) → 1 unified [`affiner/`](affiner/) app (**6,192 LOC**) | Merged into one system-tray app (`Affiner`, `'A'` monogram), 1 `config.yaml`, 1 `state.json`, 1 active mode, 1 shared HTTP/LLM/quota pool, Text hotkeys + toggleable Voice Dictation (`voice.enabled`), 1 `capture_inject.py`, 1 `setup.ps1`, 1 `build.ps1`, and 1 `affiner.spec`. |
| **2** | Done | **Oversized 8-shot prompt harness** | [`builder.py`](promptcore/promptcore/prompts/builder.py) (**315 → 202 LOC**) | Trimmed from 8 few-shots to **3 concise, high-signal examples** per `(mode, input_type)` (~60% fewer system tokens per request; removed stale `filelock` example). |
| **3** | Done | **Dual hotkey backend (`pynput` fallback) & `AltGr` `ToUnicodeEx` scanner** | [`win32_keys.py`](promptcore/promptcore/desktop/win32_keys.py) (**399 → 311 LOC**), [`win32_hotkeys.py`](promptcore/promptcore/desktop/win32_hotkeys.py) (**172 → 148 LOC**) | Removed `shortcut_to_pynput_format`, `check_altgr_conflicts`, and `create_pynput_hotkey_listener`; global hotkeys use native Win32 `RegisterHotKey` only (clear toast on conflict), keeping `pynput` strictly for optional Voice PTT hold/release. |
| **4** | Done | **Over-built Tkinter dialog & wizard subsystem** | [`dialogs.py`](promptcore/promptcore/desktop/dialogs.py) (**515 → 270 LOC**) + 2 wizards (**521 LOC**) → 1 [`wizard.py`](affiner/affiner/wizard.py) (**333 LOC**) | Unified `Manage API Keys…` and Setup Wizards into one **API Keys & Setup** dialog with inline `Clear` buttons, replaced `"Add Word to Vocabulary…"` Tk dialog with `"Open vocabulary.txt"`, and removed async `/models` pre-verification plumbing. |
| **5** | Done | **Config & privacy knob sprawl** | Across `promptcore` & `affiner` configs, tray, capture/inject | Removed `exclude_training_providers`, `ProviderPreset.trains_on_free_data`, `busy_behavior: queue` (hardcoded ignore), `backup_formats: text_only` (always `"all"`), `auto_select_all`, and `wait_for_release`. |
| **6** | Done | **Oversized eval harness & overlapping check scripts** | Deleted `run_eval.py` (473 LOC), `check_providers.py` (195 LOC), `check_stt.py` (147 LOC) → 1 [`check_setup.py`](affiner/scripts/check_setup.py) (**99 LOC**) | Removed synthetic template eval harness (keeping real unit & corpus tests in `pytest`) and unified LLM + STT diagnostics into one lightweight script. |

- [x] **Pass E — Prompt & config diet**
- [x] **Pass F — Hotkey & script cleanup**
- [x] **Pass G — Dialog & wizard consolidation**
- [x] **Pass H — Single-app merge (`affiner/`)**

---

## Group 3 (Round 1 — Completed Archive)

*Status: **Completed in commit `f6bb8c2`.** Removed **2,317 production LOC** (**3,429 net lines** including tests/scripts), deleted **9 files**, and dropped **2 runtime dependencies (`filelock`, `watchdog`)**.*

| # | Status | Component | Before → After | What Was Done |
|---|---|---|---|---|
| **1** | Done | **Request hedging & EMA latency ranking** | [`router.py`](promptcore/promptcore/llm/router.py) (**723 → 241 LOC**) | Replaced `ThreadPoolExecutor` racing, cancel events, and EMA re-ranking with sequential failover + reactive `429`/5xx/timeout cooldowns, `401`/`403` auth disable, `404` model disable, and post-guard retry. |
| **2** | Done | **SSE streaming & mid-stream early-abort** | [`openai_compat.py`](promptcore/promptcore/llm/openai_compat.py) (**429 → 253 LOC**) | Removed SSE streaming and cancel/early-abort hooks; uses plain non-streaming `POST /chat/completions`. |
| **3** | Done | **Cross-process token-bucket rate limiter & `filelock` `usage.json`** | [`rate_limiter.py`](promptcore/promptcore/llm/rate_limiter.py) (**352 → 118 LOC**, dropped `filelock`) | Replaced sliding windows, `ProviderLimits`, and `filelock` `usage.json` with a thread-safe in-memory daily counter + `parse_duration_seconds`. |
| **4** | Done | **Single-call Gemini multimodal mode** | Deleted `single_call.py` (189 LOC); [`gemini_audio.py`](affiner/affiner/stt/gemini_audio.py) (**373 → 200 LOC**) | Removed `SingleCallResult`, `transcribe_and_refine()`, and `STTConfig.single_call`. |
| **5** | Done | **Hand-rolled YAML editor + `watchdog` + `providers.yaml` merge** | [`config_io.py`](promptcore/promptcore/desktop/config_io.py) (**569 → 216 LOC**, dropped `watchdog`) | Kept `config.yaml` read-only, persisted tray/wizard toggles atomically in `state.json`, removed `ConfigWatcher`/`watchdog`, kept manual tray reload. |
| **6** | Done | **Long-input parallel chunking (`>150` words)** | Deleted `chunking.py` (112 LOC) + branch in [`prompt_engine.py`](promptcore/promptcore/prompt_engine.py) | Full masked prompt is sent in a single LLM call. |
| **7** | Done | **6 hardcoded free-tier provider presets** | [`providers.py`](promptcore/promptcore/llm/providers.py), [`config.py`](promptcore/promptcore/config.py), [`secrets.py`](promptcore/promptcore/secrets.py), wizard, `setup.ps1` | Trimmed to 4 presets: **Groq**, **Gemini**, **OpenRouter**, and **`custom`** (configurable `base_url` + optional API key for Ollama/LM Studio/vLLM). |
| **8** | Done | **Unused vendoring script & thin re-export shims** | Deleted `vendor.ps1` + 6 wrapper files (`keys.py`, `overlay.py`, `sounds.py` in both apps) | Removed all 7 files and imported `promptcore.desktop` directly. |

- [x] **Pass A — LLM core diet**
- [x] **Pass B — VoicePrompt dead-weight trim**
- [x] **Pass C — Config & watcher simplification**
- [x] **Pass D — Provider & repo cleanup**

---

## Open-Source Readiness Checklist (Before Step 2 Public Sharing)

- [ ] **Add a `LICENSE` file** (e.g., MIT) at the repository root—without one, others cannot legally use or redistribute the tool freely.
- [x] **Execute Round 2 Group 3 (Passes E–H)** — cut another 2,094 production LOC and merged into one unified `affiner/` app.
- [ ] **Daily-drive for 1–2 weeks** and decide on **Group 1** items (SymSpell, heavy regex rules, `vocab.py`, incremental STT, Silero ONNX, Mode 3, `StatusOverlay`, `UndoManager`, `PromptCache`, `Re-run Last`).
- [ ] **60-second onboarding:** Simplify the Quick Start to *"Download prebuilt Windows `.zip` from GitHub Releases → paste 1 free Groq API key → press hotkey"*.
- [ ] **Optional repo cleanup:** Consider moving `launch-video/` (1.1 MB) to a separate branch/repo and updating `PROJECT_EXPLAINED.md` before public release.
