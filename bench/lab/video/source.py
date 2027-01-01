"""Open a file with ffmpeg and hand out its pictures and its sound with their own time stamps.

Two child processes read the file, one for the pictures and one for the sound, so that a
full picture queue never stops the sound. The time stamp of each picture comes from the
file through the metadata filter. No picture is repeated to reach a fixed rate.
"""
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading

import numpy as np

from .ring import CHANNELS, RATE

SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".ts", ".ogv"}
QUEUE = 10
PIPE = 1 << 20


def tool(name):
    """ffmpeg of the job data on the PC, else the one of the system."""
    return os.environ.get("A3_" + name.upper()) or shutil.which(name) or name


def child(command, **kwargs):
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs)


@dataclass(frozen=True)
class Clip:
    path: str
    title: str
    artist: str
    duration: float
    width: int
    height: int
    fps: float
    codec: str
    sound: bool
    cover: int | None                        # Index of an attached picture
    start: float

    @property
    def summary(self):
        return dict(title=self.title, artist=self.artist, duration=round(self.duration, 2), width=self.width,
                    height=self.height, fps=round(self.fps, 3), codec=self.codec, sound=self.sound)


def probe(path):
    raw = subprocess.run([tool("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                         capture_output=True, check=True, timeout=20).stdout
    data = json.loads(raw)
    attached = [s for s in data["streams"] if s["codec_type"] == "video" and s["disposition"]["attached_pic"]]
    video = next((s for s in data["streams"] if s["codec_type"] == "video" and s not in attached), None)
    if video is None:
        raise ValueError(f"No video in {path}")
    tags = {k.lower(): v for k, v in data["format"].get("tags", {}).items()}
    rate = Fraction(video.get("avg_frame_rate") if video.get("avg_frame_rate") not in (None, "0/0") else video["r_frame_rate"])
    return Clip(str(path), tags.get("title") or Path(path).stem.replace("_", " "), tags.get("artist", ""),
                float(data["format"].get("duration") or video.get("duration") or 0), video["width"], video["height"],
                float(rate), video["codec_name"], any(s["codec_type"] == "audio" for s in data["streams"]),
                attached[0]["index"] if attached else None, float(data["format"].get("start_time") or 0))


def playlist(paths):
    """Files in the given order. A folder stands for its films in name order."""
    found = []
    for path in map(Path, paths):
        files = sorted(p for p in path.iterdir() if p.suffix.lower() in SUFFIXES) if path.is_dir() else [path]
        for file in files:
            try:
                found.append(probe(file))
            except (subprocess.SubprocessError, ValueError, KeyError) as error:
                print(f"skipped {file.name}: {error}", flush=True)
    return found


def box(clip, size, mode):
    """Size of the scaled picture and the ffmpeg filter that makes it."""
    w, h = size
    if mode == "crop":                       # Original pixels, centre of the picture
        cw, ch = min(w, clip.width), min(h, clip.height)
        # A subsampled source otherwise rounds a 539 px crop down to 538.
        return (cw, ch), f"crop={cw}:{ch}:exact=1"
    ratio = clip.width / clip.height
    if mode == "fill":
        sw, sh = (w, round(w / ratio)) if w / ratio >= h else (round(h * ratio), h)
        return (w, h), f"scale={sw}:{sh}:flags=bicubic,crop={w}:{h}:exact=1"
    sw, sh = (w, round(w / ratio)) if w / ratio <= h else (round(h * ratio), h)
    return (sw, sh), f"scale={sw}:{sh}:flags=bicubic"


class Pictures:
    """Pictures of one clip from one position, scaled to size, in a short queue."""

    def __init__(self, clip, at, size, mode, hardware="none"):
        self.clip, self.at, self.mode, self.hardware = clip, at, mode, hardware
        self.size, filters = box(clip, size, mode)
        self.queue, self.lock = deque(), threading.Condition()
        self.ended = self.closed = False
        self.count, self.error = 0, ""
        read, write = os.pipe()
        fcntl.fcntl(write, fcntl.F_SETFD, 0)
        self.process = child(
            [tool("ffmpeg"), "-v", "error", "-nostats", *(["-hwaccel", hardware] if hardware != "none" else []),
             "-ss", f"{at:.6f}", "-i", clip.path, "-map", "0:V:0", "-an", "-sn", "-fps_mode", "passthrough",
             # FFmpeg only prints timestamps for frames with at least one metadata tag.
             "-vf", f"{filters},format=bgr0,metadata=mode=add:key=lab:value=1,"
                    f"metadata=mode=print:file='pipe\\:{write}':direct=1",
             "-f", "rawvideo", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(write,), bufsize=0)
        os.close(write)
        try:
            fcntl.fcntl(self.process.stdout, fcntl.F_SETPIPE_SZ, PIPE)
        except OSError:
            pass
        self.stamps = os.fdopen(read, "r")
        self.worker = threading.Thread(target=self.run, name="pictures", daemon=True)
        self.worker.start()

    def stamp(self):
        """Time of the next picture. The filter also prints other tags."""
        for line in self.stamps:
            if line.startswith("frame:"):
                return float(line.rsplit("pts_time:", 1)[1])
        return None

    def run(self):
        w, h = self.size
        stream = self.process.stdout
        while not self.closed:
            pixels = np.empty((h, w, 4), np.uint8)
            view, got = memoryview(pixels).cast("B"), 0
            while got < len(view):
                n = stream.readinto(view[got:])
                if not n:
                    break
                got += n
            if got < len(view):
                break
            pts = self.stamp()
            if pts is None:
                break
            at = self.at + pts               # With -ss before -i the output starts at zero
            with self.lock:
                self.lock.wait_for(lambda: len(self.queue) < QUEUE or self.closed)
                self.queue.append((at, self.number(at), pixels))
                self.count += 1
                self.lock.notify_all()
        if not self.closed and self.process.wait():
            self.error = self.process.stderr.read().decode(errors="replace").strip()[-400:]
        with self.lock:
            self.ended = True
            self.lock.notify_all()

    def number(self, at):
        """Number of the picture in the film, from its time stamp."""
        return round(at * self.clip.fps)

    def close(self):
        with self.lock:
            self.closed = True
            self.lock.notify_all()
        stop(self.process)
        self.worker.join(2)
        for stream in (self.stamps, self.process.stdout, self.process.stderr):
            stream.close()


class Sound:
    """Sound of one clip from one position, 48 kHz stereo, decoded ahead of the player."""

    AHEAD = RATE * 4

    def __init__(self, clip, at):
        self.blocks, self.size, self.lock = deque(), 0, threading.Condition()
        self.ended, self.closed = not clip.sound, False
        self.process = None
        if clip.sound:
            self.process = child([tool("ffmpeg"), "-v", "error", "-nostats", "-ss", f"{at:.6f}", "-i", clip.path,
                                  "-map", "0:a:0", "-vn", "-af", "aresample=async=1:first_pts=0", "-f", "s16le",
                                  "-ar", str(RATE), "-ac", str(CHANNELS), "pipe:1"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.worker = threading.Thread(target=self.run, name="sound", daemon=True)
            self.worker.start()

    def run(self):
        while not self.closed:
            data = self.process.stdout.read(4 * 1024)
            if not data:
                break
            block = np.frombuffer(data[:len(data) // 4 * 4], np.int16).reshape(-1, CHANNELS)
            with self.lock:
                self.lock.wait_for(lambda: self.size < self.AHEAD or self.closed)
                self.blocks.append(block)
                self.size += len(block)
        self.ended = True

    def take(self, count):
        """Up to count samples. Fewer when the decoder is late or the film is over."""
        parts, need = [], count
        with self.lock:
            while need and self.blocks:
                block = self.blocks.popleft()
                if len(block) > need:
                    self.blocks.appendleft(block[need:])
                    block = block[:need]
                parts.append(block)
                need -= len(block)
                self.size -= len(block)
            self.lock.notify_all()
        return np.concatenate(parts) if parts else np.zeros((0, CHANNELS), np.int16)

    def close(self):
        with self.lock:
            self.closed = True
            self.lock.notify_all()
        if self.process:
            stop(self.process)
            self.worker.join(2)
            self.process.stdout.close()


def stop(process):
    """End a child. It may have more than one thread, never more than one process."""
    if process.poll() is None:
        process.send_signal(signal.SIGKILL)
    process.wait()


def cover(clip, size):
    """The attached picture of the film, or a file next to it, as BGRX. None without a cover."""
    if clip.cover is not None:
        origin, select = clip.path, ["-map", f"0:{clip.cover}"]
    else:
        names = [Path(clip.path).with_suffix(s) for s in (".jpg", ".png")] + [Path(clip.path).with_name("cover.jpg")]
        origin, select = next((str(p) for p in names if p.is_file()), None), []
        if origin is None:
            return None
    w, h = size
    raw = subprocess.run([tool("ffmpeg"), "-v", "error", "-i", origin, *select, "-frames:v", "1", "-vf",
                          f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},format=bgr0",
                          "-f", "rawvideo", "pipe:1"], capture_output=True, timeout=20).stdout
    return np.frombuffer(raw, np.uint8).reshape(h, w, 4) if len(raw) == w * h * 4 else None
