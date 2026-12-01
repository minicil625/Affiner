# TextPrompt AI & `promptcore`: How Everything Works (A Guide for Beginner Programmers)

This guide explains **every technical idea in this project**, in plain language and with everyday analogies. You don't need to know Windows programming, networking, or AI APIs to follow it. If you know basic Python (variables, functions, classes, `if`/`for`), you're ready.

> **How to read this:** Every section follows the same order: *what it is → an analogy → how this project uses it → where to find it in the code.* Skip around freely. There's a **glossary** at the end.

---

## Table of Contents
1. [The Big Picture: What Does This App Do?](#1-the-big-picture-what-does-this-app-do)
2. [How the Project Is Organized (Two Folders, One Engine)](#2-how-the-project-is-organized-two-folders-one-engine)
3. [The Journey of One Keypress (End-to-End)](#3-the-journey-of-one-keypress-end-to-end)
4. [Part A: The Windows App (`Text-improvement/textprompt`)](#4-part-a-the-windows-app-text-improvementtextprompt)
5. [Part B: The Brain (`promptcore`)](#5-part-b-the-brain-promptcore)
6. [Part C: Talking to AI Over the Internet](#6-part-c-talking-to-ai-over-the-internet)
7. [Part D: Configuration, Secrets & Privacy](#7-part-d-configuration-secrets--privacy)
8. [Part E: Tools, Tests & Packaging](#8-part-e-tools-tests--packaging)
9. [Python Concepts Used Throughout](#9-python-concepts-used-throughout)
10. [Glossary](#10-glossary)

---

## 1. The Big Picture: What Does This App Do?

### The one-sentence version
You **select some messy text** in any program (Chrome, VS Code, Slack, Notepad…), press **`Ctrl+Alt+Space`**, and the text gets **cleaned up and replaced right where it was**, usually in well under a second.

### Example
You type quickly in a chat box:

```
um pls fix teh bug in app dot py w/ fastapi thx
```

You select it, press the hotkey, and it becomes:

```
Please fix the bug in app.py with FastAPI, thanks.
```

### Analogy: a personal editor sitting next to you 🧑‍💼
Picture a very fast editor sitting beside your desk:
1. You point at a sentence (select it) and tap their shoulder (hotkey).
2. They photocopy the sentence (copy to clipboard).
3. For simple fixes like typos and "pls → please", they fix it **themselves, instantly, from memory**. That's the **local "fast path"**, with no internet involved.
4. For harder rewrites, they **phone an expert** (a cloud AI model like Llama or Gemini) and read them the sentence.
5. They tape the corrected version over the original (paste).
6. They put your desk back exactly how it was (restore your clipboard).

### The three "modes"
| Mode | Name | What you get | Analogy |
|---|---|---|---|
| 1 | `clean_only` (default) | Same sentence, fixed spelling/grammar/casing | A proofreader |
| 2 | `clean_plus_improved` | Cleaned text **plus** a better "Enhanced Prompt" for AI coding tools | A proofreader + a copywriter |
| 3 | `structured_json` | Your request turned into a structured JSON spec (`goal`, `requirements`, `steps`…) | A project manager filling in a form |

### Design goals (why the code looks the way it does)
- **$0 cost:** it only uses **free tiers** of cloud AI providers. Much of the code exists to *stay within free limits*.
- **Speed:** targets are under 10 ms for local fixes and around 1 s for AI fixes.
- **Lightweight:** under 1% CPU when idle and under 150 MB RAM. No AI model runs on your PC.
- **Privacy:** password managers are excluded, an "offline only" switch exists, and your text isn't logged.
- **Never break your text:** code, file paths and URLs are **protected** so nothing (not even the AI) can damage them.

---

## 2. How the Project Is Organized (Two Folders, One Engine)

```
Affiner/
├── promptcore/          ← The "engine": pure Python text processing + AI calling
│   ├── promptcore/
│   │   ├── masking.py         protect code/paths/URLs
│   │   ├── rules/             local cleaning rules (typos, shorthand, casing…)
│   │   ├── llm/               talking to cloud AI providers
│   │   ├── prompts/           instructions we send to the AI
│   │   ├── prompt_engine.py   the coordinator (public API)
│   │   ├── cache.py, chunking.py, signals.py, vocab.py, secrets.py, config.py
│   ├── scripts/               check_providers.py, run_eval.py
│   └── tests/
└── Text-improvement/    ← The "car body": the Windows desktop app
    ├── textprompt/
    │   ├── main.py            starts everything, the orchestrator
    │   ├── hotkeys.py         listens for Ctrl+Alt+Space etc.
    │   ├── keys.py            simulates key presses (Ctrl+C / Ctrl+V)
    │   ├── text_capture.py    copies your selection, backs up clipboard
    │   ├── injector.py        pastes the result, restores clipboard, undo
    │   ├── typo.py            spell-checker (SymSpell)
    │   ├── overlay.py         little floating "Cleaning…" pill
    │   ├── tray_app.py        system tray icon + menu
    │   ├── config.py, wizard.py, sounds.py
    ├── config.yaml, vocabulary.txt, shorthand.txt
    └── PRD.md, IMPLEMENTATION_PLAN.md, README.md
```

### Analogy: engine vs. car body 🚗
- **`promptcore` is the engine.** It doesn't know about Windows, keyboards, or clipboards. You give it a string and it gives you back a better string.
- **`textprompt` is the car body:** steering wheel (hotkeys), doors (clipboard), dashboard (tray icon, overlay).

**Why separate them?** There's a **sister app, VoicePrompt AI**, which takes *speech* instead of selected text. It can reuse the exact same engine. The engine just gets told `input_type="typed"` or `input_type="transcript"`, which slightly changes its behaviour. For example, shorthand like "pls" is only expanded for typed text, because nobody *says* "pls".

### `uv` workspace
`uv` is a modern, very fast Python package manager (think `pip` + `venv` in one). The **workspace** feature lets `Text-improvement` use the `promptcore` folder **directly as a library** ("editable install"). Change engine code, and the app sees the change immediately without reinstalling. Each folder has a `pyproject.toml`, which is the modern "recipe card" listing a project's name, dependencies and entry points.

---

## 3. The Journey of One Keypress (End-to-End)

```mermaid
sequenceDiagram
    participant U as You
    participant H as Hotkey thread
    participant W as Worker thread
    participant C as Clipboard
    participant E as promptcore engine
    participant AI as Cloud AI provider
    U->>H: press Ctrl+Alt+Space
    H->>E: prewarm connection (background)
    H->>W: put job on queue
    W->>C: back up clipboard
    W->>U: simulate Ctrl+C on your app
    W->>C: wait for new clipboard content, read text
    W->>E: process(text, mode)
    E->>E: mask code/paths, run local rules
    alt simple fix (fast path)
        E-->>W: cleaned text (under 10 ms)
    else needs AI
        E->>AI: send masked text + instructions
        AI-->>E: rewritten text (streamed)
        E->>E: safety checks, unmask
        E-->>W: cleaned text
    end
    W->>C: put result on clipboard
    W->>U: simulate Ctrl+V on your app
    W->>C: 400 ms later restore your old clipboard
```

The rest of this document zooms into each box.

---

## 4. Part A: The Windows App (`Text-improvement/textprompt`)

### 4.1 `main.py`: the orchestra conductor 🎼
**What it does:** It creates every component (hotkeys, tray, overlay, engine, spell-checker), wires them together, and starts them.

**Key ideas inside:**

#### Threads (doing several things at once)
A **thread** is a separate line of work inside one program.
**Analogy:** a restaurant 🍽️. The **waiter** (hotkey thread) takes orders and never cooks. The **chef** (worker thread) cooks one order at a time. Other staff run the tray icon, the overlay pill, and the file watcher. If the waiter also cooked, nobody could take new orders while food was on the stove.

This app's threads:
| Thread | Job |
|---|---|
| `win32-hotkey-loop` | Waits for hotkeys |
| `capture-worker` | Does the copy → process → paste work, one job at a time |
| `pystray-thread` | Runs the tray icon |
| `status-overlay` | Runs the floating "Cleaning…" pill |
| watchdog observer | Watches config files for edits |
| `symspell-loader` | Loads the spell-check dictionary in the background at startup |

#### Queue (`queue.Queue`)
**Analogy:** the ticket rail in a kitchen. The waiter clips an order ticket onto the rail, and the chef takes tickets one by one. Python's `queue.Queue` is **thread-safe**, meaning two threads can use it at the same time without corrupting it.

#### "Busy" behaviour
If you press the hotkey while a job is still running, `busy_behavior: ignore` shows "Busy refining…" and drops the new press. `queue` would line it up instead.

#### Single-instance lock (named mutex)
**Analogy:** a "room occupied" sign on a meeting-room door. When the app starts it asks Windows for a **named mutex** called `Global\TextPromptAI_SingleInstance_Mutex`. If the name already exists, another copy is running, so the new copy prints a message and quits. This stops two apps from fighting over your hotkeys.

#### Logging with key redaction
Logs go to `%APPDATA%\TextPrompt\logs\textprompt.log` (`%APPDATA%` is your per-user app-data folder, usually `C:\Users\<you>\AppData\Roaming`).
- `RotatingFileHandler` caps the file at about 2 MB and keeps 3 old copies, like a notebook that starts a new page instead of growing forever.
- `KeyRedactingFormatter` scans every log line and replaces any API key with `[REDACTED:groq:gsk_...xyz]`, so secrets never land on disk.
- Your selected text is **not logged** unless `debug_log_text: true`.

#### The timing log line
Every run writes a line like:
```
capture=0.030s rules=0.004s llm=0.000s path=fast provider=- paste=0.020s total=0.060s mode=clean_only app=chrome.exe
```
That's the app's **stopwatch**, used to check it meets its speed goals.

---

### 4.2 `hotkeys.py`: hearing your shortcut 👂
**What it does:** It tells Windows: "When the user presses `Ctrl+Alt+Space`, tell me."

#### `RegisterHotKey` and the message loop
Windows programs communicate through **messages**, little notes Windows puts in a program's mailbox ("a key was pressed", "the window moved"…).
- `RegisterHotKey(...)` asks Windows to send a `WM_HOTKEY` note whenever the combo is pressed, **anywhere in the system**. Windows also **swallows** the keypress, so your app (e.g. Chrome) never sees it.
- The **message loop** (`GetMessageW` in a `while` loop) is a person checking the mailbox. `GetMessageW` *sleeps* until mail arrives, which is why idle CPU is about 0%. Polling ("is there mail? is there mail?") would waste CPU.

**Analogy:** a doorbell versus checking the door every second. `RegisterHotKey` installs a doorbell.

#### Modifiers and `MOD_NOREPEAT`
"Modifiers" are Ctrl, Alt, Shift and Win. `MOD_NOREPEAT` means holding the keys down only triggers once, not repeatedly like holding a letter key.

#### `pynput` fallback
If another program already owns a shortcut, `RegisterHotKey` fails. The app then uses `pynput`, a library that **listens to all keystrokes** and spots the combo itself. That's less efficient, but it works. You also get a warning toast.

#### `ctypes`
Many functions here (`RegisterHotKey`, `SendInput`, `GetClipboardSequenceNumber`…) live in Windows' own DLLs (`user32.dll`, `kernel32.dll`). Python's built-in **`ctypes`** module lets Python call C functions in those DLLs directly. **Analogy:** a phone line straight to Windows' internal departments.

#### The AltGr caveat
On many European keyboards, the **AltGr** key secretly *is* `Ctrl+Alt`. So `Ctrl+Alt+Z` might be how a Polish user types `ż`. Registering it would steal that letter. The README tells such users to remap hotkeys.

---

### 4.3 `keys.py`: pressing keys for you 🤖⌨️
**What it does:** It simulates key presses (`Ctrl+C`, `Ctrl+V`) using the Windows function **`SendInput`**.

#### Virtual-Key codes (VK)
Every key has a number: `VK_CONTROL = 0x11`, `VK_MENU = 0x12` (Alt is called "Menu" for historical reasons), letter `C = 0x43`, and so on. (`0x` means hexadecimal, base-16 numbers.)

#### Why "release modifiers" first?
When you press `Ctrl+Alt+Space`, you're **still physically holding Ctrl and Alt** a split-second later. If the app now sends "C", Windows sees **Ctrl+Alt+C**, which is not a copy! So `release_modifiers()`:
1. Checks which modifiers are down using `GetAsyncKeyState`.
2. Sends fake "key up" events for them.
3. Then sends a clean `Ctrl` down → `C` down → `C` up → `Ctrl` up.

**Analogy:** before signing a document for someone, you gently lift their hand off the pen.

#### `ctypes.Structure` (`INPUT`, `KEYBDINPUT`)
`SendInput` expects data in an exact memory layout defined in C. Python classes that inherit from `ctypes.Structure` with a `_fields_` list recreate that layout byte-for-byte. Think of filling in an official form where each box must be exactly the right width.

#### Terminal shortcuts
In terminals, `Ctrl+C` means "stop the running program" (SIGINT), not copy! So `config.yaml` maps terminals (`WindowsTerminal.exe`, `powershell.exe`…) to `Ctrl+Shift+C` / `Ctrl+Shift+V`.

---

### 4.4 `text_capture.py`: grabbing your selection 📋
**What it does:** It gets the selected text out of *any* program.

There's no universal Windows function for "give me the selected text in whatever app is focused". The reliable trick: **press `Ctrl+C` for the user and read the clipboard.** But that would overwrite whatever *you* had copied, so the app first **backs up** the clipboard.

#### Clipboard formats
The clipboard can hold the same content in **several formats at once**: plain text (`CF_UNICODETEXT` = 13), rich text, HTML, images… When you copy from a web page, the browser stores both HTML *and* plain text. `backup_clipboard("all")` loops through every format (`EnumClipboardFormats`) and saves what it can, so even an image you copied earlier comes back afterwards. A few formats (`CF_BITMAP`, `CF_PALETTE`…) are **handles** (pointers to Windows objects) that can't be copied as bytes, so they're skipped.

#### Opening the clipboard with retries
Only one program can have the clipboard open at a time, like a single bathroom key. `_open_clipboard_with_retry` tries up to 10 times, 5 ms apart.

#### `GetClipboardSequenceNumber`: knowing *when* the copy finished
After sending `Ctrl+C`, how long should we wait? A fixed `sleep(0.2)` would be slow *and* sometimes too short.
Windows keeps a **counter** that goes up by 1 every time the clipboard changes. The app:
1. Reads the counter (`seq0`).
2. Sends `Ctrl+C`.
3. Checks the counter **every 5 ms** until it changes (or 300 ms pass).

**Analogy:** instead of waiting a fixed 5 minutes for a kettle, you watch for the light to click off. Copies typically finish in 10–40 ms.

#### HWND and process name
- **HWND** = "handle to a window", Windows' ID number for a window, like a ticket number.
- `GetForegroundWindow()` returns the HWND of the window you're using.
- From the HWND, the app finds the **process name** (e.g. `chrome.exe`) using `psutil`. This is used for:
  - **Privacy:** if the app is in `excluded_apps` (e.g. `KeePassXC.exe`), `local_only=True` and nothing goes to the cloud.
  - **Terminal rules:** pick `Ctrl+Shift+C` instead of `Ctrl+C`.

#### Elevated (administrator) windows and UIPI
Windows has a security rule called **UIPI** (User Interface Privilege Isolation): a normal program **cannot send keystrokes to an "Run as administrator" program**. **Analogy:** a regular employee can't walk into the CEO's office and type on their keyboard. The app checks the target's **token** (`OpenProcessToken`, `GetTokenInformation(TokenElevation)`), and if it's elevated, shows "Run TextPrompt as admin to use in this window" instead of failing silently.

#### `max_chars`
The text is limited to 6,000 characters to keep requests inside free-tier token limits. (See the review file: the current handling of over-long selections has a bug.)

#### CRLF vs LF
Windows ends lines with two characters, `\r\n` (CRLF). Most code uses just `\n` (LF). Text is normalized to `\n` inside the engine and converted back to `\r\n` before pasting.

---

### 4.5 `injector.py`: putting the result back ✍️
**What it does:**
1. Writes the result to the clipboard.
2. **Checks that you're still in the same window** (same HWND). If you switched windows while the AI was thinking, pasting would drop text into the wrong place! In that case it leaves the result on the clipboard and tells you.
3. Sends `Ctrl+V` (or `Ctrl+Shift+V` in terminals).
4. Starts a **`threading.Timer`** that restores your original clipboard **400 ms later**. The delay matters because the target app needs a moment to actually *read* the clipboard during the paste. Restore too early and it would paste your old clipboard!
5. **Unless you copied something new in the meantime:** it compares the clipboard counter again. If it changed, it assumes you copied something on purpose and leaves it alone.

#### Undo (`Ctrl+Alt+Z`)
`UndoManager` remembers the last original text and window. Pressing `Ctrl+Alt+Z` pastes the original back. A `threading.Lock` protects it so two threads can't change it at the same moment. (The review file notes current limitations of this undo approach.)

---

### 4.6 `typo.py`: the spell-checker (SymSpell) 🔤
**What it does:** It fixes typos like `teh → the` and `conection → connection` **locally, in microseconds**.

#### Edit distance
The "distance" between two words is **how many single-letter changes** turn one into the other (insert, delete, replace, swap):
- `teh → the`: 1 (swap)
- `conection → connection`: 1 (insert `n`)

#### The SymSpell trick
A naive spell-checker compares your word against all 82,000 dictionary words, which is slow. **SymSpell** precomputes, for every dictionary word, all versions of it with letters *deleted* (up to 2 deletions). To check a typo, it generates *its* deletions and looks them up in a hash table, which is nearly instant.
**Analogy:** instead of comparing a suspect's face to every photo in the city, you pre-sort photos by distinctive features and only check the matching drawer.

#### Frequency dictionary
`frequency_dictionary_en_82_765.txt` lists words with how common they are. When several corrections are possible (`teh → the/ten/tea`), the most frequent wins. The code also adds:
- **Seed words** (`_SEED_ENGLISH_FREQUENCIES`) such as "endpoint", "authentication" and "provider", so developer terms are known.
- **Vocabulary boost:** every word in `vocabulary.txt` gets a huge count, so `FastAPI` is never "corrected" into something else.

#### Rules for safety
A token is skipped if it is ≤ 2 letters, has inner capitals (`camelCase`), contains digits, or is a placeholder `⟦n⟧`. A suggestion is only accepted if it's close enough (distance 1 for short words, 2 for longer ones).

#### Language guard
If more than 40% of the words are unknown, the text is probably **not English** (e.g. Indonesian). The spell-checker then stops, so it doesn't "fix" `tolong` into `long`, and it sets `non_english=True` so the AI is used instead.

#### Lazy loading and pickle cache
- Building the SymSpell index takes a few seconds, so it happens in a **background thread** at startup ("lazy loading").
- The built index is saved with **`pickle`** (Python's way of freezing an object to a file) as `symspell.pkl`. Next startup just unfreezes it, which is much faster. **Analogy:** meal-prepping on Sunday instead of cooking from scratch every day.

---

### 4.7 `overlay.py`: the floating status pill 💊
**What it does:** It shows a small "Cleaning…" or "Mode 2: Clean + Improved" bubble near your text cursor.

- Built with **tkinter**, Python's built-in GUI toolkit.
- **The tricky part:** it must **never steal focus**. If it did, your selection in the target app would disappear and the paste would go to the pill! So it sets special Windows styles:
  - `WS_EX_NOACTIVATE`: clicking or showing it never makes it the active window.
  - `WS_EX_TRANSPARENT`: mouse clicks pass straight through it.
  - `WS_EX_TOOLWINDOW`: it doesn't appear in the taskbar or Alt+Tab.
  - `WS_EX_TOPMOST`: it stays above other windows.
- `ShowWindow(..., SW_SHOWNOACTIVATE)` shows it *without* activating it.
- **Caret position:** `GetGUIThreadInfo` returns the text cursor's rectangle, so the pill appears right under where you're typing.
- **150 ms delay:** progress pills only appear if work takes longer than 150 ms. Fast-path results finish before the pill would show, so there's no flicker.
- **Thread safety:** tkinter must only be touched from the thread that created it. Other threads put commands into a `queue.Queue`, and the overlay thread checks the queue every 25 ms (`root.after(25, _poll_queue)`). **Analogy:** a mailbox slot in the door. Others drop notes in, and only the person inside acts on them.

### 4.8 `tray_app.py`: the system tray icon 🟢
- Uses **`pystray`** to place an icon next to the clock, and **Pillow** (an image library) to *draw* the icon at runtime: a rounded square with a white "T".
- **Colour = status:** grey idle, amber working, green done, red error, blue outline offline/rules-only.
- **Menu:** switch mode, last provider and latency, today's free quota usage, privacy toggles, add vocabulary word, manage API keys, undo, open/reload config, view log, pause, quit.
- Menu items can be **functions** (e.g. `checked=lambda _: ...`) that are re-evaluated every time the menu opens, so they always show the current state.

### 4.9 `sounds.py`
Short system sounds for mode switches, "done" and errors, so you get feedback without looking.

### 4.10 `wizard.py`: first-run setup and "Start with Windows"
- A tkinter window where you paste free API keys, with "Get Free Key ↗" buttons that open sign-up pages.
- **Start with Windows** writes a value under the Windows **registry** key `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. The registry is Windows' giant settings database, and anything listed under that `Run` key launches when you log in. **Analogy:** putting a note on your morning to-do list.
- (Currently not called from `main.py`; see the review file.)

---

## 5. Part B: The Brain (`promptcore`)

### 5.1 `prompt_engine.py`: the coordinator 🧠
This is the **public front door** of the engine. Apps call one method:

```python
result = engine.process(text, mode="clean_only", local_only=False)
result.output     # the improved text
result.path       # "fast" | "llm" | "fallback" | "cache"
result.provider   # e.g. "groq"
result.timings    # how long each stage took
```

**Its promise:** *it never crashes.* If the internet is down, quotas are used up, or the AI returns garbage, it falls back to the locally cleaned text and adds a small notice. **Analogy:** a restaurant that always serves *something*. If the special can't be made, you still get the house dish.

Flow inside `process()`:
```mermaid
flowchart TD
    A[text in] --> B{In LRU cache?}
    B -- yes --> Z[return cached]
    B -- no --> C[Rule pipeline: mask + local fixes]
    C --> D{Cloud allowed?}
    D -- no --> F[return rules-only result]
    D -- yes --> E{Which mode?}
    E --> M1[Mode 1: fast path or AI clean]
    E --> M2[Mode 2: AI JSON clean + enhanced]
    E --> M3[Mode 3: AI structured JSON]
    M1 --> G[safety guards + unmask]
    M2 --> G
    M3 --> G
    G --> H[store in cache, return]
```

---

### 5.2 `masking.py`: painter's tape for code 🎨
**Problem:** The text often contains things that must **never** change: `app.py`, `C:\Users\Ben\file.py`, `https://...`, `--force`, `getUserById`, or a block of code in backticks. Spell-checkers, casing rules and the AI might "helpfully" change `getUserById` to `get user by id`.

**Solution:** before any processing, each protected thing is **cut out and replaced by a placeholder** like `⟦0⟧`, `⟦1⟧`, … The originals are stored in a list called `spans`. After processing, the placeholders are swapped back (**unmasking**).

```
Input:   fix the bug in app.py using --force
Masked:  fix the bug in ⟦0⟧ using ⟦1⟧          spans = ["app.py", "--force"]
Cleaned: Fix the bug in ⟦0⟧ using ⟦1⟧.
Output:  Fix the bug in app.py using --force.
```

**Analogy:** a painter puts tape over light switches and windows, paints the room, then peels the tape off. Everything under the tape is exactly as before.

**Why the strange `⟦ ⟧` brackets?** They're rare Unicode characters that basically never appear in real text, so they can't be confused with your content.

#### Detectors run in priority order (12 regexes)
1. Fenced code blocks (```` ``` … ``` ````)
2. Inline `` `code` ``
3. URLs
4. Emails
5. Windows paths (`C:\…`)
6. Unix/relative paths (`src/main.py`)
7. Filenames with known extensions (`config.yaml`)
8. CLI flags (`--force`, `-rf`)
9. Versions and hex (`v1.2.3`, `0xFF`)
10. `@mentions`, `#tags`
11. Function calls (`get_user()`)
12. Identifiers: `snake_case`, `camelCase`, `PascalCase`, `SCREAMING_CASE`

**Order matters:** a URL could *contain* something that looks like a path. By catching URLs first, the whole URL becomes one placeholder.

**Exceptions:** `SLASH_EXCLUSIONS` stops everyday slash words (`w/o`, `and/or`, `yes/no`) from being treated as file paths. `skip_identifiers` stops vocabulary words like `nextjs` from being hidden, so they can still be re-cased to `Next.js`.

#### `verify()`
After the AI responds, `verify` checks that **every placeholder survived exactly once**, with none missing, duplicated or invented. If not, the AI's answer is rejected. That's the "count the tape pieces before peeling" step.

#### Regular expressions (regex): a 30-second primer
A regex is a **pattern language for text**. Examples:
- `\d+` = one or more digits
- `[A-Za-z]` = any letter
- `\b` = a word boundary
- `(?<=\s)` = "preceded by a space" (a *lookbehind*, which checks without consuming)

Regex is used *everywhere* in this project's rules.

---

### 5.3 The rule pipeline (`rules/pipeline.py`): the assembly line 🏭
The rules run in a fixed order, like stations on a factory line:

| # | Station | Example |
|---|---|---|
| 1 | **Mask** protected spans | `app.py` → `⟦0⟧` |
| 2 | **Fillers** (`fillers.py`) | "um", "uh" removed; "like" only removed when it's filler ("looks like a bug" is kept); repeated words collapsed ("the the") |
| 3 | **Spoken syntax** (`spoken_syntax.py`) | "app dot py" → `app.py`, "dash b" → `-b`, "snake case user id" → `user_id` |
| 3b | **Mask again** | newly created `app.py` gets protected |
| 4 | **Typo hook** (SymSpell from `typo.py`) | `teh` → `the` |
| 5 | **Shorthand** (`shorthand.py`, typed only) | `pls` → `please`, `w/` → `with` |
| 6 | **Corrections** (`corrections.py`) | "use sqlite wait actually postgres" → "use postgres" |
| 7 | **Capitalization** (`capitalization.py`) | `fastapi` → `FastAPI`, sentence starts capitalized, `i` → `I`, final period |
| 8 | **Unmask** and compute **signals** | |

#### Dependency injection: the "typo hook"
`promptcore` must work without Windows-only parts, so it doesn't import the spell-checker directly. Instead, the app **passes in a function** (`typo_hook=typo_engine.process_masked_text`) that the pipeline calls at step 4. **Analogy:** a food processor with a socket where you can plug in any blade you like. That's **dependency injection**: giving a component its helpers from outside instead of having it build them itself.

#### Vocabulary (`vocab.py`, `vocabulary.txt`)
- `postgres => PostgreSQL` means "when you see `postgres`, write `PostgreSQL`".
- A line with just `FastAPI` means "always write it exactly like this".
- `vocab.hints(text)` finds vocabulary terms in your text, including **fuzzy matches** using **RapidFuzz** (string-similarity scores), so `postgress` still suggests `PostgreSQL`. These hints are sent to the AI so it spells them correctly.

---

### 5.4 `signals.py`: should we even call the AI? 🚦
After the rules run, `FastPathSignals` summarizes how messy the text still is:
- `word_count`
- `has_correction_cue`: words like "wait", "actually" that the rules couldn't resolve
- `has_grammar_risk`: patterns like "he don't" or "they was"
- `non_english`
- `unresolved_typos`: unknown words with no confident fix

`can_take_fast_path()` decides. If everything is clean (or the text is 3 words or fewer and clean), **skip the AI** and return the local result in under 10 ms.
**Analogy:** a triage nurse. Minor scrapes get a plaster at the front desk, and only complicated cases go to the doctor (cloud AI).

`fast_path_strictness`:
- `balanced`: any risk flag means "go to the AI".
- `aggressive`: ignores grammar risk, so more is handled locally.
- `off`: always ask the AI.

---

### 5.5 The three modes in detail

#### Mode 1: Clean Only
1. Try the fast path.
2. Otherwise send the **masked** text to the AI with **streaming** turned on (Section 6).
3. Run **safety guards** (`check_clean_guard`):
   - every placeholder survived (`verify`)
   - doesn't start with "Sure," / "Here is" / "Certainly" (the AI *answering* instead of *rewriting*)
   - not much longer than the input (about 1.45× + 25 characters)
   - at least 50% of the content words overlap with the input (the AI didn't invent a new text)
   - same number of lines and list bullets
4. If the guards fail, try the next provider. If everything fails, use the rules output.

**Why the "answering" guard?** If you select "write a function that sorts a list" and press clean, a chatty AI might *write the function*! The app only wants the *sentence* cleaned. The system prompt says "you are a text-rewriting function, NOT an assistant", and the guard double-checks.

**Long text: chunking (`chunking.py`).** Over 150 words, the text is split into pieces of up to about 130 words, at paragraph breaks first and then sentence ends, never inside a placeholder. Up to 3 pieces are sent **in parallel** (`ThreadPoolExecutor`) and glued back in order. **Analogy:** three cooks each chopping part of the vegetables, then combining them in one pot.

#### Mode 2: Clean + Improved
The AI must answer in **JSON**: `{"clean": "...", "enhanced": "..."}`. The app validates it: the enhanced part must be 1–150 words, must not start with an answering phrase, and must not contain made-up placeholders. Then it renders:
```
<clean text>

---
**Enhanced Prompt:**
<enhanced text>
```
If the fast path already cleaned the text, the AI is told it may leave `clean` empty, which saves tokens.

#### Mode 3: Structured JSON
The AI fills a form defined by the `StructuredPrompt` **Pydantic model**: `goal`, `context`, `requirements`, `constraints`, `steps`, `expected_output`. If validation fails, the app retries once with the error message attached. Otherwise it falls back to `{"goal": "<cleaned text>"}`.

---

### 5.6 `prompts/`: what we actually say to the AI 💬
An AI chat request has two important parts:
- **System prompt:** the permanent job description ("You are a deterministic text-rewriting function…"). It's built from `system_base.md` + the mode's `.md` file + **8 few-shot examples**.
- **User message:** the actual text for this run, wrapped in tags:
  ```
  <input_text>pls fix ⟦0⟧ in teh api</input_text>
  <vocabulary>FastAPI, PostgreSQL</vocabulary>
  ```

#### Few-shot examples
Instead of only *describing* the task, you *show* examples ("Example 1 User: … Example 1 Assistant: …"). AI models copy patterns very well. **Analogy:** showing a new employee three finished reports instead of just a written policy. The examples cover tricky cases: a question that must stay a question, a command that must not be executed, already-clean text, non-English text, lists.

#### Prompt caching
Providers can **cache** a system prompt they've seen before, which makes the next request faster and cheaper. That only works if the system prompt is **byte-for-byte identical** every time. So:
- The system prompt is static and built once (`@lru_cache`).
- Anything that changes per request (vocabulary hints, repair errors) goes in the **user message** instead.

#### `<output>` tags and stop sequences
Mode 1 asks the AI to wrap its answer in `<output>…</output>`. The request includes `stop=["</output>"]`, which tells the provider to **stop generating as soon as it writes `</output>`**. That saves time and stops the AI from adding chatter afterwards.

---

### 5.7 `cache.py`: remembering recent answers 🗃️
**LRU cache** = "Least Recently Used". It stores up to 256 recent `(mode, text) → result` pairs. When it's full, it throws away the one you haven't used for the longest time.
**Analogy:** a small desk drawer. You keep the papers you used recently and file away (discard) the oldest ones when it overflows.

- The key uses a **SHA-1 hash** of the text, a fixed-length "fingerprint" of the text. Comparing short fingerprints is faster than comparing long texts, and the cache doesn't hold your text as a key.
- It's built with `OrderedDict`, which remembers order. `move_to_end` marks an item as "just used", and `popitem(last=False)` drops the oldest.
- Re-running the same text costs **zero quota** and returns in under 1 ms.

---

## 6. Part C: Talking to AI Over the Internet

### 6.1 What's an LLM API call?
An **LLM** (Large Language Model, e.g. Llama 3, Gemini) runs on the provider's servers. You send an **HTTP request** (like a browser loading a page, but with JSON data), and it replies with text.

Key request settings used here:
| Setting | Meaning | Value used |
|---|---|---|
| `model` | Which AI | e.g. `llama-3.1-8b-instant` ("fast") or `llama-3.3-70b-versatile` ("quality") |
| `messages` | System + user messages | see 5.6 |
| `temperature` | Randomness (0 = always the same answer) | `0.0`, for predictable edits |
| `max_tokens` | Maximum length of the reply | about 1.3 × input + 32 (Mode 1), 320 (Mode 2), 384 (Mode 3) |
| `stream` | Send the reply piece by piece | `true` for Mode 1 |
| `stop` | Strings that end generation | `</output>` |
| `response_format` | Force JSON / a JSON schema | Modes 2 & 3 |

#### Tokens
AIs read and write **tokens**, chunks of about 4 characters ("hello world" ≈ 2–3 tokens). Free tiers limit tokens per minute and per day, so the code estimates tokens with `len(text) // 4`.

#### "OpenAI-compatible"
OpenAI's request format became a de-facto standard. Groq, Cerebras, Gemini, OpenRouter, GitHub Models and Mistral all accept the **same JSON shape** at `/chat/completions`. So **one backend class** (`openai_compat.py`) talks to all six. Only the base URL and some flags differ (`providers.py` holds these as **presets**). **Analogy:** six phone companies that all use the same type of plug.

### 6.2 Streaming and TTFT ⏱️
- Without streaming, you wait for the **whole** answer.
- With streaming, the server sends the answer **as it's generated**, using **SSE** (Server-Sent Events): lines like `data: {"choices":[{"delta":{"content":"Fix"}}]}` ending with `data: [DONE]`.
- **TTFT** = Time To First Token: how fast the first piece arrives. It's the best early signal of whether a provider is fast or stuck.

Streaming enables two tricks:
1. **Early abort:** after about 20 characters, check whether the text starts with "Sure," or "Here is". If so, **hang up immediately** (`LLMGuardAbortedError`) and try another provider without waiting for the rest.
2. **Hedging** on TTFT (6.4).

### 6.3 `net.py`: keeping the line open (HTTP/2, pooling, warm-up) 📞
Opening a new secure connection (DNS + TCP + **TLS** handshake) takes 100–300 ms. TLS is the encryption behind `https://`, and its handshake is like two parties exchanging and checking ID cards before talking.

- **Connection pooling:** keep one **persistent `httpx.Client`** per provider and reuse it. **Analogy:** keeping a phone call on hold instead of redialing every time.
- **HTTP/2:** a newer protocol that can carry multiple requests over one connection at once ("multiplexing").
- **Warm-up:** at startup, and when you press the hotkey after more than 4 minutes idle, the app sends a free `GET /models` request in the background to open and refresh the connection *before* the real request. **Analogy:** starting the car engine while you're still putting your coat on.

### 6.4 `router.py`: choosing which AI to call 🗺️
Each mode has a **chain**, an ordered list of providers to try:
```yaml
clean_only:          [groq.fast, cerebras.fast, gemini.fast, openrouter.fast]
clean_plus_improved: [groq.quality, gemini.quality, cerebras.quality, openrouter.quality]
structured_json:     [gemini.quality, groq.quality, cerebras.quality, openrouter.quality]
```

#### Step 1: filter out unusable candidates
A provider is skipped if it's disabled, has no API key, failed authentication (401/403), its model doesn't exist (404), it's cooling down after errors, it's out of quota, or privacy settings exclude it (`exclude_training_providers`).

#### Step 2: rank by measured speed (EMA)
The router tracks each provider's latency using an **Exponential Moving Average**:
```
new_average = 0.3 × latest_measurement + 0.7 × old_average
```
Recent measurements matter more, but one slow request doesn't destroy the average. **Analogy:** a running "form" score for a football player that weighs recent games more. Ranking only kicks in after 5 samples; until then the config order is used.

#### Step 3: try, and fail over on errors
HTTP **status codes** are a server's short reply codes:
| Code | Meaning | Router reaction |
|---|---|---|
| 200 | OK | 🎉 |
| 401/403 | Bad/forbidden API key | Disable provider; notice "Check API key" |
| 404 | Model not found | Mark that model unavailable |
| 429 | Too many requests (rate limit) | **Cooldown** for `retry-after` seconds (default 60 s), try next |
| 5xx / timeout | Server problem | 30 s cooldown, try next |

**Cooldown analogy:** a shop that says "come back in 60 seconds". You go to the next shop instead of knocking repeatedly.

All of this happens within a **time budget** (Mode 1: 1.5 s, Mode 2: 5 s, Mode 3: 4 s). When time runs out, the engine uses the local fallback.

#### Step 4: hedging (racing two providers) 🏇
For Mode 1: if the first provider hasn't sent its **first token within 600 ms**, the router **also** asks the second provider. Whichever finishes first wins, and the loser is cancelled.
**Analogy:** you call a taxi company. If no car shows up within a few minutes, you also order an Uber and take whichever arrives first.
- This fixes "slow tails", the occasional very slow request.
- It costs extra quota, so it's only on by default for Mode 1. There's also no hedge if the backup provider is close to its limits.
- It uses `ThreadPoolExecutor`, `Future` objects (a "claim ticket" for a result that isn't ready yet), and `threading.Event` (a flag one thread raises and another waits on).

#### Post-guard
`route()` accepts a `post_guard` function. After a response arrives, the guard checks it, and if it fails (e.g. a placeholder is missing), the router tries the next provider while time remains.

### 6.5 `rate_limiter.py`: staying inside free limits 🧮
Free tiers have four limits per provider:
- **RPM** (requests per minute), **RPD** (requests per day)
- **TPM** (tokens per minute), **TPD** (tokens per day)

How they're tracked:
- **Minute limits:** a **sliding window**, a list of `(timestamp, tokens)` for the last 60 seconds. Old entries are dropped. **Analogy:** a bouncer counting how many people entered in the *last* 60 minutes, not since the top of the hour.
- **Daily limits:** stored in `%APPDATA%\PromptCore\usage.json` and reset when the **UTC** date changes. This file is **shared with VoicePrompt**, so both apps draw from the same "free allowance wallet".
- **Safety margin (10%):** stop at 90% of a limit, keeping a buffer.
- **Live headers:** providers often send headers like `x-ratelimit-remaining-tokens`. The limiter trusts these fresh numbers for 45 seconds.

#### FileLock and atomic writes
Two programs (TextPrompt + VoicePrompt) might update `usage.json` at the same moment and corrupt it.
- **`FileLock`**: a `.lock` file acts like a "bathroom occupied" sign, so only one process edits at a time.
- **Atomic write:** write to `usage.json.tmp` first, then **rename** it over the real file. A rename is all-or-nothing, so you never get a half-written file even if the PC crashes mid-write.

### 6.6 Errors as classes (`llm/base.py`)
Errors are Python exception classes in a family tree: `LLMError` is the parent, and `LLMRateLimitError`, `LLMAuthError`, `LLMTimeoutError`, `LLMServerError`, `LLMModelNotFoundError` and `LLMGuardAbortedError` are children. Code can catch a specific child (`except LLMRateLimitError`) or all of them (`except LLMError`). **Analogy:** "vehicle" vs. "car/truck/bike". You can write a rule for one type or for all vehicles.

`LLMBackend` is a **Protocol/interface**, a description of which methods a backend must have (`generate`, `warmup`, `healthy`). Tests can plug in a fake backend that returns canned answers, and the engine can't tell the difference.

---

## 7. Part D: Configuration, Secrets & Privacy

### 7.1 `config.yaml` + Pydantic ⚙️
- **YAML** is a human-friendly settings format (indentation instead of braces, `#` comments).
- **Pydantic** turns that YAML into **typed Python objects** and **validates** them. If you write `copy_timeout_ms: 5`, Pydantic rejects it because the minimum is 50 (`Field(ge=50)`). `Literal["all", "text_only"]` only allows those exact strings.
- If the config is invalid, the app **falls back to defaults** and shows "Config error; using defaults" instead of crashing.
- **Layering:** built-in defaults ← `providers.yaml` (from `check_providers.py`) ← your `config.yaml`. Later layers win. `deep_merge` merges nested dictionaries key by key.
- `AppSettings` **inherits** from `CoreSettings`, so the app's settings = the engine's settings + app-only sections (hotkeys, capture, paste, typo, ui).

### 7.2 Hot reload with `watchdog` 🔄
`watchdog` gets notified by the OS when a file changes. Edit `vocabulary.txt`, save, and within a moment the app reloads it, with no restart. A **debounce** of 250 ms ignores the burst of duplicate "modified" events editors often fire on one save. **Analogy:** a doorbell that ignores rapid repeated presses.

### 7.3 API keys: Windows Credential Manager (`secrets.py`) 🔐
Keys are **never** stored in `config.yaml` (which you might accidentally share or commit to Git). They go into the **Windows Credential Manager**, the OS's encrypted password vault, via the `keyring` library, under the service name `PromptCore` (shared with VoicePrompt).
Lookup order: keyring first, then environment variables like `GROQ_API_KEY`.
**Analogy:** keeping house keys in a safe instead of under the doormat.

### 7.4 Privacy controls 🛡️
| Control | Effect |
|---|---|
| Fast path | Many edits never leave your PC |
| `excluded_apps` | In password managers, everything is local |
| `allow_cloud_text: false` | The whole app becomes offline (rules only) |
| `exclude_training_providers` | Skip free tiers that may train on your data (each preset has a `trains_on_free_data` flag) |
| `debug_log_text: false` | Your text is never written to logs |
| Masking | Even when the cloud is used, code/paths/URLs are replaced by `⟦n⟧` before sending |

---

## 8. Part E: Tools, Tests & Packaging

### 8.1 Tests (`pytest`)
**Unit tests** are small programs that check your code automatically: "given this input, I expect this output". Run them all and you know nothing broke.
- `test_masking.py`: round-trips (mask → unmask gives back the exact original).
- `test_rules.py`: dozens of input → expected-output examples for the rule pipeline.
- `test_router.py`: uses **`respx`** to **mock** HTTP. It fakes provider responses (429s, timeouts, 401s…) without touching the internet. **Analogy:** a flight simulator, where pilots practise engine failures without crashing a real plane.
- `test_capture_inject.py`, `test_typo.py`, `test_latency.py`, `test_hardening_privacy.py`.

### 8.2 Evaluation (`scripts/run_eval.py`)
Tests check exact rules. The **eval** measures *quality* on 155 cases (50 hand-written + 105 synthetic typo cases) against KPIs. It **caches every AI response** to `recorded_responses/` so re-running the eval doesn't burn free quota.

### 8.3 `check_providers.py`
Checks each API key, benchmarks real latency from *your* internet connection (TTFT, p50/p95), and writes `providers.yaml` and `benchmark_results.md`.
- **p50 / p95:** percentiles. p50 = the median (half of requests were faster). p95 = 95% were faster than this, a measure of the "bad days".

### 8.4 PyInstaller (`textprompt.spec`) 📦
**PyInstaller** bundles Python, your code, libraries and data files into a folder with `TextPromptAI.exe`, so users don't need Python installed. "One-folder" mode puts the support files in `_internal/`. `console=False` means no black terminal window appears. `hiddenimports` lists modules PyInstaller can't detect automatically.

### 8.5 Setup scripts (`setup.ps1`, `build.ps1`, `vendor.ps1`)
PowerShell scripts: install `uv`, sync dependencies, download the spell-check dictionary, run the key wizard, build the exe.

---

## 9. Python Concepts Used Throughout

| Concept | Where | Plain explanation |
|---|---|---|
| `from __future__ import annotations` | every file | Type hints are stored as text and not evaluated at runtime. Faster, and allows forward references. |
| Type hints (`str \| None`, `list[str]`) | everywhere | Labels saying what type a variable should be. They help editors and tools catch mistakes. |
| `@dataclass` | `ProcessResult`, `FastPathSignals`, `UndoRecord` | Auto-generates `__init__`, `__repr__`, etc. for "data holder" classes. |
| `Final`, `Literal` | constants, modes | `Final` = "don't reassign this". `Literal["a","b"]` = only these exact values. |
| `@lru_cache` | `build_system_prompt` | Remembers a function's results for the same arguments. |
| `@classmethod` | `RulePipeline.from_paths`, `Vocabulary.from_file` | An alternative constructor ("build me one from these files"). |
| `@property` | `HotkeyManager.paused` | A method you read like an attribute. |
| `lambda` | tray menu, callbacks | A tiny unnamed function: `lambda x: x + 1`. |
| Callbacks | `on_notice`, `on_trigger`, `on_reload` | Passing a function so someone else can call it later ("call me when done"). |
| `nonlocal` | overlay, chunking | Lets an inner function modify a variable from the enclosing function. |
| `threading.Lock` | cache, router, undo | Only one thread may run the protected block at a time (a bathroom key). |
| `threading.Event` | hedging, typo ready | A flag: one thread `.set()`s it, others `.wait()` for it. |
| `threading.Timer` | clipboard restore, tray flash | Run a function once after a delay, on another thread. |
| `ThreadPoolExecutor` / `Future` | hedging, chunking | A pool of worker threads, where `Future` is a claim ticket for a result. |
| Context managers (`with`) | file locks, clipboard, streams | Guarantees cleanup (unlock, close) even if an error happens. |
| `try/except/finally` | everywhere | Handle errors gracefully, with `finally` always running. |
| `OrderedDict` | cache | A dict that remembers insertion order and can move items to the end. |
| `pathlib.Path` | file handling | Object-oriented file paths (`folder / "file.txt"`). |
| `hashlib.sha1` | cache | Creates a fingerprint of text. |
| `pickle` | SymSpell cache | Save/load Python objects to files. |
| `re` (regex) | rules, masking | Pattern matching on text. |

---

## 10. Glossary

| Term | Meaning |
|---|---|
| **API** | A way for programs to talk to each other, here over the internet. |
| **API key** | A secret password that identifies you to a provider. |
| **Atomic write** | Write to a temp file, then rename, so the file is never half-written. |
| **Cache** | Stored answers so repeated work is skipped. |
| **Caret** | The blinking text cursor. |
| **Chain** | Ordered list of providers to try for a mode. |
| **Clipboard** | Windows' shared copy/paste storage. |
| **Cooldown** | A temporary "don't use this provider" period after errors. |
| **`ctypes`** | Python module for calling C functions in Windows DLLs. |
| **Deterministic** | Same input always gives the same output (the rules, unlike AI). |
| **DLL** | A Windows library file containing functions (`user32.dll`). |
| **EMA** | Exponential Moving Average, a running average favouring recent values. |
| **Fallback** | Plan B when Plan A fails (e.g. rules output when AI is unavailable). |
| **Fast path** | Skip the AI and use the local rules result. |
| **Few-shot** | Teaching an AI by including examples in the prompt. |
| **Free tier** | No-cost usage level of a paid service, with limits. |
| **Guard** | A safety check on AI output. |
| **Hedging** | Racing a second provider if the first is slow. |
| **Hot reload** | Applying config changes without restarting. |
| **HTTP / HTTP/2** | The web's request/response protocol, and its faster newer version. |
| **HWND** | Windows' ID number for a window. |
| **JSON** | Text format for structured data: `{"key": "value"}`. |
| **JSON Schema** | A description of what valid JSON must look like. |
| **Keyring** | The OS's secure password storage. |
| **Latency** | Delay, i.e. how long something takes. |
| **LLM** | Large Language Model, an AI that reads/writes text. |
| **LRU** | Least Recently Used, an eviction rule for caches. |
| **Masking** | Replacing protected text with `⟦n⟧` placeholders. |
| **Message loop** | A loop that waits for and handles Windows messages. |
| **Mock** | A fake stand-in used in tests. |
| **Mutex** | A lock. A *named* mutex works across programs. |
| **p50 / p95** | Median and 95th-percentile timing. |
| **Pickle** | Python object serialization to files. |
| **Placeholder** | A token like `⟦0⟧` standing in for protected text. |
| **Process** | A running program (e.g. `chrome.exe`). |
| **Provider** | A company serving AI models (Groq, Cerebras, Gemini…). |
| **Pydantic** | A library for validated, typed data models. |
| **Queue** | A thread-safe waiting line for jobs. |
| **Rate limit** | A maximum number of requests/tokens allowed per time window. |
| **Regex** | A pattern language for matching text. |
| **Registry** | Windows' central settings database. |
| **RPM / RPD / TPM / TPD** | Requests/Tokens Per Minute/Day. |
| **SendInput** | Windows function that simulates keyboard/mouse input. |
| **SSE** | Server-Sent Events, a streaming text format over HTTP. |
| **Stop sequence** | A string that ends AI generation. |
| **Streaming** | Receiving the answer piece by piece. |
| **SymSpell** | A very fast spell-checking algorithm. |
| **System prompt** | The AI's permanent instructions for a conversation. |
| **Temperature** | AI randomness setting (0 = predictable). |
| **Thread** | A parallel line of work inside a program. |
| **Thread-safe** | Safe to use from multiple threads at once. |
| **TLS** | The encryption behind `https://`. |
| **Token** | About 4 characters of text, the unit AIs count and bill by. |
| **TTFT** | Time To First Token. |
| **UIPI** | Windows rule blocking normal apps from controlling admin apps. |
| **Unmask** | Putting the original text back in place of placeholders. |
| **`uv`** | A fast Python package/environment manager. |
| **Validation** | Checking data matches the expected shape/rules. |
| **VK code** | Virtual-Key code, Windows' number for a keyboard key. |
| **Watchdog** | A library that notices file changes. |
| **YAML** | Human-friendly config file format. |

---

### Where to go next
- Want to see this in code? Start with [`prompt_engine.py`](promptcore/promptcore/prompt_engine.py) (`process()`), then [`pipeline.py`](promptcore/promptcore/rules/pipeline.py), then [`router.py`](promptcore/promptcore/llm/router.py).
- For the app side, read [`main.py`](Text-improvement/textprompt/main.py) → [`text_capture.py`](Text-improvement/textprompt/text_capture.py) → [`injector.py`](Text-improvement/textprompt/injector.py).
- For known bugs and weak spots, see [`ANALYSIS_REPORT_REVIEW.md`](ANALYSIS_REPORT_REVIEW.md).
