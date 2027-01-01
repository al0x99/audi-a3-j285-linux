"""Private, stationary simulator only. Accept the lab's eight-second pattern and no other media."""
import hashlib
import json
import subprocess
import zlib

import numpy as np

from bench import LIVE, save
from mmi_j285_lab import mono_us

SHA = "a663cce35f64c5e12efcfbf6c249c12af8ed118ac5a2f65001638e2da0f2a2aa"
RPM = (850, 2100, 3200, 1400)


def decode(file):
    if not file.is_file() or file.stat().st_size > 300000:
        raise ValueError("Expected the local synthetic fixture")
    data = file.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA:
        raise ValueError("Unexpected synthetic fixture checksum")
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-protocol_whitelist", "pipe",
        "-threads", "1", "-f", "matroska", "-i", "pipe:0", "-map", "0:v:0", "-an",
        "-pix_fmt", "bgr24", "-threads", "1", "-f", "rawvideo", "pipe:1"], input=data)
    return np.frombuffer(raw, np.uint8).reshape(240, 360, 640, 3)


def canvas(frame):
    image = np.zeros((720, 1920, 4), np.uint8)
    image[180:540, 640:1280, :3] = frame
    return image.tobytes()


class Movie:
    def __init__(self, path, output):
        self.frames = decode(path)
        self.output = output
        self.instance = self.start = self.stop = None
        self.ack = self.issued = self.ack_us = self.request_us = self.asked = 0

    def halt(self, reason):
        if self.stop is None:
            self.stop = dict(reason=reason, host_us=mono_us())
            self.report()

    def report(self):
        save(self.output / "movie.json", dict(source="SIMULATED", sha256=SHA, fps=30, frames=240,
             start_us=self.start, stop=self.stop, instance=self.instance, rpm=RPM, origin="CLOCK_MONOTONIC"))

    def sample(self, ready):
        if self.stop is not None or (not ready and self.start is None):
            return None
        try:
            v = json.loads((LIVE / "vehicle.json").read_bytes())
            now = mono_us()
            if (not isinstance(v["instance"], str) or not v["instance"] or
                    any(type(v[k]) is not int for k in ("seq", "host_us", "speed_kmh", "tach_rpm"))
                    or not 0 <= now - v["host_us"] <= 1000000):
                raise ValueError
        except (OSError, KeyError, TypeError, ValueError):
            if self.start is not None:
                self.halt("missing or stale speed")
            return None
        self.instance = self.instance or v["instance"]
        if v["speed_kmh"] != 0 or v["instance"] != self.instance or not self.ack <= v["seq"] <= self.issued:
            self.halt("motion or inconsistent vehicle sample")
            return None
        if self.ack < v["seq"]:
            if v["tach_rpm"] != self.asked:
                self.halt("unexpected SPI reply")
                return None
            self.ack, self.ack_us = v["seq"], v["host_us"]
        if not self.ack or now - self.ack_us > 1500000:
            if self.start is not None:
                self.halt("stale SPI acknowledgement")
                return None
            ready = False
        if self.start is not None and not ready:
            self.halt("Navi no longer selected")
            return None
        if ready and self.start is None:
            self.start = now
            self.report()
        elapsed = now - self.start if self.start is not None else 0
        if self.ack == self.issued and now - self.request_us >= 160000:
            self.issued += 1
            self.asked = RPM[(elapsed // 4000000) % len(RPM)]
            self.request_us = now
            save(LIVE / "vehicle-request.json", dict(instance=self.instance, seq=self.issued,
                 host_us=now, speed_kmh=0, tach_rpm=self.asked))
        if not ready:
            return None
        loop, index = divmod(elapsed * 30 // 1000000, len(self.frames))
        frame = self.frames[index]
        return dict(movie_index=index, movie_loop=loop, movie_bgr_crc32=zlib.crc32(frame),
                    movie_vehicle_us=v["host_us"], movie_ack_us=self.ack_us, movie_ack=self.ack,
                    movie_kmh=v["speed_kmh"], movie_rpm=v["tach_rpm"], video_host_us=now), canvas(frame)
