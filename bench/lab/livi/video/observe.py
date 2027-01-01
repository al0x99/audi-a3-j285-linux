"""Read the two LIVI surfaces in one private XShm transaction per tick."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import ctypes as ct
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess as sp
from threading import Event
import time
import wave

import numpy as np
from PIL import Image

import cluster as x11
from movie import H, W, OUT, RATE, TEMP, WIDTHS, marker, require, save

CLOCK = time.monotonic_ns
INTERVAL_NS = 12_500_000
TITLE = 32
DEPTH = 8
X, EXT = x11.X, x11.Shape
libc = ct.CDLL(None, use_errno=True)
Int, UInt, Ptr, XID = x11.Int, x11.UInt, x11.Ptr, x11.XID
Picture = ct.POINTER(x11.Image)


class Segment(ct.Structure):
    _fields_ = [("segment", XID), ("id", Int), ("address", Ptr), ("readonly", Int)]


Info = ct.POINTER(Segment)
bind = x11.bind
bind(libc, "shmget", Int, Int, ct.c_size_t, Int)
bind(libc, "shmat", Ptr, Int, Ptr, Int)
bind(libc, "shmdt", Int, Ptr)
bind(libc, "shmctl", Int, Int, Int, Ptr)
bind(X, "XDefaultVisual", Ptr, Ptr, Int)
bind(X, "XSync", Int, Ptr, Int)
bind(EXT, "XShmQueryExtension", Int, Ptr)
bind(EXT, "XShmCreateImage", Picture, Ptr, Ptr, UInt, Int, Ptr, Info, UInt, UInt)
bind(EXT, "XShmAttach", Int, Ptr, Info)
bind(EXT, "XShmGetImage", Int, Ptr, XID, Picture, Int, Int, XID)
bind(EXT, "XShmDetach", Int, Ptr, Info)


@contextmanager
def shared_image(display, width):
    """The SysV segments exist only in the private IPC namespace of this container."""
    height = H + TITLE
    info = Segment()
    pic = EXT.XShmCreateImage(display, X.XDefaultVisual(display, 0), 24, 2, None,
                              ct.byref(info), width, height)
    require(pic, "XShmCreateImage failed")
    image = pic.contents
    require(image.stride == width*4 and image.bits == 32 and image.byte_order == 0
            and (image.red, image.green, image.blue) == (0xff0000, 0xff00, 0xff),
            "Expected BGRX visual")
    size = image.stride*height
    info.id = libc.shmget(0, size, 0o1600)
    require(info.id >= 0, "Private shmget failed")
    try:
        info.address = libc.shmat(info.id, None, 0)
        require(info.address not in (None, Ptr(-1).value), "Private shmat failed")
        image.data = info.address
        require(EXT.XShmAttach(display, ct.byref(info)), "XShmAttach failed")
        X.XSync(display, 0)
    finally:
        # IPC_RMID now, while both endpoints are attached. A crash leaves no segment.
        require(libc.shmctl(info.id, 0, None) == 0, "Private IPC_RMID failed")
    try:
        buf = (ct.c_uint8 * size).from_address(info.address)
        yield pic, np.ctypeslib.as_array(buf).reshape(height, width, 4)
    finally:
        EXT.XShmDetach(display, ct.byref(info))
        X.XSync(display, 0)
        image.data = None
        X.XDestroyImage(pic)
        libc.shmdt(info.address)


def png(path, data):
    pixels = Image.frombytes("RGB", (data.shape[1], data.shape[0]), data.tobytes(), "raw", "BGRX")
    pixels.save(path, compress_level=1)


def inspect(canvas, split):
    """Always inspect BOTH complete content rectangles. Ignore undefined X padding."""
    output = {}
    for screen, left in (("main", 0), ("cluster", split)):
        pixels = np.ascontiguousarray(canvas[TITLE:, left:left+WIDTHS[screen]])
        pixels[:, :, 3] = 255
        output[screen] = sha256(pixels).hexdigest(), pixels
    return output


def lines(stream, row):
    stream.write(json.dumps(row, separators=(",", ":")) + "\n")


def capture(ready, stop, wid, weston, main, cluster):
    require(main[1] == cluster[1] and main[1] >= TITLE and cluster[0] >= main[0] + W,
            "Unexpected native window alignment")
    left, top = main[0], main[1] - TITLE
    split = cluster[0] - left
    width = split + WIDTHS["cluster"]
    require(left >= 0 and left+width <= 3440 and top+H+TITLE <= 960, "Outside Weston")
    TEMP.mkdir(mode=0o700)
    with ExitStack() as stack:
        display = stack.enter_context(x11.private_display())
        require(x11.window_owner(display, wid) == weston, "Unexpected Weston X11 owner")
        require(EXT.XShmQueryExtension(display), "Xvfb MIT-SHM unavailable")
        slots = [stack.enter_context(shared_image(display, width)) for _ in range(DEPTH)]
        samples = stack.enter_context((OUT / "samples.jsonl").open("x"))
        frames = stack.enter_context((OUT / "frames.jsonl").open("x"))
        inspect_pool = stack.enter_context(ThreadPoolExecutor(max_workers=3))
        png_pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        pending, writing = deque(), deque()
        previous, seq = {}, dict.fromkeys(WIDTHS, 0)
        still = None

        def collect():
            row, work = pending.popleft()
            for screen, (digest, pixels) in work.result().items():
                if digest != previous.get(screen):
                    previous[screen] = digest
                    seq[screen] += 1
                    file = f"{screen}-{seq[screen]:05d}.png"
                    if len(writing) >= 16:
                        writing.popleft().result()
                    writing.append(png_pool.submit(png, TEMP / file, pixels))
                    lines(frames, dict(screen=screen, seq=seq[screen], sample_ns=row["sample_ns"],
                                       tick=row["tick"], width=WIDTHS[screen], height=H,
                                       sha256=digest, file=file))
                row[screen] = seq[screen]
            lines(samples, row)

        tick = 0
        due = CLOCK()
        while not stop.is_set():
            if len(pending) >= DEPTH:
                collect()
            if tick % 80 == 0:
                require(x11.window_owner(display, wid) == weston, "Weston window changed owner")
            image, pixels = slots[tick % DEPTH]
            time.sleep(max(0, due-CLOCK()) / 1e9)
            if stop.is_set():
                break
            before = CLOCK()
            ok = EXT.XShmGetImage(display, wid, image, left, top, 0xffffff)
            after = CLOCK()
            require(ok, "Private Weston capture failed")
            index, levels = marker(pixels[TITLE:, :W])
            row = dict(tick=tick, due_ns=due, begin_ns=before, end_ns=after,
                       sample_ns=(before+after)//2, read_ns=CLOCK(), frame_id=index, levels=levels)
            if still is None and index is not None and index >= 210:
                lamp = pixels[TITLE:TITLE+55, split+388:split+442, :3]
                if (lamp[:, :, 1] > 135).sum() > 100 or index >= 270:
                    still = (tick, pixels.copy())
            pending.append((row, inspect_pool.submit(inspect, pixels, split)))
            if tick == 2:
                ready.set()
            tick += 1
            due = max(due + INTERVAL_NS, before + 10_000_000)
        end = CLOCK()
        while pending:
            collect()
        for work in writing:
            work.result()
        if still:
            png(OUT / "desktop.png", still[1])
        save("capture.json", dict(display=":77", window=wid, weston_pid=weston, method="XShmGetImage",
             end_ns=end, count=tick, interval_ns=INTERVAL_NS, rect=[left, top, width, H+TITLE],
             offsets={"main": [0, TITLE], "cluster": [split, TITLE]}, frames=seq,
             format="BGRA, alpha fixed to 255", desktop_tick=still[0] if still else None))
        require(still is not None, "No usable on-screen video marker")


def record_sound(ready, stop):
    require(os.environ["PULSE_SERVER"] == "unix:/tmp/pulse/native", "Unexpected PulseAudio socket")
    sources = json.loads(sp.check_output(["pactl", "--format=json", "list", "sources"], timeout=4))
    require([s["name"] for s in sources] == ["a06.monitor"], "Expected the private null sink monitor")
    packet = RATE // 50
    command = ["parec", "--device=a06.monitor", "--format=s16le", "--channels=2", "--rate=48000",
               "--latency-msec=20", "--raw"]
    with wave.open(str(OUT / "monitor.wav"), "wb") as track, (OUT / "audio.jsonl").open("x") as log:
        track.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        with sp.Popen(command, stdout=sp.PIPE, stderr=sp.DEVNULL) as reader:
            count = 0
            try:
                while not stop.is_set():
                    data = reader.stdout.read(packet * 4)
                    stamp = CLOCK()
                    require(len(data) == packet*4, "Short private monitor read")
                    track.writeframesraw(data)
                    count += packet
                    lines(log, dict(ns=stamp, frames=count, source="a06.monitor"))
                    if count >= 5*packet:
                        ready.set()
            finally:
                reader.terminate()
                reader.wait(4)


@contextmanager
def recording(wid, weston, main, cluster):
    stop = Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = []

        def check():
            for task in tasks:
                if task.done():
                    task.result()
                    raise RuntimeError("Capture stopped early")

        try:
            for fn, args in [(record_sound, ()), (capture, (wid, weston, main, cluster))]:
                ready = Event()
                tasks.append(pool.submit(fn, ready, stop, *args))
                until = CLOCK() + 8_000_000_000
                while not ready.wait(.1):
                    check()
                    require(CLOCK() < until, "Private recorder timeout")
            yield check
        finally:
            stop.set()
            for task in tasks:
                task.result(timeout=12)
