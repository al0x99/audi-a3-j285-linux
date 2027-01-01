"""Sample only the two local LIVI windows in the networkless simulator container."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
import hashlib
import json
import os
import signal
import sys
from threading import Event
import time

from PIL import Image

from . import cluster
from .drive_tail import MAX_ROAD_SECONDS

LIVE = Path("/exchange")
EVIDENCE = Path("/evidence")


class Main(cluster.Cluster):
    TITLE = b"LIVI"


def atomic(file, data):
    tmp = file.with_suffix(file.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(file)


def encode(item):
    return json.dumps(item, allow_nan=False, separators=(",", ":")).encode() + b"\n"


def x11_frames(streams):
    for name, window in streams.items():
        stamp, pixels = window.sample()
        if pixels is not None:
            yield name, window.width, stamp, pixels, {}


@contextmanager
def ordered_writer(write, *, every_tick=False):
    """Keep JPEG and file writes off X11. Fail closed instead of blocking or silently dropping frames."""
    pending = deque()
    failed = Event()

    def run(batch, heartbeat, trace):
        if not failed.is_set():
            try:
                write(batch, heartbeat, trace)
            except BaseException:
                failed.set()
                raise

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="publish") as pool:
        def submit(batch, heartbeat, trace):
            while pending and pending[0].done():
                pending.popleft().result()
            if batch or heartbeat or every_tick:
                cluster.require(len(pending) < 8, "Weston publication queue exhausted")
                pending.append(pool.submit(run, batch, heartbeat, trace))

        try:
            yield submit
        except Exception:
            failed.set()
            raise
        finally:
            # Normal SIGTERM drains accepted work before the log is closed.
            for job in pending:
                job.result()


def publisher(log, archive, limit, mirror=None, *, heartbeats, ui_pid, ui_start_ticks):
    last = {}
    counter = dict.fromkeys(("main", "cluster"), 0)

    def publish(frames, heartbeat, trace=None):
        if mirror:
            mirror[1]()
        for name, width, sample_ns, pixels, meta in frames:
            started = time.monotonic_ns() if trace else None
            sha = hashlib.sha256(pixels).hexdigest()
            if last.get(name) == sha:
                continue
            last[name] = sha
            counter[name] += 1
            if mirror and name == "main":
                meta["bridge_seq"] = mirror[0](sample_ns, pixels, sha, meta)
            image = Image.frombytes("RGB", (width, 720), bytes(pixels), "raw", "BGRX")
            jpeg = BytesIO()
            image.save(jpeg, "JPEG", quality=91, subsampling=0)
            data = jpeg.getvalue()
            row = dict(screen=name, seq=counter[name], sample_ns=sample_ns,
                       width=width, height=720, sha256=sha,
                       jpeg_sha256=hashlib.sha256(data).hexdigest(), bytes=len(data), **meta)
            encoded = time.monotonic_ns() if trace else None
            atomic(LIVE / (name + ".frame"), encode(row) + data)
            row["published_ns"] = time.monotonic_ns()
            if trace:
                row.update(trace, encode_start_ns=started, encoded_ns=encoded)
            log.write(encode(row))
            if archive and counter[name] <= limit:
                atomic(archive / f"{name}-{counter[name]:05d}.jpg", data)
        if heartbeat:
            limits = [k for k, count in counter.items() if archive and count > limit]
            state = dict(ns=heartbeat, **counter, recording_limit=limits)
            atomic(LIVE / "windows.json", encode(state))
            heartbeats.write(encode(dict(state, ui_pid=ui_pid, ui_start_ticks=ui_start_ticks,
                                         published_ns=time.monotonic_ns())))

    return publish


def capture(pid, main=None, aux=None, width=None, *, record, scene=None):
    cluster.private_container()
    exe = Path(f"/proc/{pid}/exe")
    # Field 22 in proc stat distinguishes a new UI that reused a PID and the same executable.
    def started():
        return int(exe.with_name("stat").read_text().rsplit(")", 1)[1].split()[19])

    start_ticks = started()
    with exe.open("rb") as binary:
        owner = os.fstat(binary.fileno())
        cluster.require(hashlib.file_digest(binary, "sha256").hexdigest() in cluster.LIVI_BINARIES,
                        "untrusted UI executable")
    with ExitStack() as stack:
        d = stack.enter_context(cluster.private_display())
        if scene is not None:
            from . import wayland
            pair = stack.enter_context(wayland.pair(d, scene))
        else:
            streams = {"main": Main(d, main, pid, 1280, 720), "cluster": cluster.Cluster(d, aux, pid, width, 720)}
        limit = int(os.environ.get("A3_FRAME_LIMIT", "3600"))
        cluster.require(0 < limit <= 60 * MAX_ROAD_SECONDS, "Invalid frame budget")
        log = stack.enter_context((EVIDENCE / "frames.jsonl").open("xb", buffering=0))
        heartbeats = stack.enter_context((EVIDENCE / "windows.jsonl").open("xb", buffering=0))
        due = heartbeat = tick = 0
        archive = EVIDENCE / "images" if record else None
        if archive:
            archive.mkdir(mode=0o700)
        mirror = None
        if scene is not None and os.environ.get("A3_ARCHIVE_SIMULATED") == "1":
            cluster.require(record, "A1 movie requires recording")
            mirror = stack.enter_context(wayland.main_bridge(scene))
        publish = publisher(log, archive, limit, mirror, heartbeats=heartbeats,
                            ui_pid=pid, ui_start_ticks=start_ticks)
        if scene is not None:
            submit = stack.enter_context(ordered_writer(publish, every_tick=bool(mirror)))
        while True:
            now = time.monotonic_ns()
            if now < due:
                time.sleep((due - now) / 1e9)
            begin = time.monotonic_ns()
            due = max(due + 16_666_667, begin)
            cluster.require(os.path.samestat(owner, exe.stat()), "UI process replaced")
            beat = begin if begin >= heartbeat else 0
            if beat:
                cluster.require(started() == start_ticks, "UI process restarted")
            if scene is not None:
                tick += 1
                frames = pair()
                submit(frames, beat, dict(capture_tick=tick, begin_ns=begin, queued_ns=time.monotonic_ns()))
            else:
                publish(x11_frames(streams), beat)
            if beat:
                heartbeat = begin + 500_000_000


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    record = os.environ.get("A3_RECORD") == "1"
    if os.environ.get("A3_WAYLAND_VIDEO") == "1":
        scene = json.loads(sys.argv[1])
        capture(scene["ui"], record=record, scene=scene)
    else:
        capture(*map(int, sys.argv[1:]), record=record)
