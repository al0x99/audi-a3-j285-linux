"""One local, pull-driven display for the G04 window. No capture, storage or A1 injection."""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import resource
import secrets
import select
import struct
import sys
import threading
import time

from aiohttp import web, WSMsgType
from PIL import Image, ImageDraw, ImageFont

from . import dashboard
from .apple import PROFILES
from .build import require
from .g04_pipe import APPLE_SIMULATOR, SIMULATED, Receiver


def calibration(width, height):
    """Render a moving timing scale. It has no map, weather, messages or phone artwork."""
    unit = min(width / 1280, height / 720)
    def font(size):
        return ImageFont.truetype(str(dashboard.FONT / "BarlowSemiCondensed-SemiBold.ttf"),
                                  max(14, round(size * unit)))
    margin = int(65 * unit)
    base = Image.new("RGB", (width, height), "#101519")
    draw = ImageDraw.Draw(base)
    draw.text((margin, margin), "SIMULATED   /   G04", font=font(34), fill="#63d7bf", anchor="lt")
    draw.text((width - margin, margin), f"{width} × {height}", font=font(34),
              fill="#aeb6bf", anchor="rt")
    colors = ("#e9edf0", "#ffcb5b", "#63d7bf", "#47a8e7", "#996be0", "#fd6451")
    span = width - 2 * margin
    for i, color in enumerate(colors):
        left = margin + span * i // len(colors)
        right = margin + span * (i + 1) // len(colors)
        draw.rectangle((left, height * .255, right - 1, height * .56), fill=color)
    y = int(height * .715)
    for i in range(81):
        x = margin + i * span // 80
        draw.line((x, y, x, y - int((30 if i % 10 == 0 else 13) * unit)), fill="#8b9da7",
                  width=max(1, round(2 * unit)))
    draw.text((margin, height - margin), "Sequenza locale", font=font(45), fill="#f3f5f7", anchor="lb")
    digits = font(58)
    def render(seq):
        shot = base.copy()
        layer = ImageDraw.Draw(shot)
        x = margin + (seq % 80) * span // 80
        half = max(3, round(6 * unit))
        layer.rectangle((x - half, y - 59 * unit, x + half, y + 9 * unit), fill="#63d7bf")
        layer.text((width - margin, height - margin), f"{seq:06d}", font=digits,
                   fill="#f3f5f7", anchor="rb")
        return shot.tobytes("raw", "BGRX")
    return render


def produce(out, render, width, height, stop):
    try:
        with out:
            seq = 0
            while not stop.is_set():
                seq += 1
                stamp = time.monotonic_ns()
                raw = render(seq)
                header = dict(origin=SIMULATED, width=width, height=height, format="BGRX", seq=seq,
                              mono_ns=stamp, sha256=hashlib.sha256(raw).hexdigest())
                out.write(json.dumps(header).encode("ascii") + b"\n")
                out.write(raw)
                out.flush()
                stop.wait(max(0, .08 - (time.monotonic_ns() - stamp) / 1e9))
    except BrokenPipeError:
        pass


@contextlib.contextmanager
def local_signal(width, height):
    render = calibration(width, height)
    stop = threading.Event()
    read, write = os.pipe()
    writer = threading.Thread(target=produce, args=(os.fdopen(write, "wb"), render, width, height, stop),
                              daemon=True, name="g04-fixture")
    with Receiver(read, width=width, height=height, expected_origin=SIMULATED) as rx:
        writer.start()
        try:
            yield rx
        finally:
            stop.set()
    writer.join(1)


def jpeg(frame):
    image = Image.frombytes("RGB", (frame.width, frame.height), frame.pixels, "raw", "BGRX")
    with io.BytesIO() as data:
        image.save(data, format="JPEG", quality=91, subsampling=0)
        return data.getvalue()


async def approved(ws):
    # A visual check by the local operator. The identifier is a public window label.
    label = "A3-" + secrets.token_hex(3).upper()
    with open("/dev/tty", "r", encoding="utf-8") as tty:
        await ws.send_json({"verify": label})
        sys.stderr.write(f"\nControlla la scheda {label} e la finestra priva di dati personali. "
                         "Scrivi MOSTRA entro 30 secondi per la sola scheda indicata.\n")
        for _ in range(120):
            if ws.closed:
                break
            if await asyncio.to_thread(lambda: bool(select.select([tty], [], [], .25)[0])):
                return tty.readline(20).strip() == "MOSTRA"
    return False


async def deliver(ws, rx, first):
    # EOF can arrive while a pull or write is blocked. Stop waiting for the peer.
    transfer = asyncio.create_task(_pull(ws, rx, first))
    try:
        while not transfer.done() and not rx.reason:
            await asyncio.wait((transfer,), timeout=.02)
    finally:
        if not transfer.done():
            transfer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await transfer


async def _pull(ws, rx, first):
    # Pull after each paint. A slow reader never builds a backlog on the server.
    cursor = first
    while not ws.closed and not rx.reason:
        try:
            msg = await ws.receive(timeout=1)
        except TimeoutError:
            return
        if msg.type != WSMsgType.TEXT or msg.data != "next":
            return
        async with asyncio.timeout(.5):
            while not rx.reason:
                frame = await asyncio.to_thread(rx.wait_next, cursor)
                if frame is None:
                    return
                cursor = frame.seq
                payload = await asyncio.to_thread(jpeg, frame)
                if ws.closed:
                    return
                ttl = (frame.host_deadline_ns - time.monotonic_ns()) // 1_000_000
                if ttl > 0 and rx.current(frame):
                    async with asyncio.timeout(ttl / 1000):
                        await ws.send_bytes(struct.pack(">QI", cursor, ttl) + payload)
                    del payload, frame
                    break


class Display:
    def __init__(self, size, receiver):
        self.size = size
        self.receiver = receiver
        self.busy = False
        self.spent = False

    def info(self):
        return dict(width=self.size[0], height=self.size[1], simulated=self.receiver is None,
                    closed=self.spent or bool(self.receiver and self.receiver.reason))

    async def show(self, request):
        if self.busy or self.info()["closed"]:
            raise web.HTTPConflict()
        self.busy = True
        ws = web.WebSocketResponse(compress=False, max_msg_size=32, timeout=1)
        try:
            await ws.prepare(request)
            await ws.send_json(self.info())
            if self.receiver is None:
                with local_signal(*self.size) as rx:
                    await deliver(ws, rx, 0)
            else:
                self.spent = True
                try:
                    if await approved(ws):
                        latest = self.receiver.latest()
                        if latest:
                            await ws.send_json({"approved": True})
                            first = latest.seq
                            del latest
                            await deliver(ws, self.receiver, first)
                finally:
                    self.receiver.close()
        except (ConnectionError, TimeoutError, OSError):
            pass
        finally:
            self.busy = False
            if ws.prepared:
                await ws.close()
        return ws


def run(args):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    size = PROFILES[args.profile]
    with contextlib.ExitStack() as stack:
        rx = None
        if not args.simulate:
            require(args.reviewed_window and os.isatty(2), "An attended terminal and reviewed window are required")
            require(select.select([0], [], [], 30)[0], "No G04 stream within 30 seconds")
            rx = stack.enter_context(Receiver(0, width=size[0], height=size[1], expected_origin=APPLE_SIMULATOR))
            require(rx.wait_next() is not None, "Missing or invalid first G04 frame")
        app = dashboard.application(args.port, Display(size, rx))
        print(f"http://127.0.0.1:{args.port}/#apple", flush=True)
        web.run_app(app, host="127.0.0.1", port=args.port, access_log=None, shutdown_timeout=2)
    return 0
