"""Loop a local film through the two VC4 rings while the simulated vehicle is parked."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import zlib

import numpy as np
from PIL import Image

from . import link
if __package__ == "phone":
    from live import hub
    from live.feed import MAX_AGE_US, PairReader
    from video.ring import SourceRing, now_us
else:
    from ..live import hub
    from ..live.feed import MAX_AGE_US, PairReader
    from ..video.ring import SourceRing, now_us

FPS = 30
SAMPLE_US = 100_000
PROJECTION_STOP = object()


def encode_pair(pair):
    """Encode the same decoded pair for the cluster and the central screen."""
    panel = Image.new("RGB", link.SIZES[link.CENTRAL])
    picture = Image.frombytes("RGB", (hub.W, hub.H), pair.central, "raw", "BGRX")
    panel.paste(picture, ((panel.width - hub.W) // 2, (panel.height - hub.H) // 2))
    jpeg = BytesIO()
    panel.save(jpeg, "JPEG", quality=88)
    return pair.cluster_tile(), jpeg.getvalue()


def frame_bgrx(tile, number, area):
    """Keep the test identifier in the black band, below the moving picture."""
    if __package__ == "phone":
        from video.screen import mark, mark_place
    else:
        from ..video.screen import mark, mark_place
    x, y, width, height = area
    raster = np.zeros((720, 1920, 4), dtype=np.uint8)
    raster[y:y + height, x:x + width, :3] = np.frombuffer(tile, np.uint8).reshape(height, width, 3)
    left, top = mark_place(area)
    strip = mark(number)
    h, w = strip.shape[:2]
    raster[top - 2:top - 2 + h, left - 2:left - 2 + w, :3] = strip[..., :3]
    return raster.tobytes()


class Movie:
    def __init__(self, movie_path, output_path, *, interval_us=SAMPLE_US, fps=FPS):
        self.path, self.output = Path(movie_path), Path(output_path)
        if fps not in (30, 60) or interval_us < 0:
            raise ValueError("Expected a 30 or 60 Hz decoder and a nonnegative sample interval")
        self.fps = fps
        # With no interval the two ring heads, not a second clock, determine freshness.
        self.interval_us = max(1_000_000 // fps, interval_us) if interval_us else 0
        self.updated = asyncio.Event() if not interval_us else None
        self.stop, self.wake = Event(), Event()
        self.active = self.busy = False
        self.worker = self.reader = None
        self.since = self.until = self.next_us = 0
        self.produced = self.blocked = self.expired = 0
        self.request_us = self.first_us = None
        self.delays = []

    def _source_digest(self):
        with self.path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    async def __aenter__(self):
        if self.active or self.stop.is_set():
            raise RuntimeError("Use a new movie session")
        if not self.path.is_file():
            raise ValueError("A local movie file is required")
        self.source_sha256 = await asyncio.to_thread(self._source_digest)
        self.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as stack:
            self.ram = Path(stack.enter_context(TemporaryDirectory(prefix="vc4-movie-", dir="/dev/shm")))
            self.log = stack.enter_context((self.output / "movie-samples.csv").open("x", buffering=1))
            self.log.write("number,sample_us,ready_us,source_crc32,tile_crc32,jpeg_crc32,jpeg_bytes\n")
            self.stack = stack.pop_all()
        self.active, self.started = True, now_us()
        self.loop = asyncio.get_running_loop()
        return self

    def _produce(self):
        with ExitStack() as stack:
            source = hub.Movie(stack, self.path, self.fps, audio=False, frames=None)
            rings = [SourceRing(self.ram / name, (4, hub.W, hub.H, self.fps)) for name in ("cluster", "central")]
            (self.ram / "frames.jsonl").touch()
            self.reader = PairReader(self.ram)
            anchor = now_us()
            frame = 0
            pending = None
            while not self.stop.is_set():
                if now_us() > self.until:
                    self.wake.wait()
                    self.wake.clear()
                    anchor, frame = now_us(), 0
                    continue
                due = anchor + frame * 1_000_000 // self.fps
                if self.stop.wait(max(0, due - now_us()) / 1e6):
                    break
                stamp = now_us()
                if stamp > self.until:
                    continue
                # FFmpeg advances on read. If permission expires during decoding,
                # keep the unpublished file frame until the next eligible tick.
                if pending is None:
                    pending, _, _ = source.frame(self.produced, self.fps)
                    if self.updated is not None and not self.produced:
                        # Keep first-frame latency visible without bursting through FFmpeg start-up time.
                        anchor = now_us()
                frame += 1
                if self.since <= stamp <= now_us() <= self.until:
                    for ring in rings:
                        ring.write(pending, stamp)
                    pending = None
                    self.produced += 1
                    if self.updated is not None:
                        self.loop.call_soon_threadsafe(self.updated.set)

    def _encode(self):
        pair = self.reader.read(parked=True)
        if pair is None:
            return None
        return pair, *encode_pair(pair)

    async def sample(self, *, parked=False):
        """Return sequence, CLOCK_MONOTONIC µs, BGR24 tile and central JPEG, or no pair."""
        if not self.active:
            return None
        if parked is not True:
            self.until = 0
            self.blocked += 1
            if self.reader is not None:
                self.reader.read(parked=False)
            return None
        now = now_us()
        if now > self.until:
            self.since, self.next_us = now, 0
        self.until = now + MAX_AGE_US
        self.wake.set()
        if self.worker is None:
            self.request_us = now
            # The long-lived producer must not occupy the executor needed to encode its own output.
            pool = self.stack.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="movie"))
            self.worker = self.loop.run_in_executor(pool, self._produce)
        if self.worker.done():
            self.worker.result()
        if self.updated is not None:
            try:
                await asyncio.wait_for(self.updated.wait(), .04)
            except TimeoutError:
                return None
            self.updated.clear()
        if self.reader is None or self.busy or now < self.next_us:
            return None
        self.busy = True
        try:
            result = await asyncio.to_thread(self._encode)
        finally:
            self.busy = False
        if result is None:
            return None
        pair, tile, jpeg = result
        ready = now_us()
        if (not self.active or not self.since <= pair.sample_us <= ready <= self.until
                or ready - pair.sample_us > MAX_AGE_US):
            self.expired += 1
            return None
        self.next_us = max(self.next_us + self.interval_us, now + self.interval_us * 9 // 10)
        if self.first_us is None:
            self.first_us = ready - self.request_us
        self.log.write(f"{pair.number},{pair.sample_us},{ready},{pair.crc32},"
                       f"{zlib.crc32(tile)},{zlib.crc32(jpeg)},{len(jpeg)}\n")
        self.delays.append(ready - pair.sample_us)
        return pair.number, pair.sample_us, tile, jpeg

    async def _join_worker(self):
        # The pool joins the thread anyway. Keep its actual result available during shutdown.
        interrupted = None
        while not self.worker.done():
            try:
                await asyncio.wait([self.worker])
            except asyncio.CancelledError as exc:
                if exc.args and exc.args[0] is PROJECTION_STOP:
                    asyncio.current_task().uncancel()
                else:
                    interrupted = exc
        self.worker.result()
        if interrupted is not None:
            raise interrupted

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.active, self.until = False, 0
        self.stop.set()
        self.wake.set()
        error = exc_type and exc_type.__name__
        with self.stack:
            try:
                if self.worker is not None:
                    await self._join_worker()
            except BaseException as exc:
                error = type(exc).__name__
                raise
            finally:
                self.reader = None
                report = dict(source=self.path.name, source_sha256=self.source_sha256,
                              clock="CLOCK_MONOTONIC", started_us=self.started,
                              interval_us=self.interval_us,
                              stopped_us=now_us(), fps=self.fps, produced=self.produced, delivered=len(self.delays),
                              blocked_calls=self.blocked, expired=self.expired, error=error,
                              first_request_us=self.request_us, first_request_to_delivery_us=self.first_us,
                              p95_us=int(np.percentile(self.delays, 95)) if self.delays else None,
                              max_us=max(self.delays, default=None))
                (self.output / "movie.json").write_text(json.dumps(report, indent=2) + "\n")
