"""Offline local video producer. Run as python -m live.hub with lab on PYTHONPATH."""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import zlib

os.environ.setdefault("OMP_NUM_THREADS", "10")
os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
import numpy as np
from PIL import Image, ImageOps

if __package__ == "live":
    import road_dynamics as dynamics
    from video.ring import PcmRing, RATE, SourceRing, now_us
else:
    from .. import road_dynamics as dynamics
    from ..video.ring import PcmRing, RATE, SourceRing, now_us
from . import parking, render

W, H = 1280, 720
HOLD_US = 700_000


def label(image, text, colour="#ffffff"):
    render.bar(image, 16, 16, 480, 44, "#101820", .85)
    render.write(image, 30, 47, text, 24, colour)
    return image


class Camera:
    def __init__(self, source, start):
        car = dynamics.Car()
        car.command(dict(ignition="start", brake=.35, start_stop=False))
        car.advance(round(1 / parking.STEP_S))
        car.command(dict(selector="D"))
        self.scene = parking.Parking(car)
        self.source = source
        self.step = self.until = self.beep = 0
        self.start = start
        self.pictures = parking.Pictures()
        self.advance(start)
        self.pictures.rear_view(self.scene)  # Build geometry and textures before anchoring the clock.

    def advance(self, seconds):
        while self.step < int(seconds / parking.STEP_S):
            previous = self.scene.car.selector
            self.scene.advance()
            self.step += 1
            if previous == "R" and self.scene.car.selector == "D":
                self.until = round(self.step * parking.STEP_S * 1e6) + HOLD_US

    def frame(self, index, fps):
        seconds = self.start + index / fps
        self.advance(seconds)
        scene, views = self.scene, self.pictures
        gear = scene.car.selector
        active = self.source != "auto" or gear == "R" or round(seconds * 1e6) < self.until
        state = dict(scene.state(), gear=gear, camera=active, world_ms=self.step * dynamics.STEP_MS)
        first, count = index * RATE // fps, RATE // fps
        sound = np.zeros((count, 2), "<i2")
        if not active:
            return label(np.zeros((H, W), np.uint32), f"SIMULATO   {gear}   Camera spenta"), sound, state
        interval, side = parking.tone_interval(scene.distances)
        if interval is not None:
            if first >= self.beep + round(interval * RATE):
                self.beep = first
            n = np.arange(first, first + count) - self.beep
            wave = 5500 * np.sin(2 * np.pi * (850 if side == "rear" else 1150) * n / RATE)
            if interval:
                wave[n >= RATE * .08] = 0
            sound[:] = wave[:, None]
        mesh = views.world(scene)
        image = views.rear_view(scene, mesh)
        if self.source == "parking":
            combined = np.zeros_like(image)
            render.place(image, (0, 0, W, H), combined, (0, 112, 880, 495))
            combined[:, 880:] = views.bird_view(scene, mesh)
            image = combined
        distance = min(scene.distances.values(), default=None)
        text, colour = "", "#ffffff"
        if distance is not None:
            text = f"   {'Dietro' if side == 'rear' else 'Davanti'} {distance:.2f} m"
            colour = parking.colour_of(distance)
        return label(image, f"SIMULATO   {gear}{text}", colour), sound, state


@contextmanager
def decoder(path, flags, *, loop=False):
    # Only ordinary local media containers, no playlist demuxer or network protocols.
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
           "-format_whitelist", "mov,matroska,webm,avi,mpegts,mpeg", "-threads", "4",
           "-filter_threads", "2", *(["-stream_loop", "-1"] if loop else []),
           "-i", str(path.resolve()), *flags, "pipe:1"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        try:
            yield proc.stdout
        finally:
            if proc.poll() is None:
                # FFmpeg flushes its last packet on SIGTERM. Keep the read end open while it drains.
                proc.terminate()
                try:
                    proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()


class Movie:
    def __init__(self, stack, path, fps, audio, frames):
        if frames is None and audio:
            raise ValueError("Continuous playback supports video only")
        scale = f"fps={fps},scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2"
        limit = [] if frames is None else ["-frames:v", str(frames)]
        self.video = stack.enter_context(decoder(path, ["-an", "-vf", scale, "-pix_fmt", "bgr0",
                                                        "-threads", "1", *limit, "-f", "rawvideo"],
                                                 loop=frames is None))
        self.audio = stack.enter_context(decoder(path, ["-vn", "-ar", str(RATE), "-ac", "2",
                                                        "-t", str(frames / fps), "-f", "s16le"])) if audio else None

    def frame(self, index, fps):
        data = self.video.read(W * H * 4)
        if len(data) != W * H * 4:
            raise EOFError(f"Missing video frame {index}")
        image = np.frombuffer(data, "<u4").reshape(H, W).copy()
        image &= 0xffffff
        size = RATE // fps * 4
        pcm = self.audio.read(size) if self.audio else bytes(size)
        if len(pcm) != size:
            raise EOFError(f"Missing audio at frame {index}")
        return label(image, "REPLAY   File locale"), np.frombuffer(pcm, "<i2").reshape(-1, 2), {}


class Slides:
    def __init__(self, path):
        self.files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png"})
        if not self.files:
            raise ValueError("No local pictures")

    def frame(self, index, fps):
        slide = (index // fps) % len(self.files)
        if index % fps == 0:
            with Image.open(self.files[slide]) as source:
                image = ImageOps.pad(source.convert("RGB"), (W, H))
                pixels = np.frombuffer(image.tobytes("raw", "BGRX"), "<u4").reshape(H, W).copy()
                self.image = label(pixels, "REPLAY   Foto locali")
        return self.image, np.zeros((RATE // fps, 2), "<i2"), dict(slide=slide)


def run(args):
    with ExitStack() as stack:
        if args.source == "file":
            source = Movie(stack, args.input, args.fps, args.audio, args.frames)
        elif args.source == "folder":
            source = Slides(args.input)
        else:
            source = Camera(args.source, args.start)
        # Prime the file decoder before timing playback.
        first = source.frame(0, args.fps) if args.input else None
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        targets = ("cluster", "central") if args.target == "both" else (args.target,)
        rings = {name: SourceRing(args.out / name, (4, W, H, args.fps)) for name in targets}
        pcm = PcmRing(args.out / "pcm-ring", create=True)
        log = stack.enter_context((args.out / "frames.jsonl").open("x", buffering=1))
        delays, skew, changes, previous = [], [], 0, None
        anchor = now_us()
        pcm.anchor = (0, anchor + 2_000_000 // args.fps)
        for i in range(args.frames):
            due = pcm.time_of(i * RATE // args.fps)
            time.sleep(max(0, due - 2_000_000 // args.fps - now_us()) / 1e6)
            sample = now_us()
            image, sound, state = first if not i and first else source.frame(i, args.fps)
            crc = zlib.crc32(image)
            changed = previous != crc
            changes += changed
            previous = crc
            arrivals = {}
            for name, ring in rings.items():
                number = ring.write(image, sample)
                arrivals[name] = now_us()
            pcm.write(sound)
            if args.stdout:
                sys.stdout.buffer.write(image)
                sys.stdout.buffer.flush()
            delays.append(max(arrivals.values()) - sample)
            skew.append(max(arrivals.values()) - min(arrivals.values()))
            print(json.dumps(dict(n=number, due_us=due, sample_us=sample, ready_us=arrivals, crc32=crc,
                                  changed=changed, pcm_end=int(pcm.head[0]), **state)), file=log)
        end = now_us()
        duration = max(end - anchor, args.frames * 1e6 / args.fps)
        result = dict(origin="REPLAY" if args.input else "SIMULATO", source=args.source, targets=targets,
                      fps=args.fps, frames=args.frames, changed=changes, elapsed_us=end-anchor,
                      delivered_fps=round(args.frames * 1e6 / duration, 3), changed_fps=round(changes * 1e6 / duration, 3),
                      sample_to_last_p95_us=int(np.percentile(delays, 95)), skew_max_us=max(skew),
                      pcm_samples=int(pcm.head[0]), file_audio=args.audio)
        (args.out / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result), file=sys.stderr)


def parse_args(presenter=False):
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Sorgenti locali per quadro e display centrale")
    parser.add_argument("source", choices=["rear", "auto", "parking", "file", "folder"])
    parser.add_argument("--target", choices=["cluster", "central", "both"], default="both")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--frames", type=int, default=90)
    parser.add_argument("--fps", type=int, choices=[30, 60], default=30)
    parser.add_argument("--start", type=float, default=0, help="Secondi iniziali della manovra simulata")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--audio", action="store_true", help="Decodifica anche la traccia del film")
    parser.add_argument("--stdout", action="store_true", help="Scrive BGRX puro su stdout")
    if presenter:
        parser.add_argument("--dump", action="store_true", help="Conserva i due flussi BGRX completi")
    args = parser.parse_args()
    if args.frames < 1 or not 0 <= args.start <= 120:
        parser.error("Numero di immagini o tempo iniziale non valido")
    if args.source in ("file", "folder"):
        if args.start or not args.input or not (args.input.is_file() if args.source == "file" else args.input.is_dir()):
            parser.error("Specificare un ingresso locale valido senza --start")
    elif args.input:
        parser.error("Ingresso esterno non previsto per la manovra")
    if args.audio and args.source != "file":
        parser.error("--audio richiede un film")
    return args


if __name__ == "__main__":
    run(parse_args())
