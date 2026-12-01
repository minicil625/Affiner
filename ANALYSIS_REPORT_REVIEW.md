# Review of `CODE_ANALYSIS_REPORT.md` — Verification Against Source

**Date:** October 27, 2026
**Method:** I checked every claim in `CODE_ANALYSIS_REPORT.md` by reading the code in `promptcore/` and `Text-improvement/`. I also cross-checked `IMPLEMENTATION_PLAN.md`, `PRD.md` and `README.md`. **Nothing was executed.** No scripts, tests or the app were run.

---

## 1. TL;DR

| Verdict | Count | Findings |
|---|---|---|
| ✅ Correct | 15 | 2.1, 2.2, 2.4, 2.5, 2.6, 3.1, 3.3, 3.4\*, 3.5, 3.6, 4.2, 4.3, 4.5, §5.1, §5.3 |
| ⚠️ Partially correct / overstated | 6 | 2.3, 3.2, 4.1, 4.4, §5.2, §5.4 |
| ❌ Factually wrong | 1 sub-claim | 3.2 part 2 ("cancelled hedge loser triggers a 30 s cooldown") |
| 🆕 Missed by the report | 7 | One of them is a **P0 data-loss bug** (selection truncation, see §4 N1) |

\* 3.4 is correct, but one of its suggested fixes (`conn_manager.close_all()`) isn't needed.

**Overall:** The report is accurate and well-sourced. Its line references match the code. Its weaknesses are:
1. **Priority inflation.** Several P0 items are really P1, and a few P1 items are really P2.
2. **One wrong sub-claim** (hedge cooldown).
3. **It misses the most severe bug in the codebase:** `max_chars` truncation silently deletes the user's text on paste.
4. It praises `DEFAULT_SHORTHAND` as "wise", but that map has its own corrupting entries (`lets → let's`, `r → are`).

---

## 2. Finding-by-Finding Verification

### P0 section (report §2)

#### 2.1 Mode 3 unmasking corrupts JSON — ✅ CORRECT · Priority P0 ✔️ agreed
- Verified in [prompt_engine.py](promptcore/promptcore/prompt_engine.py#L500-L508). `unmask()` is run on `json.dumps(data)` text, and the result is then `json.loads`-ed again.
- The problem is **worse than the report says**. It doesn't always fail loudly:
  - A span containing `"`, a raw newline (code fences) or `\U` (as in `C:\Users`) produces invalid JSON. The run then falls back to rules, as the report says.
  - A span like `C:\new\file` or `C:\temp` stays **valid JSON**, but `\n`, `\f` and `\t` get decoded into control characters. The output is **silently corrupted**.
- The masking detectors (`win_path`, `code_fence`, `inline_code`) produce exactly these spans, and the product targets developers. That makes this a core-path bug, so P0 is right.
- The recursive `_unmask_obj` fix the report suggests is correct.

#### 2.2 `shorthand.txt` `id => I'd`, `uri => URIs` — ✅ CORRECT · Priority: P0 acceptable as a *quick win*; real severity is P1
- Confirmed: [shorthand.txt](Text-improvement/shorthand.txt) line 90 has `id => I'd`, and [vocabulary.txt](Text-improvement/vocabulary.txt) line 83 has `uri => URIs`.
- `expand_shorthand` only skips tokens next to `_ . / - @`. So `user_id` is safe, because it gets masked as an identifier, but "user id" becomes "user I'd". This happens on the **fast path, with no LLM involved**.
- **Missed:** the report says `DEFAULT_SHORTHAND` "wisely omitted" bad entries. But [shorthand.py](promptcore/promptcore/rules/shorthand.py#L13-L91) contains:
  - `lets → let's`. This is very common: "this lets you…" becomes "this let's you…". The same entry is also in `shorthand.txt` line 95.
  - `r → are`. "write it in R" becomes "write it in Are", because `_apply_case` capitalises it.
  - `u → you`.
- Removing `init/min/max/arg` is a reasonable *opinion*, not a bug. Those expansions are grammatical, just stylistically aggressive.

#### 2.3 Multiple `tk.Tk()` across threads — ⚠️ PARTIALLY CORRECT · Priority: **should be P1, not P0**
- Confirmed: there are separate `tk.Tk()` roots in [overlay.py](Text-improvement/textprompt/overlay.py#L139), [tray_app.py](Text-improvement/textprompt/tray_app.py#L88) (and line 116), and [wizard.py](Text-improvement/textprompt/wizard.py#L83).
- **Overstated:** Tkinter (threaded Tcl) supports one interpreter per thread, as long as each interpreter is only touched from the thread that created it. The code does that: each dialog creates, uses and destroys its root on its own thread.
- The *real* risk is narrower. `Tcl_AsyncDelete: async handler deleted by the wrong thread` happens when Tk objects caught in reference cycles are garbage-collected on a different thread. That is intermittent, and it only affects two rarely used tray dialogs.
- Consolidating dialogs onto a single UI thread is still good hygiene, but this is not a "must fix before anything else" item.

#### 2.4 Undo appends instead of replacing — ✅ CORRECT · Priority P0 ✔️ agreed (core advertised feature that corrupts text)
- Confirmed in [injector.py](Text-improvement/textprompt/injector.py#L146-L170). `perform_undo` just pastes `original_text` at the caret.
- **Missed, and it makes this worse:**
  - `record.hwnd` is **never compared** with the current foreground window. Undo pastes into whatever window is active.
  - When undo is triggered from the **tray menu** ([tray_app.py](Text-improvement/textprompt/tray_app.py#L274)), the foreground window is the tray/pystray window, so the paste goes to the wrong place or nowhere.
- Caveats on the suggested fix:
  - `Shift+Left × len(text)` breaks with CRLF, multi-line text, auto-indenting editors and surrogate pairs.
  - Prefer native `Ctrl+Z` when `cur_hwnd == record.hwnd`. Otherwise, put the original on the clipboard and notify the user.

#### 2.5 Mode 3 repair retry hits the same provider — ✅ CORRECT · Priority: **should be P1**
- Confirmed in [prompt_engine.py](promptcore/promptcore/prompt_engine.py#L513-L552). No `post_guard` is passed, and `route()` returned success, so `get_candidates()` ranks the same provider first again. This deviates from plan §4.10 ("repair retry on the **next** provider").
- This affects success rate and quality, but it doesn't corrupt data: the fallback `{"goal": ...}` is still valid. So it's P1, not P0.
- **Missed, same loop:** `except (LLMError, …)` also retries when `route()` raised because **every provider failed or timed out**. That re-runs the whole chain, so worst-case latency doubles to about 2 × `timeout_ms` = **8 s** (Mode 3 timeout is 4000 ms). On attempt 2, the router/HTTP error text is also sent to the model as `repair_error`.

#### 2.6 Wizard is dead code + frozen startup command — ✅ CORRECT · Priority: **should be P1**
- Confirmed: nothing imports `wizard.py`. Also confirmed: `f'"{sys.executable}" -m textprompt.main'` would make `argparse` reject `-m` in the frozen exe ([wizard.py](Text-improvement/textprompt/wizard.py#L55)).
- It isn't P0 because keys can already be set via `scripts/setup.ps1` and the tray's **Manage API Keys…** item. This is a missing Task 6.3 feature, and the frozen-command bug is latent until the wizard is wired up.
- Also missing from the wizard, compared with plan Task 6.3: step 3 ("run a quick `check_providers` test") and step 4 ("set up per-mode routing automatically").

### P1 section (report §3)

#### 3.1 `PromptCache` double keys — ✅ CORRECT · Priority: **should be P2**
- Confirmed in [cache.py](promptcore/promptcore/cache.py#L59-L67). Two keys are stored per put, so effective capacity is about 128, and `process()` only ever reads the `*` key.
- The only effect is performance. 128 cached entries is still plenty for a hotkey tool, so this isn't P1.

#### 3.2 Hedge loser not counted / false 30 s cooldown — ⚠️ HALF RIGHT · Priority: P2
- **Part 1 ✅ correct:** usage is recorded only after `generate()` returns ([router.py](promptcore/promptcore/llm/router.py#L338-L359)). A cancelled loser is never counted, against plan §4.5 ("Both count toward usage"). The same applies to *any* request that fails, times out or early-aborts after tokens were consumed.
- **Part 2 ❌ wrong:** `_call_with_hedge` **returns the winner immediately** (lines 483–490). It abandons the loser's future via `executor.shutdown(wait=False)`, so the loser's `LLMTimeoutError("Stream cancelled…")` is never observed and `_handle_provider_error` is never called for it.
  - In Case 2 (lines 437–440), `cancel_primary` is set only *after* the primary has already failed. If it raised an `LLMError`, the cooldown is legitimate. If it was a `concurrent.futures.TimeoutError`, no cooldown is applied.
  - **There is no false cooldown.**
- A related real (minor) gap: when Case 1/2 fail over to `secondary` and that call raises, the `route()` hedge branch (lines 284–286) doesn't call `_handle_provider_error`. The secondary's 429/5xx therefore gets no cooldown.

#### 3.3 `save_config_field()` wipes comments + self-reload — ✅ CORRECT · Priority P1 ✔️ agreed
- Confirmed in [config.py](Text-improvement/textprompt/config.py#L161-L178). It does `safe_load` then `safe_dump`. `config.yaml` has many explanatory comments, and they are permanently lost on the first `Ctrl+Alt+M` press or privacy toggle.
- The watchdog → `reload_all()` → `cache.clear()` chain is also confirmed. Clearing the cache is wasteful but harmless.

#### 3.4 `reload_all()` doesn't reset auth-disabled providers — ✅ CORRECT (fix partly unnecessary) · Priority P1 ✔️
- Confirmed: `_disabled_auth`, `_cooldown_until` and `_unavailable_models` are never cleared ([main.py](Text-improvement/textprompt/main.py#L249-L278)).
- `conn_manager.close_all()` is **not needed**. `generate()` sends a fresh `Authorization` header on every request ([openai_compat.py](promptcore/promptcore/llm/openai_compat.py#L194-L209)), which overrides the stale client default.

#### 3.5 Mask before shorthand blocks custom slash shorthands — ✅ CORRECT, but niche · Priority: **should be P2**
- Confirmed: `r/w` and `tcp/ip` match `unix_path`. Only built-ins in `SLASH_EXCLUSIONS` are spared.
- Running mask first is a **deliberate and safer** deviation from the plan's order, and it's documented in the [pipeline.py](promptcore/promptcore/rules/pipeline.py#L1-L12) docstring. Keep it, and just add the suggested skip-list.

#### 3.6 Custom Mode 3 schema still validated with `StructuredPrompt` — ✅ CORRECT · Priority P2
- Confirmed. The report is internally inconsistent here: it lists this as P1 in §3 but as P2 in §7. P2 is right, since this is an opt-in advanced feature.

### Win32/OS section (report §4)

| # | Verdict | Notes | Correct priority |
|---|---|---|---|
| 4.1 `KEYEVENTF_EXTENDEDKEY` | ⚠️ Partial | Missing extended flag for `VK_RCONTROL`/`VK_RMENU`/`VK_LWIN`/`VK_RWIN` is real ([keys.py](Text-improvement/textprompt/keys.py#L152-L157)). The claim that the unconditional generic key-up "activates the menu bar" is speculative: Ctrl is also held during a `Ctrl+Alt` hotkey, so classic Alt-menu activation is unlikely. | P2 |
| 4.2 AltGr warning | ✅ Correct | The spec requires a startup check ([IMPLEMENTATION_PLAN.md](Text-improvement/IMPLEMENTATION_PLAN.md#L44)). Only a manual README workaround exists. Real for PL/DE/FR layouts (e.g. `AltGr+Z` = `ż`). | P1 (international users) / P2 otherwise |
| 4.3 Multi-monitor clamp | ✅ Correct | `winfo_screenwidth/height` = primary monitor only. | P2 |
| 4.4 PyInstaller paths | ⚠️ Overstated | Reading **works** when frozen: `textprompt.spec` bundles `config.yaml`/`vocabulary.txt`/`shorthand.txt` into `_internal/`, and `Path(__file__).parent.parent` resolves there. `builder.py` prompt loading is also fine. The real issue is **writes**: tray edits and `save_config_field` go into `_internal/`, get lost on rebuild or update, and fail under `Program Files`. | P1 (before distribution) |
| 4.5 RPM vs RPD headers | ✅ Correct | For Groq, `x-ratelimit-remaining-requests` is daily. Because it's compared with `rpm × margin` (≈3), it only blocks when the *daily* remaining count is ≤ 3. The impact is **under**-protection of RPM, not wrong blocking. | P2 |

### Polish section (report §5)

| # | Verdict | Notes |
|---|---|---|
| 5.1 `check_providers.py` | ✅ Correct | `last_headers` is unused. `json_ok` is only set to `False` on exceptions; JSON validity is never checked. There's no recommended-chain output. |
| 5.2 Pre-compile regexes | ⚠️ Correct but negligible | Python's `re` module already caches compiled patterns (up to 512). The gain is close to zero. |
| 5.3 Typo engine | ✅ Correct | `extra_dictionaries` is never used. The pickle cache isn't versioned. Duplicates `" endpoint"` (L126) and `"argument"` (L110/L243) confirmed. The duplicates are harmless; the dict keeps the last one. |
| 5.4 Clipboard legacy formats | ⚠️ Speculative | The original snapshot restores `CF_TEXT`/`CF_UNICODETEXT` consistently. Low value. |

### Summary matrix (report §6)
Mostly accurate: 12 detectors ✔️, Notepad harness ✔️, and 155 eval cases ✔️ (25 shared + 25 typed + **105 synthetic**, not 155 hand-written). Two cells are **too generous**:
- **Phase 1.2/1.4**, marked "Minor Fix / Complete": these miss the `max_chars` data-loss bug (N1 below).
- **Phase 2.2**: also has the `lets`/`r`/`u` entries, not just `id`/`uri`.

---

## 3. Corrected Priority List

| New priority | Item | Report said |
|---|---|---|
| **P0** | 🆕 N1: `max_chars` truncation deletes user text | *missed* |
| **P0** | 2.1 Mode 3 JSON unmasking | P0 ✔️ |
| **P0** | 2.4 Undo appends + wrong-window paste (+ N3) | P0 ✔️ |
| **P0 (quick win)** | 2.2 + 🆕 N2 shorthand/vocab data fixes (`id`, `lets`, `r`, `u`, `uri`) | P0 ✔️ (incomplete) |
| **P1** | 2.5 Mode 3 next-provider repair + 🆕 N4 double full-chain retry | P0 ⬇️ |
| **P1** | 2.6 Wire wizard + frozen startup command | P0 ⬇️ |
| **P1** | 2.3 Single Tk UI thread | P0 ⬇️ |
| **P1** | 3.3 Preserve `config.yaml` comments / suppress self-reload | P1 ✔️ |
| **P1** | 3.4 Reset router health state on reload | P1 ✔️ |
| **P1** | 4.4 User-writable config location for frozen builds | (unranked) |
| **P1/P2** | 4.2 AltGr startup warning | P1 |
| **P2** | 3.1 Cache double keys | P1 ⬇️ |
| **P2** | 3.2 Hedge-loser usage accounting (part 1 only) | P1 ⬇️ |
| **P2** | 3.5 Slash-shorthand masking, 3.6 custom schema | P1 ⬇️ |
| **P2** | 4.1, 4.3, 4.5, §5 items, 🆕 N5–N7 | P1/P2 |

---

## 4. Issues the Report Missed

**N1 — P0: Selection truncation causes silent data loss.**
[text_capture.py](Text-improvement/textprompt/text_capture.py#L321-L324) cuts the captured text to `max_chars` (6000) and sets `truncated=True`. But [main.py](Text-improvement/textprompt/main.py#L326-L341) never checks `cap.truncated`. It processes the first 6000 characters and pastes over the **entire** selection, so everything after character 6000 is deleted. Fix: if `cap.truncated`, abort with a notice ("Selection too long (N chars > 6000)") and restore the clipboard. Alternatively, process only the head and re-append the untouched tail.

**N2 — P1: More corrupting shorthand entries** (both in `DEFAULT_SHORTHAND` and `shorthand.txt`):
- `lets → let's` (the verb "lets" is very common)
- `r → are` ("in R")
- `u → you`

**N3 — P1 (fold into 2.4): Undo ignores the target window.**
`perform_undo` uses the *current* foreground HWND and never compares it with `record.hwnd`. Undo from the tray menu targets the tray window.

**N4 — P1 (fold into 2.5): Mode 3 retries the whole provider chain on `LLMError`.**
Worst case is about 8 s instead of 4 s when providers are slow or rate-limited. Router error text is also sent as the "repair" hint.

**N5 — P2: An empty selection still rewrites the clipboard.**
When no copy happens, `capture_selection` calls `restore_clipboard()`, which runs `EmptyClipboard` and re-sets only formats that came back as `str`/`bytes`. GDI-handle and delay-rendered formats are dropped. This violates the Task 1.2 AC ("An empty selection leaves the clipboard untouched"). Fix: skip the restore when the sequence number never changed.

**N6 — P2: Hot-reload races and double reloads.**
- `reload_all()` runs on the watchdog thread and swaps `engine.settings` and `pipeline.vocab` while the worker thread may be mid-`process()`.
- The tray's **Add Word to Vocabulary…** triggers *two* reloads: the explicit `on_added` callback plus the watchdog event.

**N7 — P2: SymSpell lifecycle gaps.**
- If `typo.enabled` starts as `false` and is turned on via hot-reload, SymSpell is never loaded. `_ready` is already set and `_symspell` is `None`, so typo correction silently stays off until restart.
- On a cold start, the first trigger can block for up to **3 s** in `wait_until_ready(timeout=3.0)` while the index builds. That's a latency spike on the "< 10 ms" fast path.

---

## 5. Bottom Line
- **Trust the report's facts:** about 90% of its claims check out exactly, with correct file and line references.
- **Don't trust its priorities as written.** Three of its six P0s (2.3, 2.5, 2.6) are P1, and three of its P1s (3.1, 3.5, 3.6) are P2.
- **Drop the "false cooldown" half of 3.2**, and skip the `close_all()` part of the 3.4 fix.
- **Add N1 (truncation data loss) at the top of the P0 list.** It is more severe than anything the report lists, and it is a one-line guard to fix.
