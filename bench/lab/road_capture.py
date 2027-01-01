#!/usr/bin/env python3
"""Capture the simulated daytime road with its original traffic and no dashboard.

  .local-mmi/linux/venv/bin/python -B lab/road_capture.py OUT
  .local-mmi/linux/venv/bin/python -B lab/road_capture.py --fps 60 OUT60

OUT must be a new directory under an existing parent. Run offline with the lab
virtual environment, Playwright Chromium with WebGL 2, ffmpeg with libx264 and
libx264rgb, ffprobe and the normal live.render C backend. Nothing is downloaded.

The 12-second capture uses a simulated 30 Hz clock by default. At 60 Hz each
frame uses a new world state and a new draw. A 30 Hz reader will sample only
half of those frames. Neither rate measures real-time rendering speed.
The capture saves a lossless MKV for
--movie, an MP4 preview, six unmodified PNG stills and a verified frame ledger.
Compare frames.jsonl across runs to check pixels independent of container metadata.
hub.Movie adds its normal replay label at playback. It is absent from both files.
"""
import argparse
import base64
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import io
import json
from math import cos, pi
from pathlib import Path
import shutil
import socket
import subprocess
import time

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

from live import hub
from road_world import World, light_state, route

REPO = Path(__file__).resolve().parents[1]
ROAD = REPO / "lab/ui/road"

W, H = hub.W, hub.H
DEFAULT_FPS, DURATION_S, WARMUP_S = 30, 12, 20
SEED, ORIGIN = 6, 1168
FILES = ("scene.js", "vendor/three.module.js", "vendor/three.core.js")
INPUTS = [Path(__file__).resolve(), *(ROAD / path for path in FILES), *(
    REPO / "lab" / path for path in ("road_world.py", "live/hub.py", "live/render.py", "live/render.c", "phone/movie.py")
)]


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check(value, what):
    if not value:
        raise RuntimeError(what)


def write(path, data):
    with path.open("xb") as stream:
        stream.write(data)


def stills(fps):
    return (0, *(n * fps // DEFAULT_FPS for n in (72, 161, 246, 288)), DURATION_S * fps - 1)


def drive(fps=DEFAULT_FPS):
    # World owns the lane, road and traffic. We supply driver speed in m/s.
    world = World(seed=SEED, start_m=ORIGIN)
    for i in range(1 - WARMUP_S * fps, DURATION_S * fps):
        for _ in range(3):
            t = world.t_s
            speed = 18.9 + 3 * (1 + cos(pi * max(0, min(1, (t - 10) / 5))))
            world.advance(1 / (3 * fps), speed / (3 * fps), 0)
        check(not (world.contacts or world.red_lights or world.off_road()), "Invalid simulated trip")
        if i >= 0:
            yield dict(world=world.snapshot(), mps=speed, lamps=dict(lights="off", high=False),
                       signals=[light_state(world.t_s, j)[0] for j in range(len(route()["lights"]))])


@contextmanager
def camera(fps=DEFAULT_FPS):
    # Reserve a random loopback origin. Playwright fulfills every request from local assets.
    errors = []
    with socket.socket() as reserve, sync_playwright() as pw:
        reserve.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{reserve.getsockname()[1]}/"
        browser = pw.chromium.launch(args=["--use-angle=swiftshader", "--disable-background-networking"])
        page = browser.new_page(viewport=dict(width=W, height=H), service_workers="block")
        page.on("pageerror", lambda e: errors.append(str(e)))

        def asset(r):
            url = r.request.url
            if url == origin:
                r.fulfill(body='<canvas id="view"></canvas>', content_type="text/html")
            elif url.startswith(origin) and url[len(origin):] in FILES:
                r.fulfill(path=ROAD / url[len(origin):], content_type="application/javascript")
            else:
                errors.append("Unexpected request outside the capture bundle")
                r.abort()

        page.route("**/*", asset)
        try:
            page.goto(origin)
            info = page.evaluate("""async ({route,w,h,fps}) => {
              const {RoadScene} = await import('/scene.js');
              const canvas = document.querySelector('#view');
              const scene = new RoadScene(canvas,route,true);
              scene.resize(w,h,1);
              scene.bonnet.visible = false;
              const gl = scene.renderer.getContext(), ext = gl.getExtension('WEBGL_debug_renderer_info');
              let ready = false;
              window.frame = state => {
                const view = {...state, signal:index => state.signals[index]};
                if (!ready) {
                  for (let i=0;i<3;i++) scene.draw(view,0);
                  ready = true;
                }
                scene.draw(view,1/fps);
                if (gl.isContextLost() || gl.getError()) throw Error('WebGL readback failure');
                return canvas.toDataURL('image/png').split(',')[1];
              };
              return {renderer:ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
                      antialias:gl.getContextAttributes().antialias, version:gl.getParameter(gl.VERSION)};
            }""", dict(route=route(), w=W, h=H, fps=fps))
            info["chromium"] = browser.version

            def draw(state):
                blob = base64.b64decode(page.evaluate("state=>frame(state)", state), validate=True)
                check(not errors, errors)
                return blob

            yield draw, info
        finally:
            page.close()
            browser.close()


def capture(out, fps=DEFAULT_FPS):
    start = datetime.now(timezone.utc)
    clock = time.monotonic()
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "rawvideo", "-pixel_format", "rgb24",
           "-video_size", f"{W}x{H}", "-framerate", str(fps), "-i", "pipe:0",
           "-map", "0:v:0", "-an", "-c:v", "libx264rgb", "-preset", "veryfast", "-crf", "0",
           "-threads", "4", "-g", str(fps), "-pix_fmt", "rgb24", "strada.mkv",
           "-map", "0:v:0", "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14",
           "-threads", "4", "-g", str(fps), "-pix_fmt", "yuv420p", "-movflags", "+faststart", "strada.mp4"]
    keyframes = stills(fps)
    with camera(fps) as (draw, engine), (out / "frames.jsonl").open("x") as log:
        print(engine, flush=True)
        with subprocess.Popen(cmd, cwd=out, stdin=subprocess.PIPE) as encoder:
            for i, state in enumerate(drive(fps)):
                png = draw(state)
                with Image.open(io.BytesIO(png)) as image:
                    check(image.size == (W, H), "Wrong canvas dimensions")
                    rgb = image.convert("RGB").tobytes()
                if i in keyframes:
                    write(out / f"strada-{i:03}.png", png)
                encoder.stdin.write(rgb)
                world = state["world"]
                record = dict(index=i, t_s=i / fps, world_s=world["t_s"], distance_m=world["s"],
                              lane_m=world["d"], yaw=world["yaw"], speed_mps=state["mps"],
                              traffic=world["traffic"], rgb_sha256=hashlib.sha256(rgb).hexdigest())
                log.write(json.dumps(record, separators=(",", ":")) + "\n")
                if i % fps == 0:
                    print(f"{i}/{DURATION_S * fps} at {world['s']} m", flush=True)
            encoder.stdin.close()
            check(encoder.wait() == 0, "Encoder failure")
    return dict(utc_started=start.isoformat(), elapsed_wall_s=round(time.monotonic() - clock, 3),
                source="SIMULATED", clock="fixed simulation clock", fps=fps, duration_s=DURATION_S,
                renderer=engine, seed=SEED, start_m=ORIGIN, world_rate_hz=3 * fps, warmup_s=WARMUP_S,
                route_changes="none", visibility="RoadScene canvas alone, bonnet hidden, no HUD",
                scene="Original geometry and traffic model. Driver speed supplied by road_capture.py.",
                interpolation=False, audio=False, command=cmd, inputs={str(p.relative_to(REPO)): sha(p) for p in INPUTS},
                ffmpeg=subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[0])


def verify(out, fps=DEFAULT_FPS):
    count = DURATION_S * fps
    rows = [json.loads(line) for line in (out / "frames.jsonl").read_text().splitlines()]
    check(len(rows) == count == len({row["rgb_sha256"] for row in rows}), "Duplicate or missing RGB frames")
    check(all(r["index"] == i and r["t_s"] == i / fps and abs(r["world_s"] - WARMUP_S - i / fps) < .001
              for i, r in enumerate(rows)), "Unexpected simulation time")
    probes = {}
    for name in ("strada.mkv", "strada.mp4"):
        cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "v:0", "-count_frames", "-show_entries",
               "stream=codec_name,pix_fmt,width,height,avg_frame_rate,nb_read_frames:format=duration",
               "-of", "json", str(out / name)]
        probe = json.loads(subprocess.check_output(cmd))
        track, = probe["streams"]
        check((track["width"], track["height"], track["avg_frame_rate"], int(track["nb_read_frames"])) ==
              (W, H, f"{fps}/1", count) and abs(float(probe["format"]["duration"]) - DURATION_S) < .001, name)
        probes[name] = probe
    for i in stills(fps):
        with Image.open(out / f"strada-{i:03}.png") as image:
            check(hashlib.sha256(image.convert("RGB").tobytes()).hexdigest() == rows[i]["rgb_sha256"], f"Still {i}")
    master = out / "strada.mkv"
    with ExitStack() as stack:
        raw = stack.enter_context(hub.decoder(master, ["-an", "-pix_fmt", "rgb24", "-threads", "1",
                                                      "-frames:v", str(count), "-f", "rawvideo"]))
        source = hub.Movie(stack, master, fps, audio=False, frames=None)
        first = []
        for i in range(count + 3):
            decoded, pcm, _ = source.frame(i, fps)
            check(not pcm.any() and pcm.shape == (hub.RATE // fps, 2), "Unexpected audio")
            if i < count:
                rgb = raw.read(W * H * 3)
                check(hashlib.sha256(rgb).hexdigest() == rows[i]["rgb_sha256"], f"RGB mismatch {i}")
                expected = np.zeros((H, W), dtype="<u4")
                bgr = np.frombuffer(rgb, np.uint8).reshape(H, W, 3)[:, :, ::-1]
                expected.view(np.uint8).reshape(H, W, 4)[:, :, :3] = bgr
                hub.label(expected, "REPLAY   File locale")
                check(np.array_equal(expected, decoded), f"hub.Movie mismatch {i}")
                if i < 3:
                    first.append(decoded)
            else:
                check(np.array_equal(first[i - count], decoded), f"Loop mismatch {i}")
    incoming = {item[0] for r in rows for item in r["traffic"] if item[4] < 0 and 0 <= item[1] - r["distance_m"] < 2}
    return dict(probes=probes, master_exact_rgb=count, distinct_rgb=count, hub_movie_exact_with_runtime_label=count,
                loop_frames_verified=3, incoming_passes=len(incoming), distance_m=[rows[0]["distance_m"], rows[-1]["distance_m"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path, metavar="OUT", help="New directory for rendered media and verification")
    parser.add_argument("--fps", type=int, choices=(30, 60), default=DEFAULT_FPS,
                        help="New rendered frames per simulated second (default 30)")
    args = parser.parse_args()
    out = args.out.expanduser()
    if not out.name or out.name == ".." or out.exists() or out.is_symlink() or not out.parent.is_dir():
        parser.error("Choose a new directory under an existing parent")
    out = out.parent.resolve() / out.name
    if out.is_relative_to(REPO / "firmware-stock"):
        parser.error("The original firmware directory is read-only")
    if (W, H) != (1280, 720) or hub.RATE % args.fps:
        parser.error("Expected 1280x720 and an integer audio block length in hub.Movie")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            parser.error(f"Missing local dependency: {tool}")
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True).split()
    if not {"libx264", "libx264rgb"}.issubset(encoders):
        parser.error("This ffmpeg build needs libx264 and libx264rgb")
    try:
        out.mkdir(mode=0o700)
    except OSError as error:
        parser.error(str(error))

    proof = capture(out, args.fps)
    proof["verification"] = verify(out, args.fps)
    write(out / "provenance.json", (json.dumps(proof, indent=2) + "\n").encode())
    files = ("strada.mkv", "strada.mp4", "frames.jsonl", "provenance.json", *(f"strada-{i:03}.png" for i in stills(args.fps)))
    write(out / "SHA256SUMS", "".join(f"{sha(out / name)}  {name}\n" for name in files).encode())
    print(json.dumps(proof["verification"], indent=2))
    print("Verified local movie:", out / "strada.mkv")


if __name__ == "__main__":
    main()
