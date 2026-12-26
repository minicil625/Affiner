# Affiner Launch Video (v5)

Programmatic 1080×1920 (9:16) 60fps launch film rendered deterministically from HTML/CSS/SVG + procedural 48 kHz Web Audio synthesis.

## Files
- [`scene_v5.html`](scene_v5.html) — Deterministic animation canvas exposing `window.renderAt(t)` (and `postMessage` listener for preview iframe sync), with self-hosted `@font-face` WOFF2 typography.
- [`fonts/`](fonts/) — Bundled SIL OFL WOFF2 fonts (`InterVariable`, `InterDisplay` 700/800, `EBGaramond-MediumItalic`, `JetBrainsMono` 500/600) for identical cross-machine rendering.
- [`affiner_launch_video_preview.html`](affiner_launch_video_preview.html) — Self-contained interactive browser preview with scrubber, section jumps, and Web Audio cues (embeds `scene_v5.html` directly).
- [`generate_audio_v5.mjs`](generate_audio_v5.mjs) — Node.js script that synthesizes the 48 kHz stereo `soundtrack_v5.wav`.
- [`render.py`](render.py) — Playwright + FFmpeg parallel frame renderer and muxer.

## Prerequisites
- **Node.js 18+** (for `generate_audio_v5.mjs`)
- **Python 3.11+** with **Playwright** (`pip install playwright && playwright install chromium`)
- **FFmpeg** on `PATH` (with `libx264` and `aac` encoders)

## Build Steps

1. **Synthesize the soundtrack (`soundtrack_v5.wav`):**
   ```bash
   cd launch-video
   node generate_audio_v5.mjs
   ```

2. **Render a 4×3 keyframe contact sheet (fast sanity check):**
   ```bash
   python3 render.py --contact-sheet
   ```

3. **Render the full 1080×1920 60fps MP4:**
   ```bash
   python3 render.py --full --workers 4
   ```
   Optional flags:
   - `--chrome /path/to/chrome` (or set `CHROME_PATH`) to use a specific Chromium/Chrome binary.
   - `--no-sandbox` when running inside a container without Chromium user-namespace sandboxing.

> **Binary Artifacts & Git:** Rendered `.mp4` and `.wav` files are excluded from Git via `.gitignore` to keep the repository lightweight. Regenerate them deterministically with the commands above, or attach final release builds to GitHub Releases.

## Interactive Preview
Open `affiner_launch_video_preview.html` directly in any modern browser (or via `python3 -m http.server`).
