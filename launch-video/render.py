import argparse
import base64
import concurrent.futures
import subprocess
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
WIDTH = 1080
HEIGHT = 1920
FPS = 60
DURATION = 40.0
TOTAL_FRAMES = int(DURATION * FPS)


def _chromium_launch_kwargs():
    kwargs = {"args": ["--no-sandbox", "--disable-gpu-sandbox", "--font-render-hinting=none"]}
    chrome = Path("/usr/bin/google-chrome")
    if chrome.exists():
        kwargs["executable_path"] = str(chrome)
    return kwargs


def render_contact_sheet(scene_html: Path, contact_png: Path, duration: float):
    timestamps = [0.55, 2.80, 7.60, 10.60, 12.10, 12.42, 14.60, 17.50, 20.15, 22.80, 27.20, 31.80]
    tmp_dir = BASE_DIR / "contact_frames_v5"
    tmp_dir.mkdir(exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(**_chromium_launch_kwargs())
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
        page.goto(scene_html.as_uri(), wait_until="load")
        page.evaluate("document.fonts.ready")

        for idx, t in enumerate(timestamps):
            page.evaluate(f"window.renderAt({t:.4f})")
            page.screenshot(path=str(tmp_dir / f"kf_{idx:02d}.png"), type="png")
            print(f"Captured keyframe {idx+1}/{len(timestamps)} @ t={t:.2f}s", flush=True)
        browser.close()

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(tmp_dir / "kf_%02d.png"),
            "-vf", "scale=360:640,tile=4x3:padding=12:margin=12:color=#d6d3d1",
            str(contact_png),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"Contact sheet written to {contact_png}")


def render_chunk(args):
    worker_id, start_frame, end_frame, chunk_mp4, scene_uri = args
    t0 = time.time()
    ffmpeg_proc = subprocess.Popen(
        [
            "ffmpeg", "-y",
            "-f", "image2pipe",
            "-vcodec", "png",
            "-framerate", str(FPS),
            "-i", "-",
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "16",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(chunk_mp4),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(**_chromium_launch_kwargs())
        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
        page.goto(scene_uri, wait_until="load")
        page.evaluate("document.fonts.ready")
        cdp = page.context.new_cdp_session(page)

        total = end_frame - start_frame
        for i, frame in enumerate(range(start_frame, end_frame)):
            t = frame / FPS
            page.evaluate(f"window.renderAt({t:.6f})")
            res = cdp.send("Page.captureScreenshot", {"format": "png"})
            ffmpeg_proc.stdin.write(base64.b64decode(res["data"]))
            if (i + 1) % 120 == 0 or i + 1 == total:
                elapsed = time.time() - t0
                fps_actual = (i + 1) / max(0.01, elapsed)
                print(f"[Worker {worker_id}] {i+1}/{total} frames ({fps_actual:.1f} f/s)", flush=True)

        browser.close()

    ffmpeg_proc.stdin.close()
    err = ffmpeg_proc.stderr.read()
    ffmpeg_proc.wait()
    if ffmpeg_proc.returncode != 0:
        raise RuntimeError(f"FFmpeg chunk {worker_id} failed: {err.decode()}")
    return chunk_mp4


def render_full(scene_html: Path, audio_wav: Path, out_mp4: Path, duration: float, workers: int = 4):
    t0 = time.time()
    chunks_dir = BASE_DIR / "chunks_v5"
    chunks_dir.mkdir(exist_ok=True)
    scene_uri = scene_html.as_uri()
    total_frames = int(round(duration * FPS))

    chunk_size = total_frames // workers
    tasks = []
    for w in range(workers):
        start_f = w * chunk_size
        end_f = total_frames if w == workers - 1 else (w + 1) * chunk_size
        tasks.append((w, start_f, end_f, chunks_dir / f"chunk_{w}.mp4", scene_uri))

    print(f"Rendering {total_frames} frames ({duration}s @ {FPS}fps, {WIDTH}x{HEIGHT}) across {workers} workers...", flush=True)
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
        chunk_paths = list(ex.map(render_chunk, tasks))

    concat_list = chunks_dir / "concat.txt"
    concat_list.write_text("\n".join(f"file '{p.resolve()}'" for p in chunk_paths) + "\n")

    print("Muxing video chunks + 48kHz stereo audio into final MP4...", flush=True)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-i", str(audio_wav),
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "256k", "-ar", "48000",
            "-shortest",
            "-movflags", "+faststart",
            str(out_mp4),
        ],
        check=True,
    )
    elapsed = time.time() - t0
    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"DONE! {out_mp4} ({size_mb:.2f} MB) rendered in {elapsed:.1f}s")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--contact-sheet", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--scene", default=str(BASE_DIR / "scene_v5.html"))
    ap.add_argument("--audio", default=str(BASE_DIR / "soundtrack_v5.wav"))
    ap.add_argument("--out", default=str(BASE_DIR / "Affiner_Launch_Video_v5_9x16.mp4"))
    ap.add_argument("--contact-out", default=str(BASE_DIR / "contact_sheet_v5.png"))
    ap.add_argument("--duration", type=float, default=40.0)
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    if args.contact_sheet:
        render_contact_sheet(Path(args.scene), Path(args.contact_out), args.duration)
    elif args.full:
        render_full(Path(args.scene), Path(args.audio), Path(args.out), args.duration, workers=args.workers)
    else:
        ap.print_help()
