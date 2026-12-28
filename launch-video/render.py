"""
Render Affiner Launch Video v5 (1080x1920 @ 60fps) from `scene_v5.html` + `soundtrack_v5.wav`.
Uses Playwright headless Chromium for deterministic frame capture and FFmpeg for encoding/muxing.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import contextlib
import os
import subprocess
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
WIDTH = 1080
HEIGHT = 1920
FPS = 60
DURATION = 40.0


def _chromium_launch_kwargs(chrome_path: str | None = None, no_sandbox: bool = False) -> dict[str, object]:
    args = ["--font-render-hinting=none"]
    if no_sandbox:
        args.extend(["--no-sandbox", "--disable-gpu-sandbox"])
    kwargs: dict[str, object] = {"args": args}
    resolved_chrome = chrome_path or os.environ.get("CHROME_PATH")
    if resolved_chrome:
        chrome = Path(resolved_chrome)
        if not chrome.exists():
            raise FileNotFoundError(f"Configured Chrome executable not found: {chrome}")
        kwargs["executable_path"] = str(chrome)
    return kwargs


def render_contact_sheet(
    scene_html: Path,
    contact_png: Path,
    duration: float,
    *,
    chrome_path: str | None = None,
    no_sandbox: bool = False,
) -> None:
    scene_resolved = scene_html.resolve()
    if not scene_resolved.exists():
        raise FileNotFoundError(f"Scene HTML not found: {scene_resolved}")

    timestamps = [11.95, 12.25, 14.40, 16.25, 18.70, 19.28, 21.00, 23.35, 23.75, 26.20, 28.75, 31.40]
    timestamps = [min(t, max(0.0, duration)) for t in timestamps]

    with tempfile.TemporaryDirectory(prefix="affiner_contact_") as tmp_name:
        tmp_dir = Path(tmp_name)
        with sync_playwright() as p:
            browser = p.chromium.launch(**_chromium_launch_kwargs(chrome_path, no_sandbox))
            try:
                page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
                page.goto(scene_resolved.as_uri(), wait_until="load")
                page.evaluate("document.fonts.ready")

                for idx, t in enumerate(timestamps):
                    page.evaluate(f"window.renderAt({t:.4f})")
                    page.screenshot(path=str(tmp_dir / f"kf_{idx:02d}.png"), type="png")
                    print(f"Captured keyframe {idx + 1}/{len(timestamps)} @ t={t:.2f}s", flush=True)
            finally:
                browser.close()

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(tmp_dir / "kf_%02d.png"),
                "-vf",
                "scale=360:640,tile=4x3:padding=12:margin=12:color=#d6d3d1",
                str(contact_png),
            ],
            check=True,
        )
    print(f"Contact sheet written to {contact_png}")


def render_chunk(args: tuple[int, int, int, Path, str, str | None, bool]) -> Path:
    worker_id, start_frame, end_frame, chunk_mp4, scene_uri, chrome_path, no_sandbox = args
    t0 = time.time()
    stderr_file = chunk_mp4.with_suffix(".ffmpeg.err")
    ffmpeg_proc: subprocess.Popen[bytes] | None = None

    with stderr_file.open("wb") as err_fh:
        try:
            ffmpeg_proc = subprocess.Popen(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-framerate",
                    str(FPS),
                    "-i",
                    "-",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "16",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(chunk_mp4),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
            )
            if ffmpeg_proc.stdin is None:
                raise RuntimeError(f"FFmpeg chunk {worker_id} stdin pipe unavailable")

            with sync_playwright() as p:
                browser = p.chromium.launch(**_chromium_launch_kwargs(chrome_path, no_sandbox))
                try:
                    page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
                    page.goto(scene_uri, wait_until="load")
                    page.evaluate("document.fonts.ready")
                    cdp = page.context.new_cdp_session(page)

                    total = end_frame - start_frame
                    for i, frame in enumerate(range(start_frame, end_frame)):
                        t = frame / FPS
                        page.evaluate(f"window.renderAt({t:.6f})")
                        res = cdp.send("Page.captureScreenshot", {"format": "png"})
                        try:
                            ffmpeg_proc.stdin.write(base64.b64decode(res["data"]))
                        except BrokenPipeError:
                            # FFmpeg exited early; break cleanly so wait() + stderr_file report the real cause
                            break
                        if (i + 1) % 120 == 0 or i + 1 == total:
                            elapsed = time.time() - t0
                            fps_actual = (i + 1) / max(0.01, elapsed)
                            print(
                                f"[Worker {worker_id}] {i + 1}/{total} frames ({fps_actual:.1f} f/s)",
                                flush=True,
                            )
                finally:
                    browser.close()

            with contextlib.suppress(OSError):
                ffmpeg_proc.stdin.close()
            ffmpeg_proc.wait()
        except Exception:
            if ffmpeg_proc is not None and ffmpeg_proc.poll() is None:
                try:
                    if ffmpeg_proc.stdin and not ffmpeg_proc.stdin.closed:
                        ffmpeg_proc.stdin.close()
                except OSError:
                    pass
                ffmpeg_proc.terminate()
                try:
                    ffmpeg_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    ffmpeg_proc.kill()
                    ffmpeg_proc.wait()
            raise

    if ffmpeg_proc is not None and ffmpeg_proc.returncode != 0:
        err_text = stderr_file.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"FFmpeg chunk {worker_id} failed (exit {ffmpeg_proc.returncode}): {err_text}")
    stderr_file.unlink(missing_ok=True)
    return chunk_mp4


def render_full(
    scene_html: Path,
    audio_wav: Path,
    out_mp4: Path,
    duration: float,
    workers: int = 4,
    *,
    chrome_path: str | None = None,
    no_sandbox: bool = False,
) -> None:
    scene_resolved = scene_html.resolve()
    audio_resolved = audio_wav.resolve()
    if not scene_resolved.exists():
        raise FileNotFoundError(f"Scene HTML not found: {scene_resolved}")
    if not audio_resolved.exists():
        raise FileNotFoundError(
            f"Audio WAV not found: {audio_resolved}. Generate it first with: node generate_audio_v5.mjs"
        )
    if duration <= 0:
        raise ValueError(f"duration must be > 0, got {duration}")

    total_frames = round(duration * FPS)
    if total_frames < 1:
        raise ValueError(f"duration {duration}s is too short to render at least 1 frame at {FPS} fps")
    if workers < 1 or workers > total_frames:
        raise ValueError(f"workers must be between 1 and {total_frames}, got {workers}")

    t0 = time.time()
    scene_uri = scene_resolved.as_uri()

    with tempfile.TemporaryDirectory(prefix="affiner_chunks_") as tmp_name:
        chunks_dir = Path(tmp_name)
        chunk_size = total_frames // workers
        tasks = []
        for w in range(workers):
            start_f = w * chunk_size
            end_f = total_frames if w == workers - 1 else (w + 1) * chunk_size
            tasks.append((w, start_f, end_f, chunks_dir / f"chunk_{w}.mp4", scene_uri, chrome_path, no_sandbox))

        print(
            f"Rendering {total_frames} frames ({duration}s @ {FPS}fps, {WIDTH}x{HEIGHT}) across {workers} workers...",
            flush=True,
        )
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
            chunk_paths = list(ex.map(render_chunk, tasks))

        concat_list = chunks_dir / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{p.name}'" for p in chunk_paths) + "\n",
            encoding="utf-8",
        )

        print("Muxing video chunks + 48kHz stereo audio into final MP4...", flush=True)
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-i",
                str(audio_resolved),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-ar",
                "48000",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ],
            check=True,
        )

    elapsed = time.time() - t0
    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"DONE! {out_mp4} ({size_mb:.2f} MB) rendered in {elapsed:.1f}s")


def main() -> int:
    ap = argparse.ArgumentParser(description="Render Affiner Launch Video v5 via Playwright + FFmpeg.")
    ap.add_argument("--contact-sheet", action="store_true", help="Render 4x3 keyframe contact sheet PNG")
    ap.add_argument("--full", action="store_true", help="Render full 1080x1920 60fps MP4 with soundtrack")
    ap.add_argument("--scene", default=str(BASE_DIR / "scene_v5.html"), help="Path to scene HTML")
    ap.add_argument("--audio", default=str(BASE_DIR / "soundtrack_v5.wav"), help="Path to 48kHz WAV soundtrack")
    ap.add_argument("--out", default=str(BASE_DIR / "Affiner_Launch_Video_v5_9x16.mp4"), help="Output MP4 path")
    ap.add_argument("--contact-out", default=str(BASE_DIR / "contact_sheet_v5.png"), help="Output contact sheet PNG")
    ap.add_argument("--duration", type=float, default=DURATION, help="Video duration in seconds")
    ap.add_argument("--workers", type=int, default=4, help="Parallel Chromium/FFmpeg worker processes")
    ap.add_argument("--chrome", default=None, help="Optional path to system Chrome/Chromium binary (or CHROME_PATH env)")
    ap.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (for root containers)")
    args = ap.parse_args()

    if args.contact_sheet:
        render_contact_sheet(
            Path(args.scene),
            Path(args.contact_out),
            args.duration,
            chrome_path=args.chrome,
            no_sandbox=args.no_sandbox,
        )
        return 0
    if args.full:
        render_full(
            Path(args.scene),
            Path(args.audio),
            Path(args.out),
            args.duration,
            workers=args.workers,
            chrome_path=args.chrome,
            no_sandbox=args.no_sandbox,
        )
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
