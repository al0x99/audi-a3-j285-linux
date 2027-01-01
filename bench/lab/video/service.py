#!/usr/bin/env python3
"""Video player on the centre of the original cluster, with sound, page and controls.

HYBRID on A1: the original firmware draws the cluster and places the picture, this program feeds it.
lab/run.py --video starts it in the place of the P3853, with the simulated link of lab/phone.
With --offline it runs without a cluster and the page shows the picture that would be sent.
Every server listens on 127.0.0.1.
"""
import argparse
import asyncio
import json
import math
from io import BytesIO
from pathlib import Path
import signal
import struct
import sys
import threading
import time
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web
from PIL import Image

import bench  # Adds the original viewer to the module search path.
import mmi_j285_viewer as viewer
from phone.kombi import AUDIO, HOME_RETURNED, INSTRUMENTS
from video.feed import Observer, Presenter, Stream, granted, save, synchronized
from video.player import Player
from video.ring import CHANNELS, RATE, PcmRing, now_us
from video.screen import HEIGHT, MARK_BITS, MARK_CELL, WIDTH, Screen
from video.source import cover, playlist
from video.standstill import parked

HERE = Path(__file__).resolve().parent
PORT = 3862
AREA = 691, 206, 539, 384                    # Player body measured in M14, until areas.json names the context
LOCK_KMH, FREE_KMH = 6, 5
WHEEL = {"ok": ("toggle", None), "up": ("seek", 10), "down": ("seek", -10),
         "side-right": ("next", None), "side-left": ("previous", None), "mute": ("mute", None),
         "right": ("next", None), "left": ("previous", None),
         "roller+": ("seek", 10), "roller-": ("seek", -10)}
CODES = {2: "right", 3: "left", 4: "up", 5: "down", 7: "ok", 10: "side-left", 11: "side-right", 0x20: "mute"}
MFL_KEYS = {"right", "left", "up", "down", "ok", "view"}
FRESH_US = 2_500_000


class DriveLock:
    """Only a confirmed standstill permits a film on the emulated cluster."""

    def __init__(self, offline):
        self.offline = offline
        self.confirm = None
        self.moving, self.speed, self.seen_us = not offline, 0 if offline else None, 0

    def update(self, state, now):
        stamp = state.get("host_us") if isinstance(state, dict) else None
        fresh = type(stamp) is int and 0 <= now - stamp < FRESH_US
        speed = state.get("speed_kmh") if fresh else None
        self.speed = speed if type(speed) in (float, int) and 0 <= speed < math.inf else None
        self.seen_us = stamp if fresh else 0
        if self.offline:
            self.moving = self.speed is None or self.speed > (FREE_KMH if self.moving else LOCK_KMH)
        else:
            self.moving = self.speed != 0 or ("pending" in state and not (self.confirm and self.confirm()))

    @property
    def locked(self):
        return (self.moving or (not self.offline and now_us() - self.seen_us >= FRESH_US)
                or (self.confirm is not None and not self.confirm()))

    @property
    def reason(self):
        return "Velocità non disponibile, solo audio" if self.speed is None else "In marcia, solo audio"


class Service:
    def __init__(self, args, player, screen, presenter, observer, lock, head_unit):
        self.args, self.player, self.screen, self.presenter = args, player, screen, presenter
        self.observer, self.lock, self.head_unit = observer, lock, head_unit
        self.pages, self.events, self.listeners = {}, [], {}
        self.refresh = False
        self.stopped = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        self.key_seq = self.wheel = None
        self.cover_clip = None
        self.active = asyncio.Event()
        self.phase = "offline" if args.offline else "inactive"
        self.requested = None
        self.returning = False
        self.vehicle_input = viewer.Vehicle(args.live) if not args.offline else None
        if args.offline:
            self.active.set()
        else:
            self.lock.confirm = lambda: parked(self.vehicle_input, args.root)

    def note(self, name, **details):
        self.events.append(dict(us=now_us(), name=name, **details))
        print(name, details, flush=True)

    # Vehicle and wheel

    def vehicle(self):
        if self.args.offline or self.args.live is None:
            return None
        try:
            state = self.vehicle_input.read("vehicle.json")
            if state and 0 <= now_us() - state["host_us"] < FRESH_US:
                pending = self.vehicle_input.read("vehicle-request.json")
                if pending and pending["instance"] == state["instance"] and pending["seq"] > state["seq"]:
                    state["pending"] = pending["seq"]
                return state
        except (OSError, ValueError):
            return None

    def update_drive(self, state):
        before = self.lock.moving
        self.lock.update(state, now_us())
        if self.lock.moving != before:
            self.note("picture.locked" if self.lock.locked else "picture.free", speed_kmh=self.lock.speed)
            self.player.changed_us = now_us()

    async def watch_vehicle(self):
        """Speed and keys come from the same samples that the cluster received."""
        while not self.stopped.is_set():
            state = self.vehicle()
            if not self.args.offline:
                self.update_drive(state)
            if state and type(state.get("seq")) is int:
                sample = state.get("instance"), state["seq"]
                if self.key_seq is None or sample[0] != self.key_seq[0]:
                    self.key_seq = sample
                elif sample[1] > self.key_seq[1]:
                    self.key_seq = sample
                    if isinstance(state.get("key"), str):
                        self.key(state["key"])
            self.watch_wheel()
            await asyncio.sleep(.02)

    def watch_wheel(self):
        """Gestures of lab/keys.py, when the run has them."""
        if not self.args.root:
            return
        try:
            raw = (self.args.root / "wheel.bin").read_bytes()
        except OSError:
            return
        if len(raw) < 6:
            return
        number, = struct.unpack_from("<I", raw)
        if number == self.wheel:
            return
        self.wheel = number
        code, event = raw[4], raw[5]
        self.key(("roller+" if event > 7 else "roller-") if code == 6 else CODES.get(code, f"0x{code:02x}"))

    def has_focus(self, state):
        if not self.head_unit:
            return True
        return self.active.is_set() and granted(self.head_unit, state, self.presenter.context)

    def key(self, name):
        """The player acts only while the original cluster gives the keys to the head unit."""
        mine = self.has_focus(self.head_unit.snapshot() if self.head_unit else None)
        action = WHEEL.get(name) if mine else None
        self.note("wheel.key", key=name, focus="unità centrale" if mine else "quadro", action=action and action[0])
        if action:
            self.player.command(*action)

    def press(self, name):
        """Offer a wheel key to the run, for the cluster and for this head unit."""
        if self.args.offline:
            if name not in WHEEL and name != "view":
                raise ValueError("Unknown wheel key")
            self.key(name)
            return
        self.request_vehicle(key=name)

    def speed(self, kmh):
        if isinstance(kmh, bool):
            raise ValueError("Expected a numeric speed")
        kmh = float(kmh)
        if not 0 <= kmh <= 300:
            raise ValueError("Expected 0 to 300 km/h")
        if self.args.offline:
            self.update_drive(dict(speed_kmh=kmh, host_us=now_us()))
            return
        if not kmh.is_integer():
            raise ValueError("Vehicle input requires whole km/h")
        kmh = int(kmh)
        self.request_vehicle(speed_kmh=kmh, tach_rpm=min(6000, 800 + kmh * 35 // 10 * 10))

    def request_vehicle(self, **changes):
        """Commands take effect only when the runner acknowledges them in vehicle.json."""
        state = self.vehicle()
        if not state or not all(k in state for k in ("instance", "seq", "speed_kmh", "tach_rpm")):
            raise ValueError("Vehicle input unavailable")
        if "key" in changes and (not state.get("mfl") or changes["key"] not in MFL_KEYS):
            raise ValueError("Wheel key unavailable on this link")
        request = {key: state[key] for key in ("instance", "seq", "speed_kmh", "tach_rpm")}
        if self.vehicle_input.send(request | changes) is None:
            raise ValueError("Vehicle command awaiting acknowledgement")
        self.update_drive(self.vehicle())

    # Commands from page, command line and script

    def suspend(self):
        self.presenter.permitted = False
        self.active.clear()
        if not self.player.paused:
            self.player.command("pause")

    def command(self, kind, value=None):
        if kind == "key":
            self.press(str(value))
        elif kind == "speed":
            self.speed(value)
        elif kind == "bench":
            if value not in (False, "off", "false", "0"):
                raise ValueError("In marcia è disponibile solo l'audio.")
        elif kind == "context" and self.head_unit:
            context = int(value)
            if context not in (AUDIO, INSTRUMENTS):
                raise ValueError("Choose Audio (32) or instruments (176)")
            with self.head_unit.lock:
                self.suspend()
                self.returning = False
                self.presenter.context, self.requested = context, None
        else:
            if (self.head_unit and (kind == "play" or (kind == "toggle" and self.player.paused))
                    and not self.has_focus(self.head_unit.snapshot())):
                raise ValueError("Waiting for Audio (32) to own the cluster window")
            self.player.command(kind, value)

    async def post(self, request):
        if request.headers.get("Origin") not in (None, f"http://127.0.0.1:{self.args.port}"):
            raise web.HTTPForbidden
        try:
            data = await request.json()
            self.command(data["command"], data.get("value"))
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        return web.json_response(self.state())

    async def watch_link(self):
        """KombiSync grants the context. A1 is an independent observation of the result."""
        if not self.head_unit:
            return
        self.note("cluster.inactive")
        limit = time.monotonic() + self.args.grant_s
        first_audio, stable_since = True, None
        can_retry = self.args.retry_audio
        back_since = None
        while not self.stopped.is_set():
            state = self.head_unit.snapshot()
            context = self.presenter.context
            if not synchronized(self.head_unit, state):
                stable_since = None
                self.returning = False
                if self.phase != "inactive":
                    self.note("cluster.inactive")
                    self.phase, self.requested = "inactive", None
                    self.suspend()
                    limit = time.monotonic() + self.args.grant_s
            elif self.returning:
                # Require fresh paired status on the home page before a single retry.
                if (state["context"] == INSTRUMENTS and state["granted"]
                        and bytes(state["cluster"]) == HOME_RETURNED):
                    if back_since is None:
                        back_since = state["cluster_us"]
                    if state["cluster_us"] - back_since >= 8_000_000:
                        self.returning = False
                        self.phase = "synchronized"
                        self.requested = AUDIO
                        self.head_unit.show(AUDIO)
                        self.note("context.reselect", context=AUDIO, cluster=state["cluster"])
                        limit = time.monotonic() + self.args.grant_s
                else:
                    back_since = None
            elif self.requested != context:
                if self.phase == "inactive":
                    self.note("cluster.synchronized", context=state["context"])
                    self.phase = "synchronized"
                if stable_since is None:
                    stable_since = state["cluster_us"]
                # Count fresh ID 2 samples, never multiple reads of a single status.
                if context != AUDIO or not first_audio or state["cluster_us"] - stable_since >= self.args.settle_s * 1e6:
                    if context == AUDIO:
                        first_audio = False
                    self.requested = context
                    self.head_unit.show(context)
                    self.note("context.wanted", context=context)
                    limit = time.monotonic() + self.args.grant_s
            elif context == INSTRUMENTS and state["context"] == INSTRUMENTS and state["granted"]:
                self.phase, limit = "instruments", None
            elif granted(self.head_unit, state, context):
                if not self.active.is_set():
                    self.phase = "granted"
                    self.presenter.permitted = True
                    self.active.set()
                    self.note("context.granted", context=context)
                    limit = None
            elif self.active.is_set():
                self.note("context.lost", context=state["context"])
                self.phase = "synchronized"
                self.suspend()
                limit = time.monotonic() + self.args.grant_s
            if limit is not None and time.monotonic() >= limit:
                self.note("cluster.unsynchronized" if self.phase == "inactive" else "context.missing",
                          context=self.requested, cluster=state["cluster"], bus=self.observer.status())
                limit = None                 # A late grant is still valid. Never start the film on a timeout.
                if (can_retry and self.requested == context == state["context"] == AUDIO
                        and synchronized(self.head_unit, state) and not state["granted"]
                        and state["cluster"][:3] == [3, INSTRUMENTS | 1, 1]):
                    can_retry = False
                    self.returning = True
                    self.phase = "returning"
                    self.requested = INSTRUMENTS
                    self.suspend()
                    self.head_unit.show(INSTRUMENTS)
                    self.note("context.return", context=INSTRUMENTS, cluster=state["cluster"])
                    limit = time.monotonic() + self.args.grant_s
            await asyncio.sleep(.02)

    async def script(self):
        """Timed commands: second:command=value,... counted from the granted context."""
        await self.active.wait()
        self.note("ready", phase=self.phase)
        start = time.monotonic()
        for step in filter(None, self.args.script.split(",")):
            at, _, order = step.partition(":")
            kind, _, value = order.partition("=")
            await asyncio.sleep(max(0, start + float(at) - time.monotonic()))
            if not self.active.is_set():
                paused = time.monotonic()
                await self.active.wait()
                start += time.monotonic() - paused
            self.command(kind, value or None)

    # State

    def state(self):
        kombi = self.head_unit.snapshot() if self.head_unit else None
        rows, sent = self.observer.rows, self.presenter.rows
        now, window = now_us(), 3_000_000
        recent = [r for r in rows[-400:] if r.active and r.latch and 0 <= now - r.latch_us < window]
        latches = {(r.latch, r.latch_us) for r in recent}
        stamps = (r[4] for r in sent[-400:])
        return dict(type="state", offline=self.args.offline, label="SIMULATO" if self.args.offline else "HYBRID",
                    us=now, player=self.player.state(), area=self.screen.area, phase=self.phase,
                    drive=dict(speed_kmh=self.lock.speed, moving=self.lock.moving, locked=self.lock.locked,
                               bench=False),
                    cluster=kombi and dict(synchronized=synchronized(self.head_unit, kombi),
                                           context=kombi["context"], requested=self.requested,
                                           context_confirmed=kombi["granted"] and synchronized(self.head_unit, kombi),
                                           granted=granted(self.head_unit, kombi, self.presenter.context),
                                           view=kombi["view"], focus="unità centrale" if self.has_focus(kombi) else "quadro"),
                    bus=self.observer.status() if kombi else None,
                    rates=dict(source=round(sum(now - stamp < window for stamp in stamps) / 3, 1),
                               a1_new=round(sum(r.new for r in recent) / 3, 1) if self.observer.attachments else None,
                               a1=round(len(latches) / 3, 1) if self.observer.attachments else None),
                    offset_ms=self.observer.offset_ms(), lead_ms=round(self.presenter.lead_us / 1000, 1),
                    delay=self.observer.delay(now - window))

    async def tell(self):
        while not self.stopped.is_set():
            await self.send_all(self.pages, json.dumps(self.state()))
            if self.player.clip is not self.cover_clip:
                self.cover_clip = self.player.clip
                self.presenter.cover = await asyncio.to_thread(cover, self.cover_clip, (170, 170))
            for worker in (self.presenter, self.observer):
                if worker.error:
                    raise worker.error
            await asyncio.sleep(.25)

    async def send_all(self, sockets, message):
        async def send(socket, lock):
            if lock.locked():
                return                       # A slow page loses pictures
            async with lock:
                try:
                    await (socket.send_bytes if isinstance(message, bytes) else socket.send_str)(message)
                except (ConnectionError, RuntimeError):
                    pass
        await asyncio.gather(*(send(*item) for item in list(sockets.items())))

    # Pictures and sound of the page

    def newest(self, after):
        """Wait in a thread for the next picture. Returns its key, its time and a JPEG."""
        source = self.presenter if self.args.offline else self.observer
        with source.fresh:
            if not source.fresh.wait_for(lambda: source.frame and source.frame[0] != after, .3):
                return after, 0, None
            key, stamp, plane = source.frame
        out = BytesIO()
        Image.frombuffer("RGB", (WIDTH, HEIGHT), plane, "raw", "BGRX").save(out, "JPEG", quality=86)
        return key, stamp, out.getvalue()

    async def pictures(self):
        key = -1
        while not self.stopped.is_set():
            if not self.pages:
                await asyncio.sleep(.1)
                continue
            if self.refresh:
                key, self.refresh = -1, False
            key, stamp, jpeg = await asyncio.to_thread(self.newest, key)
            if jpeg:
                await self.send_all(self.pages, struct.pack("<BxxxxxxxQ", 1, stamp) + jpeg)

    async def sound(self):
        """Blocks of 40 ms with the moment at which their first sample is heard."""
        position = None
        while not self.stopped.is_set():
            await asyncio.sleep(.02)
            if not self.listeners:
                position = None
                continue
            if position is None:
                position = max(0, int(self.player.pcm.head[0]) - RATE // 20)
            while int(self.player.pcm.head[0]) - position >= RATE // 25:
                begin, data = self.player.pcm.read(max(0, position), RATE // 25)
                position = begin + len(data)
                await self.send_all(self.listeners, struct.pack("<BxxxxxxxQ", 2, self.player.pcm.time_of(begin)) + data.tobytes())

    async def page(self, request):
        if request.headers.get("Origin") != f"http://127.0.0.1:{self.args.port}":
            raise web.HTTPForbidden
        socket = web.WebSocketResponse(max_msg_size=65536, heartbeat=20, compress=False)
        await socket.prepare(request)
        self.pages[socket] = asyncio.Lock()
        self.refresh = True                  # A new listener also needs the paused picture.
        try:
            await socket.send_json(self.state())
            async for message in socket:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(message.data)
                    if not isinstance(data, dict):
                        raise ValueError("Expected a command object")
                    if data.get("type") == "clock":
                        await socket.send_json(dict(type="clock", sent=data["sent"], us=now_us()))
                    elif data.get("type") == "listen":
                        if data["on"]:
                            self.listeners[socket] = asyncio.Lock()
                        else:
                            self.listeners.pop(socket, None)
                    else:
                        self.command(data["command"], data.get("value"))
                except (ValueError, KeyError, TypeError, OverflowError) as error:
                    await socket.send_json(dict(type="error", text=str(error)))
        finally:
            self.pages.pop(socket, None)
            self.listeners.pop(socket, None)
        return socket


def archive_sound(pcm, path, stop):
    """Write everything that was heard. The first sample of the file is sample 0 of the ring."""
    position = 0
    with wave.open(str(path), "wb") as out:
        out.setparams((CHANNELS, 2, RATE, 0, "NONE", ""))
        while True:
            last = stop.is_set()
            begin, data = pcm.read(position)
            if begin > position:
                out.writeframes(bytes((begin - position) * CHANNELS * 2))
            out.writeframes(data.tobytes())
            position = begin + len(data)
            if last:
                return
            stop.wait(.2)


class Areas:
    """Visible rectangle per context and VIEW size, from areas.json of the atlas when it exists."""

    def __init__(self, path, head_unit, fixed):
        self.head_unit, self.fixed = head_unit, fixed
        self.table = json.loads(path.read_text()) if path and path.is_file() else {}
        for area in ([fixed] if fixed is not None else self.table.values()):
            if (len(area) != 4 or any(type(v) is not int for v in area)
                    or area[0] < 0 or area[1] < 0 or area[2] < MARK_BITS * MARK_CELL + 4 or area[3] <= 150
                    or area[0] + area[2] > WIDTH or area[1] + area[3] > HEIGHT):
                raise ValueError(f"Invalid player area: {area}")

    def __call__(self):
        if self.fixed or not self.head_unit:
            return self.fixed or AREA
        state = self.head_unit.snapshot()
        return tuple(self.table.get(f"{state['context'] & 0xf0}-{state['view']}", AREA))


async def serve(args, player, screen, presenter, observer, lock, head_unit):
    service = Service(args, player, screen, presenter, observer, lock, head_unit)
    player.note = service.note
    for sig in (signal.SIGTERM, signal.SIGINT):
        service.loop.add_signal_handler(sig, service.stopped.set)
    app = web.Application()
    app.add_routes([web.get("/", lambda _: web.FileResponse(HERE / "ui/index.html")), web.get("/live", service.page),
                    web.get("/state", lambda _: web.json_response(service.state())), web.post("/command", service.post),
                    web.static("/ui", HERE / "ui"), web.static("/fonts", HERE.parent / "phone/ui/fonts")])
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", args.port).start()
    print(f"http://127.0.0.1:{args.port}/", flush=True)
    presenter.start()
    if head_unit:
        observer.start()
    jobs = [service.watch_vehicle(), service.watch_link(), service.tell(), service.pictures(), service.sound(),
            service.script()]
    tasks = [asyncio.create_task(job) for job in jobs]
    stopped = asyncio.create_task(service.stopped.wait())
    try:
        while not stopped.done():
            done, _ = await asyncio.wait([stopped, *tasks], return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopped}:
                task.result()                # A failed task ends the run with its traceback
                tasks.remove(task)
    finally:
        service.stopped.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        (args.output / "video-events.json").write_text(json.dumps(service.events, indent=1, ensure_ascii=False) + "\n")
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("films", nargs="+", help="Files or folders")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--root", type=Path, help="Run directory with the QEMU sockets")
    parser.add_argument("--live", type=Path)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--context", choices=(AUDIO, INSTRUMENTS), type=int, default=AUDIO,
                        help="Initial selection. Only a granted Audio window can show the film")
    parser.add_argument("--settle-s", type=float, default=3, help="Stable cluster status before the first Audio request")
    parser.add_argument("--grant-s", type=float, default=60)
    parser.add_argument("--retry-audio", action="store_true",
                        help="After a recorded timeout at 177, request instruments, then Audio once")
    parser.add_argument("--mode", choices=("fit", "fill", "crop"), default="fit")
    parser.add_argument("--area", type=lambda v: tuple(map(int, v.split(","))), help="x,y,width,height")
    parser.add_argument("--areas", type=Path, help="Table context-view: [x, y, width, height]")
    parser.add_argument("--hardware", choices=("none", "cuda"), default="none", help="ffmpeg decoder")
    parser.add_argument("--script", default="0:play", help="second:command=value,...")
    parser.add_argument("--marker", action="store_true", help="Draw the picture number, needed for the A1 measures")
    parser.add_argument("--no-sync", action="store_true", help="Keep the first estimate of the cluster delay")
    parser.add_argument("--evidence-s", type=int, default=0,
                        help="Save a marked A1/source pair or an offline PNG every N seconds")
    args = parser.parse_args()
    if not args.offline and (not args.root or not args.live):
        parser.error("Use --offline or provide both --root and --live")
    if not 0 <= args.settle_s <= 60 or not math.isfinite(args.grant_s) or args.grant_s <= 0 or args.evidence_s < 0:
        parser.error("Invalid context, grant timeout or evidence interval")
    if args.evidence_s and not args.offline:
        args.marker = True
    clips = playlist(args.films)
    if not clips:
        parser.error("No film found")
    args.output.mkdir(parents=True, exist_ok=True)
    pcm_path = (args.root if args.root else args.output) / "pcm-ring"
    pcm_path.unlink(missing_ok=True)
    pcm = PcmRing(pcm_path, create=True)
    lock = DriveLock(args.offline)

    def run(head_unit, stream):
        areas = Areas(args.areas, head_unit, args.area)
        screen = Screen(areas(), args.marker)
        player = Player(clips, pcm, screen.area[2:], args.mode, args.hardware)
        presenter = Presenter(player, screen, stream, lock, args.context, areas)
        observer = Observer(args.live, presenter, args.output, not args.no_sync, args.evidence_s)
        stop = threading.Event()
        recorder = threading.Thread(target=archive_sound, args=(pcm, args.output / "video-sound.wav", stop))
        recorder.start()
        try:
            asyncio.run(serve(args, player, screen, presenter, observer, lock, head_unit))
        finally:
            for worker in (observer, presenter):
                worker.stop.set()
                if worker.ident:
                    worker.join(2)
            player.close()
            stop.set()
            recorder.join()
            (args.output / "video-sound.json").write_text(json.dumps(dict(anchor=pcm.anchor, rate=RATE)) + "\n")
            save(args.output, presenter, observer, player, args)

    if args.offline:
        run(None, None)
        return
    from phone.kombi import HeadUnit
    with HeadUnit(args.root, args.output) as head_unit:
        stream = Stream(args.root, args.output, head_unit)
        try:
            run(head_unit, stream)
        finally:
            stream.close()


if __name__ == "__main__":
    main()
