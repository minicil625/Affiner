# Comprehensive Codebase Analysis Report — TextPrompt AI & `promptcore`

**Date:** October 27, 2026  
**Scope:** Static analysis of `promptcore/` (shared core library) and `Text-improvement/` (`textprompt` desktop application) against `PRD.md` (v1.1.0), `IMPLEMENTATION_PLAN.md`, and `README.md`.  
**Execution Status:** 100% Static Analysis (No code or scripts were executed).

---

## 1. Executive Summary

The codebase implements **Phases 0 through 6** of the `IMPLEMENTATION_PLAN.md` and `PRD.md` with a clean, modular architecture separating the pure-Python text processing engine (`promptcore`) from the Win32 desktop client (`textprompt`).

### Key Strengths
1. **Clean Architectural Separation:** `promptcore` has zero OS/UI/clipboard dependencies, making it immediately reusable by the sister project (**VoicePrompt AI**) via `input_type="typed" | "transcript"`.
2. **Thoughtful Performance Engineering:** Persistent `httpx.Client(http2=True)` pooling (`net.py`), event-driven clipboard sequence polling (`GetClipboardSequenceNumber` every 5 ms in `text_capture.py`), static prefix-cacheable system prompts (`prompts/builder.py`), and a `< 10 ms` local deterministic fast path (`rules/pipeline.py` + `typo.py`) directly address the latency targets.
3. **Defense-in-Depth Privacy & Safety:** Protected-span masking (`⟦n⟧`), key redaction in logs (`KeyRedactingFormatter`), password-manager process exclusions (`excluded_apps`), and streaming early-abort guards (`is_answering_prefix`) are well-structured.

### High-Level Verdict
While the architecture and test coverage are strong, static analysis revealed **10 concrete bugs/defects**, **6 specification/plan gaps**, and several **Win32/Tkinter threading and UX hazards** that should be fixed before production use or packaging.

---

## 2. Critical & High-Priority Bugs (Must Fix — P0)

### 2.1. Mode 3 Unmasking Corrupts Valid JSON When Protected Spans Contain Quotes or Newlines
- **Location:** `promptcore/promptcore/prompt_engine.py` (Lines 500–505)
- **Code:**
  ```python
  def _parse_and_validate_mode3(raw_json_str: str) -> StructuredPrompt:
      data = extract_json_object(raw_json_str)
      # Recursively unmask all string values inside the JSON dict before validation
      unmasked_json_str = unmask(json.dumps(data, ensure_ascii=False), pipe_res.spans)
      unmasked_data = json.loads(unmasked_json_str)
  ```
- **Problem:** `unmask()` performs raw string replacement on the serialized JSON text (`json.dumps(data)`). If any masked span `⟦n⟧` contains double quotes (`"`), backslashes (`\`, such as Windows paths like `C:\Users\Ben\file.py`), or literal newlines (such as fenced code blocks ```` ```...``` ````), raw string replacement injects unescaped characters directly into the JSON string literal. The subsequent `json.loads(unmasked_json_str)` immediately raises `json.JSONDecodeError` (a subclass of `ValueError`), causing Mode 3 to fail both attempts and fall back to rules!
- **Fix:** Recursively traverse the parsed Python `data` (`dict` / `list` / `str`) and call `unmask(v, pipe_res.spans)` on string leaf values **instead** of serializing to JSON and re-parsing:
  ```python
  def _unmask_obj(obj: Any, spans: list[str]) -> Any:
      if isinstance(obj, str):
          return unmask(obj, spans)
      if isinstance(obj, list):
          return [_unmask_obj(i, spans) for i in obj]
      if isinstance(obj, dict):
          return {unmask(str(k), spans): _unmask_obj(v, spans) for k, v in obj.items()}
      return obj
  ```

### 2.2. `shorthand.txt` Maps `"id"` $\to$ `"I'd"` (Corrupts Technical Prompts)
- **Location:** `Text-improvement/shorthand.txt` (Line 90), `Text-improvement/vocabulary.txt` (Line 83)
- **Problem:**
  1. `shorthand.txt` line 90 defines `id => I'd` (and lines 36, 46, 58–62 define `cfg => config`, `arg => argument`, `init => initialize`, `config => configuration`, `min => minimum`, `max => maximum`). In a developer tool, typing *"pass the user id to the endpoint"* will be expanded by `expand_shorthand()` into **`"Pass the user I'd to the endpoint."`**! Note that `promptcore/rules/shorthand.py` (`DEFAULT_SHORTHAND`) wisely omitted `id => I'd`, but `Text-improvement/shorthand.txt` included it.
  2. `vocabulary.txt` line 83 maps singular `uri => URIs` (plural) instead of `uri => URI` and `uris => URIs`.
- **Fix:** Remove `id => I'd` (and overly aggressive code token expansions like `init => initialize`, `min => minimum`, `max => maximum`, `arg => argument`) from `shorthand.txt`, and fix `uri => URI` in `vocabulary.txt`.

### 2.3. Multiple `tk.Tk()` Root Instances Across Threads Risk Tcl/Tk Crashes
- **Location:** `Text-improvement/textprompt/overlay.py` (Line 139), `Text-improvement/textprompt/tray_app.py` (Lines 88, 116), `Text-improvement/textprompt/wizard.py` (Line 83)
- **Problem:** `StatusOverlay` runs a persistent `tk.Tk()` mainloop on the `status-overlay` daemon thread. When the user clicks **"Add Word to Vocabulary…"** or **"Manage API Keys…"** in the system tray, `tray_app.py` spawns a *new* thread and instantiates a second `tk.Tk()` root window. In CPython on Windows, Tcl/Tk is thread-bound; creating and destroying multiple `tk.Tk()` interpreters across different threads causes `Tcl_AsyncDelete: async handler deleted by the wrong thread` or intermittent process crashes.
- **Fix:** Route all Tkinter dialogs (`simpledialog`, API key manager, wizard) through the single UI thread owned by `StatusOverlay` (using `tk.Toplevel(root)` via its command queue), or launch dialogs as a lightweight subprocess (`subprocess.Popen([sys.executable, "--dialog", ...])`).

### 2.4. `UndoManager` (`Ctrl+Alt+Z`) Appends Text Instead of Replacing When Selection Is Cleared
- **Location:** `Text-improvement/textprompt/injector.py` (Lines 146–170)
- **Problem:** When `replace_selection()` pastes the refined text via `Ctrl+V`, almost all Windows editors (Chrome, VS Code, Notepad, Slack) collapse the selection and place the caret at the **end** of the newly pasted text. When the user later presses `Ctrl+Alt+Z`, `perform_undo()` calls `replace_selection(text=record.original_text, ...)`, which simply sends `Ctrl+V`. Because nothing is selected anymore, `original_text` is **pasted right after `replaced_text`** rather than replacing it!
- **Fix:** Since the original replacement was performed via a native `Ctrl+V` in the target app, the target app's own undo stack already recorded the paste as a single atomic edit! `perform_undo()` should either send a native `Ctrl+Z` to the target `HWND` (if `cur_hwnd == record.hwnd`), or select backwards (`Shift+Left` $\times$ `len(replaced_text)`) before pasting `original_text`.

### 2.5. Mode 3 Validation Retry Calls the Same Provider Instead of Failing Over
- **Location:** `promptcore/promptcore/prompt_engine.py` (Lines 513–552)
- **Specification Reference:** `IMPLEMENTATION_PLAN.md` §4.10: *"Mode 3: pydantic validation. On failure, **one repair retry on the next provider** with the error appended, then fallback `{"goal": <clean text>}`."*
- **Problem:** `_process_mode3()` does **not** pass a `post_guard` to `self.router.route()`. Instead, it runs `self.router.route()` inside `for attempt in range(2):` and validates the JSON *after* `router.route()` returns. Because `router.route()` succeeded from the router's perspective, the first provider is not marked as failed or skipped on `attempt == 1`. Consequently, `attempt == 1` sends the repair prompt to the **exact same #1 provider** rather than the next provider in the chain.
- **Fix:** Pass `exclude_providers: set[str]` to `router.route()` on the repair attempt (excluding the provider that produced invalid JSON on `attempt == 0`), or integrate the repair callback inside `LLMRouter.route()`.

### 2.6. First-Run Wizard (`wizard.py`) Is Dead Code & Breaks Under PyInstaller
- **Location:** `Text-improvement/textprompt/wizard.py` (Lines 46–68), `Text-improvement/textprompt/main.py`
- **Problem:**
  1. `wizard.py` implements Task 6.3 (`run_first_run_wizard_if_needed` and `set_start_with_windows`), but **nothing in `main.py` or `tray_app.py` ever imports or calls `wizard.py`**!
  2. In `wizard.py` line 55: `cmd = executable_cmd or f'"{sys.executable}" -m textprompt.main'`. When frozen by PyInstaller (`getattr(sys, "frozen", False)` is `True`), `sys.executable` is `TextPromptAI.exe`. Running `"TextPromptAI.exe" -m textprompt.main` on Windows startup will fail immediately because `argparse` in `main.py` rejects `-m textprompt.main`!
- **Fix:**
  1. Call `run_first_run_wizard_if_needed()` at startup in `main.py` before starting the tray loop, and add a `"Start with Windows"` checkbox item in `tray_app.py`.
  2. In `set_start_with_windows()`, check `if getattr(sys, "frozen", False): cmd = f'"{sys.executable}"'`.

---

## 3. Medium-Priority Bugs & Architectural Flaws (Should Fix — P1)

### 3.1. `PromptCache` Wildcard Key Doubles Storage & Halves Effective Capacity
- **Location:** `promptcore/promptcore/cache.py` (Lines 28–68)
- **Problem:** `PromptCache.put()` writes **two** keys into `self._store` on every call when `provider` and `model` are passed: `key = (mode, input_type, provider, model, digest)` and `wildcard_key = (mode, input_type, "*", "*", digest)`. Because `self.capacity` is checked against `len(self._store)` (`while len(self._store) > self.capacity:`), storing two keys per item reduces the effective 256-entry LRU cache to **128 items**. Moreover, `PromptEngine.process()` (line 214) *only* queries `self.cache.get(mode=active_mode, input_type=self.input_type, text=text)` with default `provider="*"` and `model="*"`, so the provider-specific key is never read!
- **Fix:** Either key the cache strictly on `(mode, input_type, digest)` (storing `(output, provider, model)` as the value tuple so telemetry can also report the cached provider/model), or only store one entry per `put()`.

### 3.2. Hedging Loser Is Not Counted Toward Quota & Triggers False 30s Cooldown
- **Location:** `promptcore/promptcore/llm/router.py` (Lines 364–501)
- **Specification Reference:** `IMPLEMENTATION_PLAN.md` §4.5: *"Hedge winner: Cancel the losing request. **Both count toward usage.**"*
- **Problem:**
  1. Usage is only recorded in `_call_single()` *after* `self.backend.generate()` returns an `LLMResult`. When a hedged request loses and is cancelled via `cancel_event.set()`, `generate()` raises `LLMTimeoutError("Stream cancelled by hedge winner")`, skipping `self.rate_limiter.record_usage()`. Thus, the losing hedged request is **never** counted toward rate-limit usage.
  2. If the cancelled loser raises `LLMTimeoutError` before the winner finishes (or in Case 2 on line 440), `self._handle_provider_error(exc)` treats `LLMTimeoutError` as a real provider failure and places the provider into a **30-second cooldown** (`self._cooldown_until[exc.provider] = now + 30.0`)!
- **Fix:** Distinguish `LLMCancelledError` from `LLMTimeoutError`, do not penalize a cancelled hedge loser with a 30s cooldown, and record estimated input token usage when a hedged request is dispatched.

### 3.3. `save_config_field()` Wipes All Comments in `config.yaml` & Triggers Self-Reload Loop
- **Location:** `Text-improvement/textprompt/config.py` (Lines 161–179), `Text-improvement/textprompt/main.py` (Lines 209–248)
- **Problem:**
  1. Pressing `Ctrl+Alt+M` to cycle modes calls `save_config_field(self.config_path, "modes", "default", self.active_mode)`, which loads `config.yaml` with `yaml.safe_load` and overwrites it with `yaml.safe_dump`. This **permanently deletes all YAML comments and section headers** in `config.yaml` on the first mode switch.
  2. Overwriting `config.yaml` triggers the `watchdog` `ConfigWatcher`, which fires `reload_all()` 250 ms later—re-parsing `vocabulary.txt`, `shorthand.txt`, and **clearing the entire `PromptCache` (`self.engine.cache.clear()`)** just because the user switched modes!
- **Fix:**
  1. Use a targeted regex replacement on the `default: ...` line (or `ruamel.yaml`) so comments and formatting in `config.yaml` are preserved.
  2. Suppress `ConfigWatcher` events for self-initiated saves, and do not clear `PromptCache` when only the active mode changes (since `PromptCache` is already keyed by `mode`).

### 3.4. `reload_all()` Does Not Reset Router Auth/Model Disables After Key Update
- **Location:** `Text-improvement/textprompt/main.py` (Lines 249–279), `promptcore/promptcore/llm/net.py` (Lines 36–71)
- **Problem:** When a provider returns HTTP `401/403`, `LLMRouter` adds it to `self._disabled_auth` and prompts *"Check API key for `<provider>`"*. When the user opens **Manage API Keys…** in the tray and saves a valid key, `on_saved` calls `self.on_reload()` (`reload_all()`). However, `reload_all()` does **not** clear `self.engine.router._disabled_auth`, `_cooldown_until`, or `self.engine.conn_manager.close_all()`. As a result, the provider remains disabled until the user restarts the app!
- **Fix:** Add a `router.reset_health_state()` and `conn_manager.close_all()` call inside `reload_all()`.

### 3.5. Pipeline Ordering: `mask()` Before `shorthand()` Blocks Custom Slash Shorthands
- **Location:** `promptcore/promptcore/rules/pipeline.py` (Lines 122–147) vs. `IMPLEMENTATION_PLAN.md` Task 2.2
- **Problem:** `IMPLEMENTATION_PLAN.md` Task 2.2 specifies the order: `shorthand (typed only) → fillers → spoken_syntax → mask → corrections → capitalization`. `pipeline.py` runs `mask()` in Step 1 and `expand_shorthand()` in Step 5. While masking code fences and URLs first is smart, running the `unix_path` detector (`[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+`) in Step 1 means any slash-based shorthand not hardcoded in `masking.SLASH_EXCLUSIONS` (e.g. if a user adds `r/w => read/write` or `tcp/ip => TCP/IP` to `shorthand.txt` or `vocabulary.txt`) gets masked as a file path in Step 1 and is never expanded or cased in Steps 5–7!
- **Fix:** Pass ` set(self.shorthand_map.keys()) | vocab_aliases` into `mask(..., skip_identifiers=...)` and check `skip_lower` for `unix_path` tokens as well.

### 3.6. Custom Mode 3 JSON Schema Is Overridden by `StructuredPrompt.model_validate`
- **Location:** `promptcore/promptcore/prompt_engine.py` (Lines 497–508)
- **Problem:** When `settings.schemas.structured_json` points to a custom JSON schema file, `load_custom_schema()` loads it and sends it to the LLM provider. However, `_parse_and_validate_mode3()` still validates the response against the hardcoded `StructuredPrompt` Pydantic model (`StructuredPrompt.model_validate(unmasked_data)`), which drops any custom schema fields and fails if the custom schema does not require a `goal` field.
- **Fix:** If `self.settings.schemas.structured_json != "default"`, validate that the parsed response is a non-empty `dict` matching the top-level `required` keys of the custom schema rather than forcing `StructuredPrompt.model_validate()`.

---

## 4. Win32, OS & Multi-Monitor Edge Cases (P1 / P2)

### 4.1. `release_modifiers()` Missing `KEYEVENTF_EXTENDEDKEY` for Right-Side Modifiers
- **Location:** `Text-improvement/textprompt/keys.py` (Lines 152–199)
- **Problem:** In Win32 `SendInput`, `VK_RCONTROL` (`0xA3`), `VK_RMENU` (`0xA5` / Right Alt / `AltGr`), `VK_LWIN` (`0x5B`), and `VK_RWIN` (`0x5C`) are extended keys. Sending `KEYEVENTF_KEYUP` without `KEYEVENTF_EXTENDEDKEY` (`0x0001`) fails to release physical Right-Ctrl or Right-Alt (`AltGr`) in many Win32 and DirectInput applications. Additionally, unconditionally sending `KEYEVENTF_KEYUP` for `VK_MENU` when Alt was *not* pressed can activate the target window's menu bar (`File / Edit`) and steal focus from the text control.
- **Fix:**
  1. Set `KEYEVENTF_EXTENDEDKEY = 0x0001` when `vk in (VK_RCONTROL, VK_RMENU, VK_LWIN, VK_RWIN, VK_INSERT, VK_DELETE)`.
  2. Only send key-up events for modifiers that `GetAsyncKeyState` actually reports as pressed (`is_key_pressed(vk)`), rather than unconditionally sending key-ups for `(VK_CONTROL, VK_MENU, VK_SHIFT)` on lines 195–196.

### 4.2. Missing `AltGr` Keyboard Layout Startup Warning
- **Location:** `Text-improvement/textprompt/hotkeys.py` (Lines 158–194)
- **Specification Reference:** `IMPLEMENTATION_PLAN.md` Section 0: *"All shortcuts are configurable, and a startup check warns about conflicts (including `AltGr` = `Ctrl+Alt` keyboard layouts)."*
- **Problem:** On European and International keyboard layouts, pressing `AltGr` generates `Ctrl+Alt` at the OS level. `RegisterHotKey` with `MOD_CONTROL | MOD_ALT` **succeeds** on these layouts, silently intercepting `AltGr+1/2/3/M/Z` and preventing the user from typing characters mapped to those keys.
- **Fix:** Query `GetKeyboardLayout(0)` / `VkKeyScanExW` at startup for keys `1`, `2`, `3`, `m`, `z` with `Ctrl+Alt` state `(shift_state & 6) == 6`; if any configured `ctrl+alt+<key>` maps to a printable `AltGr` character on the current layout, log a warning and show a startup toast advising the user to switch to `ctrl+shift+...`.

### 4.3. Multi-Monitor Clipping in `StatusOverlay`
- **Location:** `Text-improvement/textprompt/overlay.py` (Lines 200–209)
- **Problem:** `root.winfo_screenwidth()` and `root.winfo_screenheight()` return only the **primary monitor's** resolution. If the user is working on a secondary monitor (where `caret_pos[0]` is `< 0` or `> screen_w`), `min(screen_w - w - 16, max(16, caret_pos[0]))` clamps the status pill onto the edge of the primary monitor instead of appearing near the caret on the active monitor.
- **Fix:** Use `MonitorFromPoint` / `GetMonitorInfoW` (or `GetSystemMetrics(SM_XVIRTUALSCREEN)` / `SM_CXVIRTUALSCREEN`) to clamp coordinates to the active monitor's work area.

### 4.4. PyInstaller Frozen Resource & Config Path Handling
- **Location:** `Text-improvement/textprompt/config.py` (Lines 120–122), `promptcore/promptcore/prompts/builder.py` (Line 16)
- **Problem:** When packaged via PyInstaller (`textprompt.spec`), `Path(__file__).resolve().parent.parent` points inside `_internal/` (i.e. `sys._MEIPASS`). While read-only bundled assets (`*.md`, `frequency_dictionary_en_82_765.txt`) live in `_internal/`, user-modifiable files (`config.yaml`, `vocabulary.txt`, `shorthand.txt`) should either live next to `TextPromptAI.exe` (`Path(sys.executable).parent`) or be copied to `%APPDATA%\TextPrompt\` on first run so edits and updates survive across builds and work under standard non-admin permissions.

### 4.5. `RateLimiter` Header Override Conflates RPM and RPD Headers
- **Location:** `promptcore/promptcore/llm/rate_limiter.py` (Lines 109–118, 165–178)
- **Problem:** `record_usage()` parses `rem_req = _parse_int_header(headers, "x-ratelimit-remaining-requests", "x-ratelimit-remaining-requests-day")` into a single number, and `has_capacity()` compares `rem_req <= max(1, int(lim.rpm * margin))`. For Groq, `x-ratelimit-remaining-requests` is the **daily** remaining request count (RPD), whereas `lim.rpm` is the **per-minute** limit!
- **Fix:** Track remaining RPM, RPD, TPM, and TPD separately when parsing provider rate-limit headers, and compare each against its corresponding limit (`lim.rpm`, `lim.rpd`, `lim.tpm`, `lim.tpd`).

---

## 5. Low-Priority Improvements & Polish (P2)

1. **`check_providers.py` Incomplete Telemetry Output (`promptcore/scripts/check_providers.py`):**
   - `last_headers` (line 126) and `json_ok` (line 130) are captured during benchmarking but never used to populate `limits` in `providers.yaml` or printed in the Markdown table.
   - Add a final section that prints the **recommended per-mode `chain`** sorted by measured `ttft_p50_ms` (Mode 1) and `total_p50_ms` with `json_ok=True` (Modes 2/3), fulfilling Task 0.3 AC.
2. **Pre-compile Multi-Word Vocabulary Regexes (`promptcore/rules/capitalization.py`):**
   - `apply_vocabulary_casing()` (lines 55–62) calls `re.compile(...)` inside a loop for every multi-word alias in `vocab.canonical_map` on every trigger. Pre-compiling a single alternation regex on `Vocabulary` initialization will cut rule execution time even further.
3. **`TypoEngine` Extra Dictionaries & Pickle Cache Versioning (`Text-improvement/textprompt/typo.py`):**
   - Wire `settings.typo.extra_dictionaries` into `TypoEngine` (currently unused).
   - Include a hash/mtime of `frequency_dictionary_en_82_765.txt` and `_SEED_ENGLISH_FREQUENCIES` in the pickle cache filename or header so dictionary updates automatically invalidate `symspell.pkl`.
   - Clean up the duplicate `" endpoint"` (with leading space, line 126) and duplicate `"argument"` (lines 110, 243) in `_SEED_ENGLISH_FREQUENCIES`.
4. **Clipboard Backup Format Filtering (`Text-improvement/textprompt/text_capture.py`):**
   - When backing up all clipboard formats (`backup_formats: all`), if `CF_UNICODETEXT` (`13`) is backed up, also skip synthesized legacy text formats `CF_TEXT` (`1`), `CF_OEMTEXT` (`7`), and `CF_LOCALE` (`16`) so restoring `CF_UNICODETEXT` allows Windows to auto-synthesize clean matching text formats without encoding mismatches.

---

## 6. Summary Matrix: Plan & PRD Compliance

| Phase / Task | Component | Status | Notes / Action Needed |
|---|---|---|---|
| **Phase 0.1–0.2** | `uv` Workspace, `secrets.py`, `setup.ps1` | ✅ Complete | Clean keyring + env var fallback |
| **Phase 0.3** | `check_providers.py` | ⚠️ Partial | Benchmarks work; needs rate-limit header parsing & recommended chain printout |
| **Phase 0.4** | Notepad Baseline Harness | ✅ Complete | Implemented in `tests/test_latency.py` (`--notepad`) |
| **Phase 1.1** | `hotkeys.py` (`RegisterHotKey` + `pynput`) | ⚠️ Partial | Needs `AltGr` layout conflict warning at startup |
| **Phase 1.2** | `keys.py` + `text_capture.py` | ⚠️ Minor Fix | Add `KEYEVENTF_EXTENDEDKEY` for right-side modifiers in `keys.py` |
| **Phase 1.3** | `injector.py` (Replace, Restore, Undo) | ❌ Bug | `perform_undo()` needs to replace or send `Ctrl+Z`, not append at caret |
| **Phase 1.4** | `main.py` Orchestrator & Mutex | ✅ Complete | Exact timing log format and single-instance mutex present |
| **Phase 2.1** | `masking.py` (`⟦n⟧` spans) | ✅ Complete | 12 priority detectors; allow custom slash shorthands to bypass `unix_path` |
| **Phase 2.2** | `rules/*` & `vocab.py` | ❌ Data Bug | Remove `id => I'd` from `shorthand.txt`; fix `uri => URI` in `vocabulary.txt` |
| **Phase 2.3** | `typo.py` (SymSpell + Language Guard) | ⚠️ Minor Fix | Wire `typo.extra_dictionaries`; version `symspell.pkl` cache |
| **Phase 3.1** | `openai_compat.py`, `providers.py`, `net.py` | ✅ Complete | HTTP/2 pooling, warm-up, SSE streaming, 20-char early abort |
| **Phase 3.2** | `rate_limiter.py` & `router.py` | ⚠️ Minor Fix | Count cancelled hedge loser in quota; don't cooldown cancelled loser; reset auth on reload |
| **Phase 3.3–3.4** | `prompt_engine.py`, `prompts/*`, `cache.py` | ❌ Bug | Fix Mode 3 JSON unmasking (`_parse_and_validate_mode3`), Mode 3 next-provider retry, and `PromptCache` duplicate keys |
| **Phase 3.5** | Mode Switching | ⚠️ Minor Fix | Preserve YAML comments in `save_config_field()` |
| **Phase 4.1–4.4** | Eval Corpus & `run_eval.py` | ✅ Complete | 155 total cases, response caching, KPI assertions |
| **Phase 5.1–5.4** | `config.py`, `tray_app.py`, `overlay.py`, `sounds.py` | ⚠️ Threading | Avoid multiple `tk.Tk()` instances across threads; multi-monitor overlay clamping |
| **Phase 6.1–6.4** | Hardening, Wizard, PyInstaller, Docs | ⚠️ Unwired | Wire `wizard.py` into `main.py` / `tray_app.py` and fix frozen startup command |

---

## 7. Prioritized Action Plan

1. **Immediate (P0 — Correctness & Stability):**
   - Fix `_parse_and_validate_mode3` in `promptcore/promptcore/prompt_engine.py` to unmask Python dict/list values recursively instead of unmasking raw JSON strings.
   - Remove `id => I'd` (and code-colliding shorthands) from `Text-improvement/shorthand.txt` and fix `uri => URI` in `Text-improvement/vocabulary.txt`.
   - Fix `perform_undo` in `Text-improvement/textprompt/injector.py` so `Ctrl+Alt+Z` replaces the last pasted text (or triggers native undo) instead of appending.
   - Pass excluded providers on Mode 3's repair retry so retry actually routes to the *next* provider.
   - Wire `wizard.py` into `main.py` / `tray_app.py`, fix `set_start_with_windows` for frozen PyInstaller builds, and consolidate Tkinter windows onto a single UI thread (or subprocess).
2. **Next (P1 — Quota, Config & Win32 Polish):**
   - Fix `PromptCache` in `promptcore/promptcore/cache.py` so each cached item stores a single key.
   - Fix `LLMRouter._call_with_hedge` in `promptcore/promptcore/llm/router.py` so cancelled hedge losers don't trigger a 30s provider cooldown and still record input token usage.
   - Preserve comments in `save_config_field()` (`Text-improvement/textprompt/config.py`) and reset router disabled/cooldown state in `reload_all()` (`Text-improvement/textprompt/main.py`).
   - Add `KEYEVENTF_EXTENDEDKEY` handling in `Text-improvement/textprompt/keys.py` and multi-monitor bounds checking in `Text-improvement/textprompt/overlay.py`.
3. **Final Polish (P2 — Diagnostics & Extensibility):**
   - Enhance `check_providers.py` to print recommended routing chains and parse rate-limit headers.
   - Wire `typo.extra_dictionaries` in `typo.py` and support custom JSON schemas in `_parse_and_validate_mode3`.
