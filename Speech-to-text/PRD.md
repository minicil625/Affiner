# Product Requirements Document (PRD)

## Project: VoicePrompt AI (Accurate Free Speech-to-Text & Prompt Engine)
**Document Version:** 1.1.0  
**Status:** In Progress / Updated for Cloud Tier  
**Author:** Pair Programming Session  
**Target Platform:** Windows (Cross-platform extensible)

---

## 1. Executive Summary & Objective

Spoken input is natural, fast, and effortless compared to typing. However, raw speech is plagued by filler words (*"um"*, *"like"*), self-corrections (*"do X, wait no, do Y"*), phonetic syntax ambiguities (*"dot py"*, *"kebab case"*), and rambling thoughts. 

**VoicePrompt AI** is a lightweight, system-wide desktop companion tool that captures voice through a global hotkey, transcribes and refines the audio using high-speed cloud APIs (e.g., Groq / Gemini Flash-Lite / OpenAI Whisper API free or low-cost tiers), structures the text according to user-selected output modes, and auto-pastes the result directly into whatever application is currently focused (Gemini Web, Antigravity IDE, Claude Code terminal, ChatGPT, Slack, etc.).

> **Architecture Tier Note (Cloud Tier)**:  
> The core pipeline operates via cloud-hosted AI APIs to maximize speed, accuracy, and minimize local resource footprint (no local GPU/heavy model requirements). Audio and text data are transmitted externally to cloud provider endpoints for transcription and prompt refinement.

---

## 2. Core User Flow

```mermaid
flowchart TD
    A["User presses Global Hotkey (Hold or Toggle)"] --> B["Audio Recording starts (Mic Input)"]
    B --> C["User releases Hotkey / stops speaking"]
    C --> D["Audio transmitted to Cloud STT API (e.g. Groq Whisper / Deepgram / OpenAI)"]
    D --> E["Raw Transcript Received"]
    E --> F{"Active Output Mode"}
    F -->|Mode 1: Clean| G["Cloud LLM: Removes fillers, resolves self-corrections, fixes tech syntax"]
    F -->|Mode 2: Clean + Improved| H["Cloud LLM: Produces cleaned text + enhanced, context-rich prompt"]
    F -->|Mode 3: Structured JSON| I["Cloud LLM: Structures intent into JSON schema (goal, context, requirements, constraints, expected_output)"]
    G --> J["Copy to System Clipboard & Simulate Ctrl+V into Active Window"]
    H --> J
    I --> J
```

---

## 3. The 3 Output Modes

The tool supports three distinct processing modes, selectable via a quick hotkey modifier, system tray menu, or lightweight overlay:

### Mode 1: Clean (`clean_only`)
* **Purpose**: Direct transcription cleanup for standard typing, dictation, emails, code comments, or quick instructions.
* **Transformations**:
  - Strip filler words (*"um"*, *"uh"*, *"you know"*, *"like"*).
  - Resolve self-corrections and false starts (*"create a table with sqlite, wait actually postgres"* $\to$ *"create a table with PostgreSQL"*).
  - Convert spoken coding syntax to literal formatting (*"app dot py"* $\to$ `app.py`, *"camel case user id"* $\to$ `userId`, *"git checkout dash b"* $\to$ `git checkout -b`).
  - Correct technical terminology capitalization (`fastapi` $\to$ `FastAPI`, `pydantic` $\to$ `Pydantic`).

### Mode 2: Clean + Improved (`clean_plus_improved`)
* **Purpose**: Designed for creative writing, prompting reasoning models, or generating fleshed-out task prompts without having to dictate every detail manually.
* **Transformations**:
  - Performs all Mode 1 cleaning first.
  - Generates an enhanced version of the prompt that adds necessary clarity, context requirements, expected tone, and edge-case reminders.
* **Output Format**:
  ```markdown
  Review `app.py` and implement error handling for the SQLite database connection.

  ---
  **Enhanced Prompt:**
  Please review `app.py` and add resilient error handling around the SQLite database connection. Specifically:
  - Handle `sqlite3.OperationalError` and connection timeout scenarios.
  - Implement automatic retry with exponential backoff if the database is locked.
  - Ensure all database cursors and connections are safely closed in a `finally` block or context manager.
  ```

### Mode 3: Structured JSON Prompt (`structured_json`)
* **Purpose**: Optimized for LLMs, agentic workflows, and function-calling/orchestrators (Gemini, Claude, Antigravity). LLMs excel at following structured JSON schemas with lower ambiguity and precise constraint adherence.
* **JSON Metadata Schema**:
  ```json
  {
    "task_type": "coding | debugging | refactoring | writing | question | analysis",
    "goal": "Clear, single-sentence statement of what needs to be achieved",
    "context": {
      "target_files": ["app.py"],
      "technologies": ["Python", "SQLite"]
    },
    "requirements": [
      "Handle connection timeouts and operational errors",
      "Ensure proper connection cleanup"
    ],
    "constraints": {
      "technical": ["Do not modify existing database schemas"],
      "style_rules": ["Idiomatic code, use context managers and type hints"]
    },
    "expected_output": {
      "format": "code_diff | full_script | explanation | markdown_doc",
      "deliverables": ["Updated app.py with robust error handling"]
    }
  }
  ```

---

## 4. System Architecture & Components

```mermaid
graph LR
    subgraph Client Desktop (Windows)
        HK["Global Hotkey Hook\n(keyboard / pynput)"]
        REC["Audio Recorder\n(sounddevice / wave)"]
        PASTE["Auto-Paste Engine\n(pyperclip + SendInput)"]
        TRAY["System Tray / Mode Indicator\n(pystray)"]
    end

    subgraph External Cloud Services
        STT["Cloud STT API\n(Groq Whisper / OpenAI / Deepgram)"]
        LLM["Cloud LLM Engine\n(Gemini Flash-Lite / Groq Llama 3 / OpenAI)"]
    end

    HK --> REC
    REC -->|Audio payload over HTTPS| STT
    STT -->|Raw transcript| LLM
    TRAY -.->|Select Mode| LLM
    LLM -->|Clean / Improved / JSON result| PASTE
```

### Detailed Component Specifications

1. **Audio Capture Module (`audio_recorder.py`)**:
   - Records 16kHz mono audio from the default system microphone into memory/temporary buffer.
   - Supports Push-to-Talk (press & hold key to record, release to stop) and Push-to-Toggle (tap to start, tap to finish).
   - In-memory encoding (WAV/FLAC) ready for immediate HTTP upload.

2. **Cloud Transcription Engine (`stt_engine.py`)**:
   - **Backend**: Cloud STT API (e.g., **Groq Whisper API** for ultra-fast, near-zero cost transcription; or Gemini Audio / OpenAI Whisper API).
   - **Characteristics**: Sub-second cloud transcription, zero local GPU/RAM requirement.

3. **Cloud Prompt Refinement Engine (`prompt_engine.py`)**:
   - Manages prompt transformation strategies (`clean_only`, `clean_plus_improved`, `structured_json`).
   - Powered by ultra-fast cloud LLMs (e.g., **Gemini Flash-Lite** or **Groq Llama 3.3/3.1 8B/70B**).
   - Enforces structured JSON output via strict JSON mode / system instructions.

4. **Integration & Clipboard Module (`injector.py`)**:
   - Stores the generated text in the Windows clipboard.
   - Emulates keypress `Ctrl + V` to insert text directly into the active cursor position.

5. **Desktop Tray & Controls (`tray_app.py`)**:
   - Minimal background system tray icon.
   - Mode switcher (hotkey toggles or tray selection for Mode 1, Mode 2, Mode 3).
   - Audio/visual cues (optional notification or chime on record start/finish).

---

## 5. Non-Functional Requirements

- **Latency**:
  - Cloud STT (e.g., Groq Whisper): ~200ms – 500ms for short audio.
  - Cloud LLM Refinement (Flash-Lite / Groq): ~200ms – 400ms.
  - End-to-end latency from key release to paste: **~0.8s – 1.5s** (consistently faster than local CPU inference).
- **Data Privacy & Network**:
  - **Cloud-Centric Architecture**: Audio recordings and transcriptions are transmitted over secure HTTPS to external cloud APIs for processing.
  - Requires an active internet connection and relevant API keys (e.g. Groq, Google Gemini, OpenAI).
- **System Footprint**:
  - Very lightweight on the host machine (< 60MB RAM footprint), no PyTorch or heavy model downloads required locally.

---

## 6. Implementation Milestones

- **Phase 1 (Core Cloud Pipeline Proof of Concept)**:
  - Audio capture from mic into memory.
  - Cloud STT API integration (transcribe audio to text).
  - Mode 1 / 2 / 3 prompt refinement via Cloud LLM API.
  - Auto-paste into active Windows cursor.
- **Phase 2 (Prompt Engine & JSON Optimization)**:
  - Fine-tune system prompts for Mode 1 (clean), Mode 2 (improved), and Mode 3 (structured JSON metadata schema).
  - Add hotkeys for fast mode switching (`Ctrl+Alt+1`, `Ctrl+Alt+2`, `Ctrl+Alt+3`).
- **Phase 3 (Desktop UX & Packaging)**:
  - System tray icon with mode indicators.
  - Configuration file (`config.yaml` or `.env`) for API keys and hotkey customization.
